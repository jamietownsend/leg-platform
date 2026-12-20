"""Transformer station scan (D-118): the map reading, the area by municipality, the limits and politeness, the weekly
step, the stored result.

No test reaches the network or loads an OCR model: the session, the map tiles, the boundary answers and the label
reader are fakes. The tests
that read pixels need numpy, scipy and Pillow (``requirements/transformers.txt``) and are skipped without them; the test
of the reader's own arithmetic also needs OpenCV.
"""

import importlib.util
import io
import json
import re
import socketserver
import threading
import time
import unittest
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import requests
from django.contrib import admin
from django.contrib.auth.models import Permission
from django.contrib.auth.models import Group
from django.contrib.contenttypes.models import ContentType
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import DatabaseError, connection
from django.db.migrations.loader import MigrationLoader
from django.test import RequestFactory, SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone, translation

from leg_platform.accounts import security_log
from leg_platform.accounts.models import SecurityEvent
from leg_platform.accounts.tests.helpers import VerifiedClient, create_active_user
from leg_platform.addresses import boundaries, importer, jobs, schedule, setup, status, transformers
from leg_platform.addresses.admin import SERVICE_AREA_PERMISSION, ServiceMunicipalityAdmin
from leg_platform.addresses.models import (
    Address, Directory, ImportRequest, Municipality, ServiceMunicipality, TransformerStation,
)
from leg_platform.addresses.progress import Progress
from leg_platform.addresses.router import AddressRouter

ZURICH = ZoneInfo("Europe/Zurich")
PACKAGES = all(importlib.util.find_spec(name) is not None for name in ("numpy", "scipy", "PIL"))
needs_packages = unittest.skipUnless(
    PACKAGES, "needs the image packages of requirements/transformers.txt (not installed here)",
)
needs_opencv = unittest.skipUnless(
    PACKAGES and importlib.util.find_spec("cv2") is not None,
    "needs the image packages and OpenCV of requirements/transformers.txt (not installed here)",
)


def publish(rows, generation=None):
    """Publish a generation with the given address rows (dicts of the address fields) and return its uuid."""
    generation = generation or uuid.uuid4()
    Directory.objects.update_or_create(
        pk=1, defaults={
            "generation": generation, "data_date": timezone.localdate(), "imported_at": timezone.now(),
            "checksum": "0" * 64, "row_count": len(rows), "has_egid": True,
        },
    )
    municipalities = {}
    for row in rows:
        row = dict(row)
        name = row.pop("municipality", None)
        if name is not None and name not in municipalities:
            municipalities[name] = Municipality.objects.get_or_create(generation=generation, name=name, canton="BE")[0]
        Address.objects.create(
            generation=generation, street="Example Street", house_number="1", locality="Town",
            municipality=municipalities.get(name), **row,
        )
    return generation


def square(name, west, south, size, canton="BE"):
    """The area of a municipality that is a square."""
    ring = ((west, south), (west, south + size), (west + size, south + size), (west + size, south), (west, south))
    return boundaries.Area(name=name, canton=canton, rings=(ring,))


def boundary_answer(name, *, canton="BE", west=2599000.0, south=1199000.0, size=2000.0, current=True, extra=()):
    """The bytes of an answer of the boundary service: an old year and the current year of one square municipality."""
    def feature(year, is_current, feature_name=name, feature_canton=canton):
        return {
            "layerBodId": boundaries.LAYER, "featureId": year,
            "attributes": {"gemname": feature_name, "kanton": feature_canton, "jahr": year, "is_current_jahr": is_current},
            "geometry": {
                "rings": [[[west, south], [west, south + size], [west + size, south + size], [west + size, south],
                           [west, south]]],
                "spatialReference": {"wkid": 2056},
            },
        }
    results = [feature(2025, False), feature(2026, current), *(feature(2026, True, *other) for other in extra)]
    return json.dumps({"results": results}).encode()


class MapSession:
    """A session for a whole scan: boundary answers by municipality name, the same tile for every map request."""

    def __init__(self, png=None, answers=None, zoomed=()):
        self.png = png
        self.answers = answers or {}
        self.zoomed = list(zoomed)  # the answers to the requests for single dots, in order
        self.calls = []

    def mount(self, prefix, adapter):
        pass

    def get(self, url, **kwargs):
        self.calls.append({"url": url, **kwargs})
        if url == boundaries.FIND_URL:
            return FakeResponse(self.answers[kwargs["params"]["searchText"]], content_type="application/json")
        if kwargs["params"]["WIDTH"] == transformers.ZOOM_PX:
            answer = self.zoomed.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer if isinstance(answer, FakeResponse) else FakeResponse(answer)
        return FakeResponse(self.png)


def running_scan(token=None):
    """The job row as the claim of a transformer scan leaves it, and that claim."""
    token = token or uuid.uuid4()
    ImportRequest.objects.update_or_create(
        pk=1, defaults={
            "state": ImportRequest.State.RUNNING, "source": ImportRequest.Source.TRANSFORMER,
            "claim_token": token, "started_at": timezone.now(), "heartbeat_at": timezone.now(),
        },
    )
    return jobs.Claim(token, False, False, ImportRequest.Source.TRANSFORMER)


class FakeReader:
    """Stands in for the label reader: answers the crops with the given texts, in order, and keeps the crops."""

    def __init__(self, texts=()):
        self.texts = list(texts)
        self.crops = []

    def read_lines(self, crops):
        self.crops.extend(crop.copy() for crop in crops)
        return [self.texts.pop(0) for _crop in crops]


class FakeResponse:
    def __init__(self, body=b"", status=200, content_type="image/png", encoding=None):
        self.body = body
        self.status_code = status
        self.headers = {"Content-Type": content_type}
        if encoding is not None:
            self.headers["Content-Encoding"] = encoding

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def iter_content(self, size):
        yield self.body


class FakeSession:
    """Answers every request with the given response (a PNG by default) and records the keyword arguments."""

    def __init__(self, png=None, responses=(), error=None):
        self.png = png
        self.responses = list(responses)
        self.error = error
        self.calls = []
        self.mounted = []

    def mount(self, prefix, adapter):
        self.mounted.append(prefix)

    def get(self, url, **kwargs):
        self.calls.append({"url": url, **kwargs})
        if self.error is not None:
            raise self.error
        if self.responses:
            return self.responses.pop(0)
        return FakeResponse(self.png)


def tile_png(px, dots=((50, 50),), bars=()):
    """A synthetic tile: red dots (saturated), a thin grey bar (not a dot, too low for a text line) and ``bars``
    (left, top, width, height) of dark grey that stand for text lines. Returns (PNG bytes, RGBA array)."""
    import numpy as np
    from PIL import Image

    canvas = np.zeros((px, px, 4), dtype=np.uint8)
    yy, xx = np.ogrid[:px, :px]
    for col, row in dots:
        canvas[(xx - col) ** 2 + (yy - row) ** 2 <= 16] = (220, 30, 30, 255)
    canvas[200:204, 200:280] = (90, 90, 90, 255)
    for left, top, width, height in bars:
        canvas[top:top + height, left:left + width] = (60, 60, 60, 255)
    buffer = io.BytesIO()
    Image.fromarray(canvas, "RGBA").save(buffer, format="PNG")
    return buffer.getvalue(), canvas


class ParsingTests(SimpleTestCase):
    """The names and the matching of dots need no image packages, except where a test says so."""

    def test_only_a_text_that_is_one_whole_label_is_split_into_place_and_number(self):
        self.assertEqual(transformers.normalise_trafo("Ittigen_TRA12"), ("Ittigen", "12"))
        self.assertEqual(transformers.normalise_trafo("Köniz_TRA123456"), ("Köniz", "123456"))
        # No place name only when the whole text is "TRA" and the number.
        self.assertEqual(transformers.normalise_trafo("TRA7"), ("", "7"))
        for raw in (
            "Strasse 5", "", "Ittigen TRA12", "Oberhofen1_TRA20841", "e1_TRA20841", "1_TRA7", "_TRA7", "xTRA7",
            "Ittigen_TRA12 ", " Ittigen_TRA12", "Ittigen_TRA1234567", "Ittigen_TRA", "Ittigen_tra12", "Ittigen_TRA12a",
            "Ittigen__TRA12", "Ober_hofen_TRA12", "Ittigen_TRA12Ittigen_TRA13", "x" * 41 + "_TRA1",
        ):
            with self.subTest(raw=raw):
                self.assertIsNone(transformers.normalise_trafo(raw))

    def test_only_the_clean_form_can_be_stored(self):
        self.assertTrue(transformers.CLEAN_NAME.fullmatch("Ittigen_TRA12"))
        self.assertTrue(transformers.CLEAN_NAME.fullmatch("TRA7"))  # rows of earlier scans; a scan stores the place name
        for raw in ("Ittigen TRA12 Strasse", "TRA1234567", "Ittigen_TRA12; https://example.org", "12 TRA"):
            with self.subTest(raw=raw):
                self.assertFalse(transformers.CLEAN_NAME.fullmatch(raw))

    @needs_packages
    def test_the_position_decides_the_municipality_and_the_label_is_only_checked(self):
        area = square("Hilterfingen", 1000.0, 1000.0, 1000.0)
        own = ["Hilterfingen_TRA20841", "Hilterfingen_TRA20841"] + ["Hilterfingen_TRA1540"] * 6
        dots = [transformers.Dot(1100.0 + index, 1900.0, raw_label=label) for index, label in enumerate(own)] + [
            # Inside with the place name of the neighbour: no name, but the dot stays (a building next to it gets none).
            transformers.Dot(1200.0, 1100.0, raw_label="Oberhofen_TRA20841"),
            # Inside, a text that is not one whole label (something before the number that is no place name): no name.
            transformers.Dot(1220.0, 1100.0, raw_label="Oberhofen1_TRA20841"),
            # Inside, the number alone: the position proves the municipality.
            transformers.Dot(1240.0, 1100.0, raw_label="TRA7"),
            # Inside, a garbled place name, no label, no number.
            transformers.Dot(1260.0, 1100.0, raw_label="Hiterfingen_TRA20841"),
            transformers.Dot(1280.0, 1100.0, raw_label=""),
            transformers.Dot(1300.0, 1100.0, raw_label="Strasse 5"),
            # Outside: left out whatever the label says, also with the form of the chosen municipality.
            transformers.Dot(2100.0, 1100.0, raw_label="Oberhofen_TRA20841"),
            transformers.Dot(999.0, 1100.0, raw_label="Hilterfingen_TRA20841"),
        ]
        with self.assertLogs("leg_platform.addresses.transformers", "INFO") as logs:
            kept = transformers.settle_names(dots, [area])
        self.assertEqual(kept, dots[:14])
        self.assertEqual(
            [dot.name for dot in kept],
            ["Hilterfingen_TRA20841", "Hilterfingen_TRA20841"] + ["Hilterfingen_TRA1540"] * 6
            + ["", "", "Hilterfingen_TRA7", "", "", ""],
        )
        self.assertEqual({dot.municipality for dot in kept}, {"Hilterfingen"})
        self.assertEqual([(dot.name, dot.municipality) for dot in dots[14:]], [("", ""), ("", "")])
        # The log counts; it never holds a label.
        self.assertEqual(len(logs.output), 1)
        self.assertIn("2 dots outside the chosen municipalities left out, 2 labels with another place name", logs.output[0])
        self.assertNotIn("Oberhofen", logs.output[0])
        self.assertNotIn("TRA", logs.output[0])

    @needs_packages
    def test_the_form_of_a_municipality_on_the_map_is_learned_from_its_dots(self):
        """The map prints a short form of some names; the stored name is that form and the number, as the map has it."""
        first = square("Oberhofen am Thunersee", 1000.0, 1000.0, 1000.0)
        second = square("Hilterfingen", 2000.0, 1000.0, 1000.0)
        dots = [transformers.Dot(1100.0 + 10 * index, 1500.0, raw_label="Oberhofen_TRA20841") for index in range(4)]
        dots += [transformers.Dot(2100.0 + 10 * index, 1500.0, raw_label="Hilterfingen_TRA1540") for index in range(4)]
        dots.append(transformers.Dot(2500.0, 1500.0, raw_label="Oberhofen_TRA20841"))  # in Hilterfingen: not its form
        kept = transformers.settle_names(dots, [first, second])
        self.assertEqual(
            [(dot.name, dot.municipality) for dot in kept],
            [("Oberhofen_TRA20841", "Oberhofen am Thunersee")] * 4 + [("Hilterfingen_TRA1540", "Hilterfingen")] * 4
            + [("", "Hilterfingen")],
        )

    @needs_packages
    def test_readable_labels_without_a_clear_majority_refuse_the_scan(self):
        """No name is stored when the labels of a municipality do not agree on its form (a changed map, a failing reader)."""
        area = square("Ittigen", 1000.0, 1000.0, 1000.0)
        self.assertEqual(transformers.LABEL_FORM_SHARE, 0.8)
        for labels in (
            ["Ittigen_TRA1"] * 3 + ["Bolligen_TRA2"],  # 75 %: below the share
            ["TRA1", "TRA2"],  # numbers only: no form to store them with
            ["Ittigen_TRA1", "Xy_TRA2", ""],
        ):
            with self.subTest(labels=labels):
                dots = [transformers.Dot(1100.0 + 10 * i, 1500.0, raw_label=label) for i, label in enumerate(labels)]
                with self.assertRaises(transformers.ScanFailure) as raised:
                    transformers.settle_names(dots, [area])
                self.assertEqual(str(raised.exception), jobs.SCAN_NO_LABEL_FORM)
        labels = ["Ittigen_TRA1"] * 3 + ["Bolligen_TRA2", "Ittigen_TRA3"]  # 80 %
        dots = [transformers.Dot(1100.0 + 10 * i, 1500.0, raw_label=label) for i, label in enumerate(labels)]
        self.assertEqual(
            [dot.name for dot in transformers.settle_names(dots, [area])], ["Ittigen_TRA1"] * 3 + ["", "Ittigen_TRA3"],
        )
        # No dot, or no dot with a readable label, is not this failure (the drop against the stored rows is: ``store``).
        self.assertEqual(transformers.settle_names([], [area]), [])
        unread = [transformers.Dot(1100.0, 1500.0, raw_label=""), transformers.Dot(1110.0, 1500.0, raw_label="Strasse 5")]
        self.assertEqual([dot.name for dot in transformers.settle_names(unread, [area])], ["", ""])

    @needs_packages
    def test_the_dot_of_a_building_at_the_border_belongs_to_the_municipality_of_that_building(self):
        ittigen = square("Ittigen", 1000.0, 1000.0, 1000.0)
        bolligen = square("Bolligen", 2000.0, 1000.0, 1000.0)
        radius = transformers.EXACT_RADIUS
        buildings = [
            transformers.Building(1, "Ittigen", 1001.0, 1500.0),
            transformers.Building(2, "Ittigen", 1999.0, 1600.0),
            transformers.Building(3, "Bolligen", 2001.0, 1700.0),
        ]
        inside = [transformers.Dot(1500.0 + i, 1500.0, raw_label="Ittigen_TRA1") for i in range(8)]
        inside += [transformers.Dot(2500.0 + i, 1500.0, raw_label="Bolligen_TRA2") for i in range(8)]
        dots = inside + [
            transformers.Dot(1001.0 - (radius - 0.1), 1500.0, raw_label="Ittigen_TRA5"),  # outside every area, at building 1
            transformers.Dot(1001.0 - (radius + 0.1), 1500.0, raw_label="Ittigen_TRA6"),  # too far from it: left out
            transformers.Dot(2000.5, 1600.0, raw_label="Ittigen_TRA7"),  # in the area of Bolligen, at building 2 of Ittigen
            transformers.Dot(1999.5, 1700.0, raw_label="Bolligen_TRA8"),  # in the area of Ittigen, at building 3 of Bolligen
            transformers.Dot(2000.5, 1800.0, raw_label="Ittigen_TRA9"),  # in Bolligen, no building near: not its form
        ]
        kept = transformers.settle_names(dots, [bolligen, ittigen], buildings)
        self.assertEqual(
            [(dot.name, dot.municipality) for dot in dots[16:]],
            [("Ittigen_TRA5", "Ittigen"), ("", ""), ("Ittigen_TRA7", "Ittigen"), ("Bolligen_TRA8", "Bolligen"),
             ("", "Bolligen")],
        )
        self.assertNotIn(dots[17], kept)
        self.assertEqual(len(kept), len(dots) - 1)
        # Buildings of two chosen municipalities within the radius of one dot: the area decides, not the nearer one.
        both = [transformers.Building(4, "Ittigen", 1999.9, 1500.0), transformers.Building(5, "Bolligen", 2002.0, 1500.0)]
        contested = transformers.Dot(2000.2, 1500.0, raw_label="Bolligen_TRA2")
        transformers.settle_names(dots[:16] + [contested], [bolligen, ittigen], both)
        self.assertEqual((contested.municipality, contested.name), ("Bolligen", "Bolligen_TRA2"))
        transformers.settle_names(dots[:16] + [contested], [bolligen, ittigen], both[:1])
        self.assertEqual((contested.municipality, contested.name), ("Ittigen", ""))
        # Without the buildings the area alone decides.
        transformers.settle_names(dots, [bolligen, ittigen])
        self.assertEqual([dot.municipality for dot in dots[16:]], ["", "", "Bolligen", "Ittigen", "Bolligen"])

    @needs_packages
    def test_a_dot_takes_its_nearest_line_within_the_distance_and_a_line_serves_one_dot(self):
        positions = [(50.0, 50.0), (500.0, 500.0), (251.0, 150.0), (300.0, 300.0), (300.0, 322.0)]
        boxes = [
            (61, 44, 190, 56),  # right of the first dot
            (900, 900, 1000, 912),  # far from every dot
            (120, 144, 240, 156),  # ends at the third dot: the label was moved to the left of its dot
            (311, 304, 440, 316),  # between the last two dots, nearer to the fourth
        ]
        self.assertEqual(
            transformers.assign_lines(positions, boxes), {0: (0, "left"), 2: (2, "right"), 3: (3, "left")},
        )
        self.assertEqual(transformers.assign_lines(positions, []), {})
        self.assertEqual(transformers.assign_lines([], boxes), {})
        limit = transformers.LABEL_TOUCH
        self.assertEqual(transformers.assign_lines([(100.0, 50.0)], [(100 + limit, 44, 300, 56)]), {0: (0, "left")})
        self.assertEqual(transformers.assign_lines([(100.0, 50.0)], [(101 + limit, 44, 300, 56)]), {})

    @needs_packages
    def test_a_building_matches_an_exact_dot_a_fallback_dot_or_none(self):
        buildings = [
            transformers.Building(1, "3063", 2600000.0, 1200000.0),
            transformers.Building(2, "3063", 2600010.0, 1200000.0),
            transformers.Building(3, "3063", 2600500.0, 1200000.0),
        ]
        dots = [
            transformers.Dot(2600001.0, 1200000.0, name="Ittigen_TRA12", municipality="3063"),
            transformers.Dot(2600040.0, 1200000.0, name="", municipality="3063"),
        ]
        stations = transformers.match_stations(buildings, dots)
        self.assertEqual(
            [(s.egid, s.match, s.name) for s in stations],
            # Building 2 is 9 m from the first dot and 30 m from the second: the nearest dot within 50 m is its match.
            [(1, "exact", "Ittigen_TRA12"), (2, "fallback", "Ittigen_TRA12"), (3, "none", "")],
        )
        self.assertEqual(
            [(s.egid, s.match) for s in transformers.match_stations(buildings, [])], [(1, "none"), (2, "none"), (3, "none")],
        )
        self.assertEqual(transformers.match_stations([], dots), [])

    @needs_packages
    def test_a_building_is_matched_only_with_the_dots_of_its_own_municipality(self):
        buildings = [
            transformers.Building(1, "Ittigen", 2600000.0, 1200000.0),
            transformers.Building(2, "Bolligen", 2600004.0, 1200000.0),
            transformers.Building(3, "Zollikofen", 2600002.0, 1200000.0),
        ]
        dots = [
            transformers.Dot(2600003.0, 1200000.0, name="Bolligen_TRA7", municipality="Bolligen"),
            transformers.Dot(2600030.0, 1200000.0, name="Ittigen_TRA12", municipality="Ittigen"),
        ]
        self.assertEqual(
            [(s.egid, s.municipality, s.match, s.name) for s in transformers.match_stations(buildings, dots)],
            # The dot of Bolligen is 3 m from the building of Ittigen and still not its dot.
            [(1, "Ittigen", "fallback", "Ittigen_TRA12"), (2, "Bolligen", "exact", "Bolligen_TRA7"),
             (3, "Zollikofen", "none", "")],
        )


@needs_packages
class MapReadingTests(SimpleTestCase):
    def test_dots_are_found_by_colour_and_size_and_grey_text_is_ignored(self):
        _png, canvas = tile_png(300, dots=((50, 50), (150, 120)))
        dots = transformers.find_dots(canvas)
        self.assertEqual(sorted((round(col), round(row)) for col, row in dots), [(50, 50), (150, 120)])

    def test_a_single_pixel_speck_is_not_a_dot(self):
        import numpy as np

        canvas = np.zeros((40, 40, 4), dtype=np.uint8)
        canvas[10, 10] = (220, 30, 30, 255)
        self.assertEqual(transformers.find_dots(canvas), [])

    def test_text_lines_are_found_by_their_ink_and_the_ring_of_a_dot_is_not_text(self):
        from PIL import Image
        import numpy as np

        bars = (
            (61, 44, 60, 12), (129, 44, 61, 12),  # two words 8 pixels apart: one line
            (20, 120, 29, 12),  # too narrow
            (20, 150, 120, 6),  # too low
            (0, 250, 40, 12),  # at the left edge
        )
        _png, canvas = tile_png(300, dots=((50, 50),), bars=bars)
        yy, xx = np.ogrid[:300, :300]
        ring = (xx - 50) ** 2 + (yy - 50) ** 2
        canvas[(ring > 16) & (ring <= 36)] = (20, 20, 20, 255)  # the dark outline of the dot
        grey = transformers._grey_on_white(canvas)
        self.assertEqual((grey.shape, grey.dtype), ((300, 300), np.uint8))
        self.assertEqual((int(grey[0, 0]), int(grey[50, 50]), int(grey[45, 100]), int(grey[50, 55])), (255, 255, 60, 20))
        # The same grey as Pillow's own compositing on white, where no dot is.
        flat = Image.alpha_composite(Image.new("RGBA", (300, 300), "white"), Image.fromarray(canvas, "RGBA"))
        self.assertEqual(int(np.asarray(flat.convert("RGB"))[45, 100, 0]), int(grey[45, 100]))
        boxes = transformers.label_lines(grey, [(50.0, 50.0)])
        self.assertEqual(sorted(boxes), [(0, 250, 40, 262), (61, 44, 190, 56)])
        self.assertEqual(int(grey[50, 55]), 255)  # the ring was painted white

    def test_each_dot_reads_its_own_label_and_a_cut_or_overprinted_label_gives_no_text(self):
        dots_at = ((50, 50), (150, 120), (250, 170), (60, 250), (220, 30), (150, 280))
        bars = (
            (61, 44, 129, 12),  # right of the first dot
            (10, 114, 129, 12),  # left of the second dot (moved by the map server)
            (261, 164, 39, 12),  # right of the third dot, runs to the tile edge
            (71, 240, 129, 20),  # right of the fourth dot, two lines printed over each other
            # the fifth dot has no label
            (161, 274, 120, 12),  # right of the sixth dot: two labels read as one line
        )
        _png, canvas = tile_png(300, dots=dots_at, bars=bars)
        before = canvas.copy()
        dots = [transformers.Dot(0, 0, col=col, row=row) for col, row in transformers.find_dots(canvas)]
        self.assertEqual([(round(dot.col), round(dot.row)) for dot in dots], [(220, 30), *dots_at[:4], (150, 280)])
        reader = FakeReader([" Ittigen_TRA12 ", "Ittigen_TRA3", "Ittigen_TRA5Ittigen_TRA6"])
        transformers.read_labels(canvas, dots, reader)
        self.assertEqual(
            {(round(dot.col), round(dot.row)): dot.raw_label for dot in dots},
            {(220, 30): "", (50, 50): "Ittigen_TRA12", (150, 120): "Ittigen_TRA3", (250, 170): "", (60, 250): "",
             (150, 280): "Ittigen_TRA5"},
        )
        # One crop per readable label: the ink and the white margin, grey on white.
        margin_x, margin_y = transformers.CROP_MARGIN
        self.assertEqual([crop.shape for crop in reader.crops], [(12 + 2 * margin_y, 129 + 2 * margin_x)] * 2 + [
            (12 + 2 * margin_y, 120 + 2 * margin_x)])
        first = reader.crops[0]
        self.assertEqual(str(first.dtype), "uint8")
        self.assertTrue((first[margin_y:-margin_y, margin_x:-margin_x] == 60).all())
        self.assertTrue((first[:margin_y] == 255).all() and (first[:, :margin_x] == 255).all())
        self.assertTrue((canvas == before).all())  # the tile itself is not changed

    def test_of_two_labels_in_one_line_the_dot_takes_the_one_at_its_end(self):
        self.assertEqual(transformers._own_label("Ittigen_TRA5Ittigen_TRA6", "left"), "Ittigen_TRA5")
        self.assertEqual(transformers._own_label("Ittigen_TRA5Ittigen_TRA6", "right"), "Ittigen_TRA6")
        self.assertEqual(transformers._own_label("Ittigen_TRA5", "right"), "Ittigen_TRA5")
        self.assertEqual(transformers._own_label("Strasse", "left"), "Strasse")
        self.assertEqual(transformers._own_label("TRA5Ittigen_TRA6", "left"), "TRA5")
        # A line that is not labels from end to end is given back whole, and is then no label.
        for text in ("x1_TRA5Ittigen_TRA6", "Ittigen_TRA5 Ittigen_TRA6", "Ittigen_TRA5Ittigen_TRA6x"):
            with self.subTest(text=text):
                self.assertEqual(transformers._own_label(text, "left"), text)
                self.assertIsNone(transformers.normalise_trafo(transformers._own_label(text, "right")))

    def test_a_line_wider_than_a_label_can_be_is_not_read(self):
        width = transformers.MAX_LINE_WIDTH
        self.assertEqual(width, 400)
        for bar, asked in ((width, 1), (width + 1, 0)):
            with self.subTest(bar=bar):
                _png, canvas = tile_png(600, dots=((50, 50),), bars=((61, 44, bar, 12),))
                dots = [transformers.Dot(0, 0, col=col, row=row) for col, row in transformers.find_dots(canvas)]
                reader = FakeReader(["Ittigen_TRA12"])
                transformers.read_labels(canvas, dots, reader)
                self.assertEqual((len(reader.crops), dots[0].raw_label), (asked, "Ittigen_TRA12" if asked else ""))

    def test_a_tile_without_a_label_line_does_not_ask_the_reader(self):
        _png, canvas = tile_png(300, dots=((50, 50),))
        dots = [transformers.Dot(0, 0, col=col, row=row) for col, row in transformers.find_dots(canvas)]
        reader = FakeReader()
        transformers.read_labels(canvas, dots, reader)
        self.assertEqual((reader.crops, dots[0].raw_label), ([], ""))

    @needs_opencv
    def test_the_reader_gives_the_model_normalised_lines_and_decodes_its_answer(self):
        """``LabelReader.read_lines`` with a stand-in for the model session (no model file): what it passes and returns."""
        import numpy as np

        seen = []

        class Session:
            def run(self, outputs, feed):
                (name, pixels), = feed.items()
                seen.append((outputs, name, pixels))
                if len(seen) > 1:
                    return [np.zeros((pixels.shape[0], 4, 7), dtype=np.float32)]
                # Steps of the two lines of the first call, as indexes of the alphabet "", A, b, _, 1, a Chinese
                # character, blank space. Index 5 scores highest in one step, but is not a character of a label.
                steps = [[1, 1, 0, 1, 2, 5, 0, 3], [4, 4, 3, 0, 0, 2, 2, 0]]
                scores = np.zeros((2, 8, 7), dtype=np.float32)
                for line, choices in enumerate(steps):
                    for step, choice in enumerate(choices):
                        scores[line, step, choice] = 0.9
                        scores[line, step, 4 if choice == 5 else 0] += 0.05
                return [scores]

        reader = transformers.LabelReader.__new__(transformers.LabelReader)
        reader._session = Session()
        reader._input = "x"
        reader._set_alphabet(["A", "b", "_", "1", "\u4e2d"])
        wide = np.full((16, 160), 255, dtype=np.uint8)
        narrow = np.zeros((16, 80), dtype=np.uint8)
        # The narrower line comes first in the batch; the texts come back in the order of the crops.
        (first_text, first_score, first_digits), (second_text, second_score, _digits) = reader.read_scored(
            [wide, narrow],
        )
        self.assertEqual((first_text, first_digits), ("1_b", 1.0))  # no "TRA" in the text: no digit score
        self.assertAlmostEqual(first_score, 0.9, places=5)
        # The score of a line is the mean score of its characters, among the characters a label can hold.
        self.assertEqual(second_text, "AAb1_")
        self.assertAlmostEqual(second_score, (0.9 * 4 + 0.05) / 5, places=5)
        # A line the model is not sure of gives no text: the second line is below the floor, the first is above it.
        self.assertEqual(transformers.MIN_CONFIDENCE, 0.8)
        seen.clear()
        self.assertEqual(reader.read_lines([wide, narrow]), ["1_b", ""])
        with patch.object(transformers, "MIN_CONFIDENCE", 0.95):
            seen.clear()
            self.assertEqual(reader.read_lines([wide, narrow]), ["", ""])
        with patch.object(transformers, "MIN_CONFIDENCE", 0.7):
            seen.clear()
            self.assertEqual(reader.read_lines([wide, narrow]), ["1_b", "AAb1_"])
        seen.clear()
        reader.read_lines([wide, narrow])
        outputs, name, pixels = seen[0]
        height = transformers.RECOGNITION_HEIGHT
        self.assertEqual((outputs, name, pixels.shape, str(pixels.dtype)), (None, "x", (2, 3, height, 480), "float32"))
        self.assertTrue((pixels[0, :, :, :240] == -1.0).all())  # black ink
        self.assertTrue((pixels[0, :, :, 240:] == 1.0).all())  # white padding up to the widest line
        self.assertTrue((pixels[1] == 1.0).all())
        self.assertEqual(reader.read_lines([]), [])
        # More lines than one batch holds: several calls of the model.
        seen.clear()
        seen.append(None)
        self.assertEqual(reader.read_lines([wide] * (transformers.RECOGNITION_BATCH + 1)), [""] * 17)
        self.assertEqual([entry[2].shape[0] for entry in seen[1:]], [transformers.RECOGNITION_BATCH, 1])

    def test_a_dot_with_a_cut_label_takes_the_reading_of_the_same_dot_in_the_neighbouring_tile(self):
        px = transformers.FETCH_PX
        metres = transformers.TILE_SIZE + 2 * transformers.TILE_OVERLAP
        buildings = [
            transformers.Building(1, "3063", 2600000.0, 1200000.0),
            transformers.Building(2, "3063", 2600300.0, 1200000.0),
        ]
        # One dot half a metre inside the second tile's core, 100 m north of the origin. The first tile shows it in its
        # overlap with a whole label, the second tile shows it at its left edge with a label that is cut there.
        row = round((transformers.TILE_SIZE + transformers.TILE_OVERLAP - 100.0) * px / metres - 0.5)
        col_first = round((transformers.TILE_SIZE + 0.5 + transformers.TILE_OVERLAP) * px / metres - 0.5)
        col_second = round((0.5 + transformers.TILE_OVERLAP) * px / metres - 0.5)
        first, _canvas = tile_png(px, dots=((col_first, row),), bars=((col_first - 141, row - 6, 130, 12),))
        second, _canvas = tile_png(px, dots=((col_second, row),), bars=((0, row - 6, col_second - 11, 12),))
        empty, _canvas = tile_png(px, dots=())

        def scan(pngs, texts):
            reader = FakeReader(texts)
            session = FakeSession(responses=[FakeResponse(png) for png in pngs])
            dots, tiles = transformers.scan_tiles(
                buildings, session=session, reader=reader, sleep=lambda seconds: None, clock=lambda: 0.0,
            )
            self.assertEqual((tiles, len(session.calls)), (2, 2))
            return [dot.raw_label for dot in dots], len(reader.crops)

        # The cut label is never given to the reader; the dot counts once, in the tile of its core.
        self.assertEqual(scan([first, second], ["Ittigen_TRA12"]), (["Ittigen_TRA12"], 1))
        # Without the neighbouring reading the dot has no name, rather than a wrong one.
        self.assertEqual(scan([empty, second], []), ([""], 0))

    def test_a_dot_at_a_core_border_is_counted_once_and_a_dot_of_a_cell_that_is_not_requested_is_kept(self):
        px = transformers.FETCH_PX
        metres = transformers.TILE_SIZE + 2 * transformers.TILE_OVERLAP
        buildings = [
            transformers.Building(1, "3063", 2600000.0, 1200000.0),
            transformers.Building(2, "3063", 2600300.0, 1200000.0),
        ]
        origin = transformers.grid_origin(buildings)

        def col(east, tile):
            return round((east - (origin[0] + tile * transformers.TILE_SIZE - transformers.TILE_OVERLAP)) * px / metres - 0.5)

        def row(north):
            return round((origin[1] + transformers.TILE_SIZE + transformers.TILE_OVERLAP - north) * px / metres - 0.5)

        border = origin[0] + transformers.TILE_SIZE
        # A dot on the border of the two cores: found one pixel (0.1 m) further west in the second tile than in the
        # first, so the first tile has it east of the border and the second tile west of it.
        first, _canvas = tile_png(px, dots=((col(border + 0.05, 0), row(origin[1] + 100.0)),))
        second, _canvas = tile_png(px, dots=(
            (col(border + 0.05, 1) - 1, row(origin[1] + 100.0)),
            # In the overlap north of the second tile: the cell above is not requested (no building near it).
            (col(border + 100.0, 1), row(origin[1] + transformers.TILE_SIZE + 10.0)),
        ))
        session = FakeSession(responses=[FakeResponse(first), FakeResponse(second)])
        dots, tiles = transformers.scan_tiles(
            buildings, session=session, reader=None, sleep=lambda seconds: None, clock=lambda: 0.0,
        )
        self.assertEqual(tiles, 2)
        self.assertEqual(
            sorted((round(dot.east - origin[0]), round(dot.north - origin[1])) for dot in dots), [(200, 100), (300, 210)],
        )

    def test_the_same_dot_seen_twice_is_kept_once_with_its_readable_label(self):
        limit = transformers.SAME_DOT_METRES
        dots = [
            transformers.Dot(1000.0, 1000.0, raw_label=""),
            transformers.Dot(1000.0 + limit - 0.1, 1000.0, raw_label="Ittigen_TRA12"),
            transformers.Dot(1000.0 + limit + 0.6, 1000.0, raw_label="Ittigen_TRA13"),
            transformers.Dot(2000.0, 2000.0, raw_label=""),
            transformers.Dot(2000.1, 2000.0, raw_label=""),
        ]
        self.assertEqual(
            [(dot.east, dot.raw_label) for dot in transformers._without_doubles(dots)],
            [(1000.0 + limit - 0.1, "Ittigen_TRA12"), (1000.0 + limit + 0.6, "Ittigen_TRA13"), (2000.0, "")],
        )
        self.assertEqual(transformers._without_doubles(dots[:1]), dots[:1])
        self.assertEqual(transformers._without_doubles([]), [])

    def test_the_reading_of_another_dot_is_never_borrowed(self):
        dots = [transformers.Dot(1000.0, 1000.0), transformers.Dot(2000.0, 2000.0, raw_label="Ittigen_TRA3")]
        limit = transformers.SAME_DOT_METRES
        transformers._borrow_from_neighbours(dots, [(1000.0 + limit + 0.1, 1000.0, "Ittigen_TRA12")])
        self.assertEqual([dot.raw_label for dot in dots], ["", "Ittigen_TRA3"])
        disputed = transformers._borrow_from_neighbours(dots, [(1000.0 + limit - 0.1, 1000.0, "Ittigen_TRA12"),
                                                               (2000.0, 2000.0, "Ittigen_TRA3")])
        self.assertEqual([dot.raw_label for dot in dots], ["Ittigen_TRA12", "Ittigen_TRA3"])
        self.assertEqual(disputed, 0)
        self.assertEqual(transformers._borrow_from_neighbours(dots, []), 0)
        self.assertEqual(transformers._borrow_from_neighbours([], [(0.0, 0.0, "Ittigen_TRA1")]), 0)

    def test_a_dot_that_two_tiles_read_differently_gets_no_label(self):
        """Two readable views of one dot that disagree: nobody knows which is right, so the dot has no name."""
        limit = transformers.SAME_DOT_METRES
        dots = [
            transformers.Dot(1000.0, 1000.0, raw_label="Ittigen_TRA12"),  # another tile reads TRA13
            transformers.Dot(2000.0, 2000.0, raw_label=""),  # two other tiles read it, and differently
            transformers.Dot(3000.0, 3000.0, raw_label=""),  # two other tiles read the same
            transformers.Dot(4000.0, 4000.0, raw_label="Ittigen_TRA7"),  # the other reading is of a dot further away
        ]
        spare = [
            (1000.0, 1000.0, "Ittigen_TRA12"), (1000.1, 1000.0, "Ittigen_TRA13"),
            (2000.1, 2000.0, "Ittigen_TRA20"), (2000.0, 2000.1, "Ittigen_TRA29"),
            (3000.1, 3000.0, "Ittigen_TRA30"), (3000.0, 3000.1, "Ittigen_TRA30"),
            (4000.0, 4000.0, "Ittigen_TRA7"), (4000.0 + limit + 0.1, 4000.0, "Ittigen_TRA8"),
        ]
        self.assertEqual(transformers._borrow_from_neighbours(dots, spare), 2)
        self.assertEqual([dot.raw_label for dot in dots], ["", "", "Ittigen_TRA30", "Ittigen_TRA7"])

    def test_a_scan_logs_how_many_dots_two_tiles_read_differently(self):
        px = transformers.FETCH_PX
        metres = transformers.TILE_SIZE + 2 * transformers.TILE_OVERLAP
        buildings = [
            transformers.Building(1, "3063", 2600000.0, 1200000.0),
            transformers.Building(2, "3063", 2600300.0, 1200000.0),
        ]
        # One dot 10 m inside the second core; both tiles show it with a whole label, and the reader reads two numbers.
        row = round((transformers.TILE_SIZE + transformers.TILE_OVERLAP - 100.0) * px / metres - 0.5)
        col_first = round((transformers.TILE_SIZE + 10.0 + transformers.TILE_OVERLAP) * px / metres - 0.5)
        col_second = round((10.0 + transformers.TILE_OVERLAP) * px / metres - 0.5)
        first, _canvas = tile_png(px, dots=((col_first, row),), bars=((col_first - 141, row - 6, 130, 12),))
        second, _canvas = tile_png(px, dots=((col_second, row),), bars=((col_second + 11, row - 6, 130, 12),))

        def scan(texts):
            session = FakeSession(responses=[FakeResponse(first), FakeResponse(second)])
            return transformers.scan_tiles(
                buildings, session=session, reader=FakeReader(texts), sleep=lambda seconds: None, clock=lambda: 0.0,
            )[0]

        with self.assertLogs("leg_platform.addresses.transformers", "INFO") as logs:
            dots = scan(["Ittigen_TRA12", "Ittigen_TRA72"])
        self.assertEqual([dot.raw_label for dot in dots], [""])
        self.assertIn("1 sightings of dots that two tiles read differently", logs.output[0])
        self.assertNotIn("TRA", logs.output[0])
        with self.assertNoLogs("leg_platform.addresses.transformers", "INFO"):
            self.assertEqual([dot.raw_label for dot in scan(["Ittigen_TRA12", "Ittigen_TRA12"])], ["Ittigen_TRA12"])


class ReaderLoadingTests(SimpleTestCase):
    """How the recognition model is found (D-118): the model file of the installed package, the package not imported."""

    def test_a_missing_model_is_an_import_error_before_any_package_is_loaded(self):
        with patch.object(transformers.importlib.util, "find_spec", return_value=None) as find_spec:
            with self.assertRaises(ImportError):
                transformers.LabelReader()
        find_spec.assert_called_once_with("rapidocr_onnxruntime")

    def test_the_module_imports_neither_the_ocr_package_nor_an_image_package_at_load(self):
        source = Path(transformers.__file__).read_text(encoding="utf-8")
        self.assertIsNone(re.search(r"^\s*(import|from)\s+rapidocr", source, re.MULTILINE))
        self.assertIsNone(re.search(r"^(import|from)\s+(numpy|scipy|cv2|PIL|onnxruntime)", source, re.MULTILINE))
        for gone in ("RapidOCR", "read_tile", "OCR_UPSCALE"):
            self.assertNotIn(gone, source)


class TileLimitTests(SimpleTestCase):
    def test_a_scan_needing_more_tiles_than_the_limit_is_refused_before_the_first_request(self):
        buildings = [
            transformers.Building(index, "3063", 2600000.0 + index * transformers.TILE_SIZE, 1200000.0)
            for index in range(transformers.MAX_TILES_PER_RUN + 1)
        ]
        session = FakeSession()
        with self.assertRaises(transformers.ScanFailure) as raised:
            transformers.scan_tiles(buildings, session=session, reader=None, sleep=lambda seconds: None, clock=lambda: 0.0)
        self.assertEqual(str(raised.exception), jobs.MAP_TOO_MANY_TILES)
        self.assertEqual(session.calls, [])

    def test_the_limits_are_the_documented_values(self):
        self.assertEqual(transformers.MAX_TILES_PER_RUN, 300)
        self.assertEqual(transformers.MAX_SCAN_SECONDS, 3600)
        self.assertEqual(transformers.TILE_PAUSE_SECONDS, 1.0)
        self.assertEqual(transformers.REQUEST_TIMEOUT, (10, 60))
        self.assertEqual(transformers.REQUEST_SECONDS, 60)
        self.assertEqual(transformers.MAX_TILE_BYTES, 16 * 1024 * 1024)
        # The overlap that keeps every label whole, at the unchanged scale of 10.24 pixels per metre.
        self.assertEqual((transformers.TILE_SIZE, transformers.TILE_PX, transformers.TILE_OVERLAP), (200.0, 2048, 25.0))
        self.assertEqual(transformers.FETCH_PX, 2560)
        self.assertEqual(transformers.FETCH_PX / (transformers.TILE_SIZE + 2 * transformers.TILE_OVERLAP), 10.24)


class TileBodyTests(SimpleTestCase):
    """What the answer of one tile may be (D-118): a PNG of the requested size, at most ``MAX_TILE_BYTES``."""

    def fetch(self, session):
        return transformers.fetch_tile(session, (0, 0, 1, 1), transformers.FETCH_PX, (10, 60))

    def test_a_tile_larger_than_the_limit_is_refused(self):
        session = FakeSession(responses=[FakeResponse(b"\x89PNG" + bytes(2048))])
        with patch.object(transformers, "MAX_TILE_BYTES", 1024), self.assertRaises(transformers.ScanFailure) as raised:
            self.fetch(session)
        self.assertEqual(str(raised.exception), jobs.MAP_ANSWER)

    @needs_packages
    def test_a_200_answer_typed_as_png_with_another_body_is_refused(self):
        for body in (b"<html>not a picture</html>", b"\x89PNG\r\n\x1a\n" + b"truncated", b""):
            with self.subTest(body=body[:12]), self.assertRaises(transformers.ScanFailure) as raised:
                self.fetch(FakeSession(responses=[FakeResponse(body, content_type="image/png")]))
            self.assertEqual(str(raised.exception), jobs.MAP_ANSWER)

    @needs_packages
    def test_a_compressed_answer_is_refused(self):
        png, _canvas = tile_png(transformers.FETCH_PX)
        for encoding in ("gzip", "br", "deflate"):
            with self.subTest(encoding=encoding), self.assertRaises(transformers.ScanFailure) as raised:
                self.fetch(FakeSession(responses=[FakeResponse(png, encoding=encoding)]))
            self.assertEqual(str(raised.exception), jobs.MAP_ANSWER)
        self.fetch(FakeSession(responses=[FakeResponse(png, encoding="identity")]))

    @needs_packages
    def test_a_png_of_another_size_is_refused(self):
        png, _canvas = tile_png(64)
        with self.assertRaises(transformers.ScanFailure) as raised:
            self.fetch(FakeSession(responses=[FakeResponse(png, content_type="image/png")]))
        self.assertEqual(str(raised.exception), jobs.MAP_ANSWER)


class _TrickleServer(socketserver.ThreadingTCPServer):
    """A test-only server on 127.0.0.1 whose tile trickles: one byte every 0.3 s, as a faulty map server may do."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, content_type="image/png", drip=b"\x89"):
        self.closed = threading.Event()  # the client side went away
        self.connected = threading.Event()
        self.content_type = content_type
        self.drip = drip
        super().__init__(("127.0.0.1", 0), _TrickleHandler)

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server_address[1]}/ogc/"


class _TrickleHandler(socketserver.BaseRequestHandler):
    DRIP = 0.3
    LIFETIME = 20  # never longer than this, whatever the client does

    def handle(self):
        server = self.server
        server.connected.set()
        request = b""
        while b"\r\n\r\n" not in request:
            chunk = self.request.recv(4096)
            if not chunk:
                server.closed.set()
                return
            request += chunk
        ended = time.monotonic() + self.LIFETIME
        try:
            self.request.sendall(f"HTTP/1.1 200 OK\r\nContent-Type: {server.content_type}\r\n\r\n".encode())
            while time.monotonic() < ended:
                self.request.sendall(server.drip)
                time.sleep(self.DRIP)
        except OSError:
            pass
        server.closed.set()


class TileDeadlineTests(SimpleTestCase):
    """The hard total deadline of one tile request (review finding 1 of D-118, the rule of D-117 for downloads).

    A socket timeout limits one wait only; a server that trickles bytes must not hold the scan. The test replaces only
    the approved map address (a seam: the local server speaks plain HTTP); the logic under test is the real one.
    """

    def test_a_tile_that_trickles_is_cut_off_at_the_request_deadline(self):
        server = _TrickleServer()
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close()))
        with patch.object(transformers, "WMS_URL", server.url), \
                patch.object(importer, "APPROVED_WMS_URLS", frozenset({server.url})):
            started = time.monotonic()
            with self.assertRaises(transformers.ScanFailure) as raised:
                transformers.fetch_tile(
                    transformers.make_session(), (0, 0, 1, 1), transformers.FETCH_PX, (10, 60), seconds=1.0,
                )
            elapsed = time.monotonic() - started
        self.assertEqual(str(raised.exception), jobs.MAP_TOO_LONG)
        self.assertTrue(server.connected.is_set())
        self.assertGreaterEqual(elapsed, 0.9)
        self.assertLess(elapsed, 4.0, f"the tile request was held for {elapsed:.1f} s")
        # The socket was shut down (the server sees the client leave) and no helper thread is left behind.
        self.assertTrue(server.closed.wait(5), "the connection was not closed")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and any(t.name == "transformer-tile" for t in threading.enumerate()):
            time.sleep(0.05)
        self.assertFalse(any(t.name == "transformer-tile" for t in threading.enumerate()))

    @needs_packages
    def test_each_request_gets_its_own_limit_and_never_more_than_the_rest_of_the_run(self):
        buildings = [
            transformers.Building(1, "3063", 2600000.0, 1200000.0),
            transformers.Building(2, "3063", 2600000.0 + transformers.TILE_SIZE, 1200000.0),
        ]
        clock_value = [0.0]
        limits = []

        def fetch(session, bbox, px, timeout, seconds=None):
            limits.append(seconds)
            if len(limits) == 1:
                clock_value[0] += transformers.MAX_SCAN_SECONDS - 30.0  # the first request leaves 30 s of the run
            return None

        with patch.object(transformers, "fetch_tile", side_effect=fetch),                 patch.object(transformers, "find_dots", return_value=[]):
            transformers.scan_tiles(
                buildings, session=None, reader=None, sleep=lambda seconds: None, clock=lambda: clock_value[0],
            )
        self.assertEqual(limits, [transformers.REQUEST_SECONDS, 30.0])


@needs_packages
class PolitenessTests(SimpleTestCase):
    def two_cells(self):
        return [
            transformers.Building(1, "3063", 2600000.0, 1200000.0),
            transformers.Building(2, "3063", 2600000.0 + transformers.TILE_SIZE, 1200000.0),
        ]

    def test_one_request_at_a_time_with_a_pause_of_at_least_a_second_and_no_redirects(self):
        png, _canvas = tile_png(transformers.FETCH_PX)
        clock_value = [1000.0]
        starts = []
        sleeps = []
        calls = []

        def clock():
            return clock_value[0]

        def sleep(seconds):
            sleeps.append(seconds)
            clock_value[0] += seconds

        def get(url, **kwargs):
            starts.append(clock_value[0])
            calls.append({"url": url, **kwargs})
            clock_value[0] += 0.2  # every request takes 0.2 seconds
            return FakeResponse(png)

        session = FakeSession()
        session.get = get
        dots, tiles = transformers.scan_tiles(self.two_cells(), session=session, reader=None, sleep=sleep, clock=clock)
        self.assertEqual((len(calls), tiles), (2, 2))
        self.assertGreaterEqual(starts[1] - (starts[0] + 0.2), transformers.TILE_PAUSE_SECONDS - 1e-9)
        self.assertEqual(len(sleeps), 1)
        for call in calls:
            self.assertEqual(call["url"], importer.TRANSFORMER_WMS_URL)
            self.assertIs(call["allow_redirects"], False)
            self.assertIs(call["verify"], True)
            self.assertEqual(call["timeout"], transformers.REQUEST_TIMEOUT)

    def test_the_time_limit_stops_the_scan_and_no_request_follows_it(self):
        png, _canvas = tile_png(transformers.FETCH_PX)
        clock_value = [0.0]
        calls = []

        def get(url, **kwargs):
            calls.append(kwargs)
            clock_value[0] += transformers.MAX_SCAN_SECONDS  # one request uses up the whole run
            return FakeResponse(png)

        session = FakeSession()
        session.get = get
        with self.assertRaises(transformers.ScanFailure) as raised:
            transformers.scan_tiles(
                self.two_cells(), session=session, reader=None, sleep=lambda seconds: None, clock=lambda: clock_value[0],
            )
        self.assertEqual(str(raised.exception), jobs.MAP_TOO_LONG)
        self.assertEqual(len(calls), 1)

    def test_a_redirect_a_wrong_type_or_an_unreachable_server_gives_a_fixed_reason(self):
        cases = (
            (FakeSession(responses=[FakeResponse(status=302, content_type="text/html")]), jobs.MAP_ANSWER),
            (FakeSession(responses=[FakeResponse(b"<html>", content_type="text/html")]), jobs.MAP_ANSWER),
            (FakeSession(error=requests.ConnectionError("no route")), jobs.MAP_UNREACHABLE),
        )
        for session, reason in cases:
            with self.subTest(reason=reason), self.assertRaises(transformers.ScanFailure) as raised:
                transformers.fetch_tile(session, (0, 0, 1, 1), transformers.FETCH_PX, (10, 60))
            self.assertEqual(str(raised.exception), reason)

    def test_the_session_has_no_proxy_or_netrc_and_names_the_purpose(self):
        session = transformers.make_session()
        self.assertIs(session.trust_env, False)
        self.assertIn("LEG-Platform", session.headers["User-Agent"])
        self.assertIn("transformer", session.headers["User-Agent"])

    def test_only_the_approved_map_address_is_requested(self):
        with patch.object(transformers, "WMS_URL", "https://example.org/ogc/"):
            with self.assertRaises(transformers.ScanFailure):
                transformers.fetch_tile(FakeSession(png=b""), (0, 0, 1, 1), transformers.FETCH_PX, (10, 60))

    def test_the_allowlist_of_the_import_code_holds_only_the_map_host(self):
        self.assertEqual(importer.APPROVED_WMS_URLS, frozenset({"https://qgisserver-extern.bkw.ch/ogc/"}))


class StoreTests(TestCase):
    databases = {"default", "addresses"}

    def setUp(self):
        publish([
            {"egid": 1001, "postal_code": "3063", "municipality": "Ittigen", "easting": 2600001, "northing": 1200001},
            {"egid": 1002, "postal_code": "3063", "municipality": "Ittigen", "easting": 2600002, "northing": 1200002},
            {"egid": 2001, "postal_code": "3065", "municipality": "Bolligen", "easting": 2600003, "northing": 1200003},
        ])
        ServiceMunicipality.objects.create(name="Ittigen", canton="BE")
        ServiceMunicipality.objects.create(name="Bolligen", canton="BE")
        self.claim = running_scan()

    def store(self, stations, municipalities):
        result = transformers.Result(
            municipalities=tuple(municipalities), buildings=len(stations), with_name=0, tiles=1,
            stations=tuple(transformers.Station(*row) for row in stations),
        )
        transformers.store(result, self.claim.token, timezone.now())
        return result

    def rows(self, municipality):
        return sorted(TransformerStation.objects.filter(municipality=municipality).values_list("egid", "name", "match"))

    def test_a_scan_replaces_only_the_rows_of_the_municipalities_it_scanned(self):
        self.store([(1001, "Ittigen", "Ittigen_TRA12", "exact"), (1002, "Ittigen", "", "none"),
                    (2001, "Bolligen", "Bolligen_TRA3", "fallback")], ("Bolligen", "Ittigen"))
        self.store([(1001, "Ittigen", "Ittigen_TRA5", "exact")], ("Ittigen",))
        self.assertEqual(self.rows("Ittigen"), [(1001, "Ittigen_TRA5", "exact")])
        self.assertEqual(self.rows("Bolligen"), [(2001, "Bolligen_TRA3", "fallback")])

    def test_a_scan_replaces_the_rows_of_scans_by_postal_code_of_its_buildings_only(self):
        """Rows from before the municipalities (an empty municipality) outside the scan stay: a scan of the wrong
        municipality must not empty the stations of the right one."""
        TransformerStation.objects.create(egid=7001, municipality="", name="TRA1", match="exact", scanned_at=timezone.now())
        TransformerStation.objects.create(egid=1001, municipality="", name="TRA2", match="exact", scanned_at=timezone.now())
        self.store([(1001, "Ittigen", "Ittigen_TRA12", "exact")], ("Ittigen",))
        self.assertEqual(sorted(TransformerStation.objects.values_list("egid", "municipality", "name")),
                         [(1001, "Ittigen", "Ittigen_TRA12"), (7001, "", "TRA1")])
        # A first scan of another municipality, with no building of the earlier rows, leaves them too.
        self.store([(2001, "Bolligen", "Bolligen_TRA3", "exact")], ("Bolligen",))
        self.assertEqual(sorted(TransformerStation.objects.filter(municipality="").values_list("egid", "name")),
                         [(7001, "TRA1")])

    def test_a_row_whose_egid_left_the_generation_is_not_shown_by_a_lookup(self):
        self.store([(1001, "Ittigen", "Ittigen_TRA12", "exact"), (9999, "Ittigen", "Ittigen_TRA9", "exact")], ("Ittigen",))
        self.assertEqual(transformers.station_of(1001), {"name": "Ittigen_TRA12", "match": "exact"})
        self.assertIsNone(transformers.station_of(9999))

    def test_a_generation_replaced_while_it_was_read_does_not_count_as_no_station(self):
        # An import deletes the generation it replaced right after the switch (D-075): the lookup reads the published
        # generation once more instead of answering "no station" (which would remove a derived circuit).
        self.store([(1001, "Ittigen", "Ittigen_TRA12", "exact")], ("Ittigen",))
        published = transformers.published_generation()
        with patch.object(transformers, "published_generation", side_effect=[uuid.uuid4(), published]):
            self.assertEqual(transformers.station_of(1001), {"name": "Ittigen_TRA12", "match": "exact"})
        with patch.object(transformers, "published_generation", side_effect=[uuid.uuid4(), None]):
            self.assertIsNone(transformers.station_of(1001))

    def test_a_building_moved_to_another_municipality_keeps_one_row(self):
        self.store([(1001, "Ittigen", "Ittigen_TRA12", "exact")], ("Ittigen",))
        self.store([(1001, "Bolligen", "Bolligen_TRA4", "exact")], ("Bolligen",))
        self.assertEqual(TransformerStation.objects.filter(egid=1001).count(), 1)

    def test_a_failed_scan_changes_nothing_and_its_reason_stays_visible(self):
        self.store([(1001, "Ittigen", "Ittigen_TRA12", "exact")], ("Ittigen",))
        jobs.record_failure(running_scan(self.claim.token), transformers.ScanFailure(jobs.MAP_UNREACHABLE))
        self.assertEqual(self.rows("Ittigen"), [(1001, "Ittigen_TRA12", "exact")])
        job = ImportRequest.objects.get(pk=1)
        self.assertEqual((job.last_transformer_state, job.last_transformer_error), ("failed", jobs.MAP_UNREACHABLE))
        self.assertEqual(status.build()["sources"][2]["error"], str(status.REASONS[jobs.MAP_UNREACHABLE]))

    def test_every_fixed_reason_of_the_scan_has_a_sentence_for_the_page(self):
        for reason in sorted(jobs.TRANSFORMER_FAILURES):
            with self.subTest(reason=reason):
                self.assertIn(reason, status.REASONS)
                jobs.record_failure(running_scan(self.claim.token), transformers.ScanFailure(reason))
                self.assertEqual(ImportRequest.objects.get(pk=1).last_transformer_error, reason)

    def test_a_later_success_replaces_the_failure_and_sets_the_statistic(self):
        jobs.record_failure(running_scan(self.claim.token), transformers.ScanFailure(jobs.MAP_UNREACHABLE))
        claimed = running_scan(self.claim.token)
        result = transformers.Result(
            municipalities=("Bolligen", "Ittigen"), buildings=2, with_name=1, tiles=2,
            stations=(transformers.Station(1001, "Ittigen", "Ittigen_TRA12", "exact"),
                      transformers.Station(1002, "Ittigen", "", "none")),
        )
        transformers.store(result, claimed.token, timezone.now())
        jobs.record_success(claimed, 2, transformer=result)
        job = ImportRequest.objects.get(pk=1)
        self.assertEqual((job.last_transformer_state, job.last_transformer_error), ("succeeded", ""))
        self.assertEqual((job.last_transformer_buildings, job.last_transformer_with_name), (2, 1))
        self.assertEqual(job.last_transformer_municipalities, "Bolligen, Ittigen")

    def test_a_server_without_the_reader_gets_a_fixed_reason_and_requests_nothing(self):
        session = FakeSession()
        with patch.object(transformers, "LabelReader", side_effect=ImportError("not installed")):
            with self.assertRaises(transformers.ScanFailure) as raised:
                transformers.run_scan(self.claim.token, session=session)
        self.assertEqual(str(raised.exception), jobs.SCAN_READER_MISSING)
        self.assertEqual(session.calls, [])
        self.assertEqual(self.rows("Ittigen"), [])

    def test_a_lost_claim_writes_nothing(self):
        ImportRequest.objects.filter(pk=1).update(claim_token=uuid.uuid4())
        with self.assertRaises(importer.ImportFailure):
            self.store([(1001, "Ittigen", "Ittigen_TRA1", "exact")], ("Ittigen",))
        self.assertEqual(self.rows("Ittigen"), [])

    def test_the_buildings_are_those_of_the_municipalities_with_an_egid_and_a_position(self):
        Address.objects.all().delete()
        Municipality.objects.all().delete()
        publish([
            {"egid": 1001, "postal_code": "3063", "municipality": "Ittigen", "easting": 2600001, "northing": 1200001},
            {"egid": 1001, "postal_code": "3063", "municipality": "Ittigen", "easting": 2600009, "northing": 1200009},
            {"egid": None, "postal_code": "3063", "municipality": "Ittigen", "easting": 2600002, "northing": 1200002},
            {"egid": 1003, "postal_code": "3063", "municipality": "Ittigen", "easting": None, "northing": None},
            # The postal code of Ittigen in another municipality, and another postal code in Ittigen.
            {"egid": 1004, "postal_code": "3063", "municipality": "Bolligen", "easting": 2600004, "northing": 1200004},
            {"egid": 1005, "postal_code": "3065", "municipality": "Ittigen", "easting": 2600005, "northing": 1200005},
            {"egid": 1006, "postal_code": "3063", "easting": 2600006, "northing": 1200006},
        ], generation=Directory.objects.get(pk=1).generation)
        generation = transformers.published_generation()
        self.assertEqual(
            [(b.egid, b.municipality, b.east) for b in transformers.load_buildings([("Ittigen", "BE")], generation)],
            [(1001, "Ittigen", 2600001.0), (1005, "Ittigen", 2600005.0)],
        )
        self.assertEqual(transformers.load_buildings([], generation), [])
        self.assertEqual(transformers.load_buildings([("Ittigen", "BE")], None), [])

    def test_a_municipality_is_selected_by_its_name_and_its_canton(self):
        """The same name in another canton is another municipality: never selected in its place (D-118)."""
        generation = transformers.published_generation()
        other = Municipality.objects.create(generation=generation, name="Wald", canton="ZH")
        Address.objects.create(
            generation=generation, street="Example Street", house_number="1", postal_code="8636", locality="Town",
            egid=3001, easting=2700001, northing=1240001, municipality=other,
        )
        self.assertEqual([b.egid for b in transformers.load_buildings([("Wald", "ZH")], generation)], [3001])
        with self.assertRaises(transformers.ScanFailure) as raised:
            transformers.load_buildings([("Wald", "BE")], generation)
        self.assertEqual(str(raised.exception), jobs.SCAN_MUNICIPALITY_UNKNOWN)
        with self.assertRaises(transformers.ScanFailure):
            transformers.load_buildings([("Ittigen", "BE"), ("Ittigen", "ZH")], generation)
        ServiceMunicipality.objects.all().delete()
        ServiceMunicipality.objects.create(name="Wald", canton="BE")
        self.assertEqual(transformers.service_municipalities(), [("Wald", "BE")])
        session = FakeSession()
        self.assertEqual(self.scan_failure(session=session), jobs.SCAN_MUNICIPALITY_UNKNOWN)
        self.assertEqual(session.calls, [])

    def test_the_buildings_of_another_generation_are_not_selected(self):
        old = uuid.uuid4()
        municipality = Municipality.objects.create(generation=old, name="Ittigen", canton="BE")
        Address.objects.create(
            generation=old, street="Old", house_number="1", postal_code="3063", locality="Town", egid=5,
            easting=2600001, northing=1200001, municipality=municipality,
        )
        self.assertEqual(
            sorted(b.egid for b in transformers.load_buildings([("Ittigen", "BE")], transformers.published_generation())),
            [1001, 1002],
        )

    def scan_failure(self, **kwargs):
        with self.assertRaises(transformers.ScanFailure) as raised:
            transformers.run_scan(self.claim.token, reader=FakeReader(), sleep=lambda seconds: None, **kwargs)
        return str(raised.exception)

    def test_without_a_chosen_municipality_nothing_is_requested(self):
        ServiceMunicipality.objects.all().delete()
        session = FakeSession()
        self.assertEqual(self.scan_failure(session=session), jobs.SCAN_NO_MUNICIPALITIES)
        self.assertEqual(session.calls, [])

    def test_a_directory_without_municipalities_or_without_a_chosen_one_is_a_fixed_reason(self):
        session = FakeSession()
        ServiceMunicipality.objects.create(name="Nowhere", canton="BE")
        self.assertEqual(self.scan_failure(session=session), jobs.SCAN_MUNICIPALITY_UNKNOWN)
        Municipality.objects.all().delete()
        self.assertEqual(self.scan_failure(session=session), jobs.SCAN_NO_MUNICIPALITY_DATA)
        self.assertEqual(session.calls, [])
        self.assertEqual(TransformerStation.objects.count(), 0)

    def test_without_a_published_address_directory_the_scan_says_so_and_stores_nothing(self):
        self.store([(1001, "Ittigen", "Ittigen_TRA12", "exact")], ("Ittigen",))
        session = FakeSession(error=AssertionError("no request is made"))
        Directory.objects.filter(pk=1).update(row_count=0)
        # The row the import creates before its first publication (no addresses) is no directory.
        self.assertEqual(self.scan_failure(session=session), jobs.SCAN_NO_DIRECTORY)
        Directory.objects.all().delete()
        self.assertEqual(self.scan_failure(session=session), jobs.SCAN_NO_DIRECTORY)
        # The municipalities are named first, also without a directory.
        ServiceMunicipality.objects.all().delete()
        self.assertEqual(self.scan_failure(session=session), jobs.SCAN_NO_MUNICIPALITIES)
        self.assertEqual(session.calls, [])
        self.assertEqual(self.rows("Ittigen"), [(1001, "Ittigen_TRA12", "exact")])
        jobs.record_failure(self.claim, transformers.ScanFailure(jobs.SCAN_NO_DIRECTORY))
        with translation.override("de-ch"):
            row = status.build()["sources"][2]
        self.assertEqual(row["error"], (
            "Das Adressverzeichnis wurde noch nicht importiert. Importieren Sie es zuerst und starten Sie dann die "
            "Auswertung der Trafostationen erneut."
        ))

    def test_a_read_error_of_the_directory_is_not_reported_as_not_imported(self):
        # A broken or locked file must stay an unexpected failure, not send the operator to import it again.
        session = FakeSession(error=AssertionError("no request is made"))
        with patch.object(transformers, "published_generation", side_effect=DatabaseError("x")):
            with self.assertRaises(DatabaseError) as raised:
                transformers.run_scan(self.claim.token, session=session, reader=FakeReader(), sleep=lambda seconds: None)
        self.assertEqual(session.calls, [])
        jobs.record_failure(self.claim, raised.exception)
        job = ImportRequest.objects.get(pk=1)
        self.assertEqual((job.last_transformer_state, job.last_transformer_error), ("failed", jobs.UNEXPECTED_FAILURE))

    @needs_packages
    def test_buildings_outside_their_fetched_boundary_refuse_the_scan_before_the_first_tile(self):
        """The address directory and the boundary must describe the same municipality (D-118)."""
        self.store([(1001, "Ittigen", "Ittigen_TRA12", "exact")], ("Ittigen",))
        # The buildings are at about 2600002 / 1200002; this boundary of Ittigen lies 50 km away.
        session = MapSession(None, {
            "Bolligen": boundary_answer("Bolligen"), "Ittigen": boundary_answer("Ittigen", west=2650000.0),
        })
        self.assertEqual(self.scan_failure(session=session), jobs.SCAN_AREA_MISMATCH)
        self.assertEqual([call["url"] for call in session.calls], [boundaries.FIND_URL, boundaries.FIND_URL])
        self.assertEqual(self.rows("Ittigen"), [(1001, "Ittigen_TRA12", "exact")])
        # 99 of 100 buildings inside pass, 98 of 100 do not.
        area = square("Ittigen", 0.0, 0.0, 1000.0)
        inside = [transformers.Building(index, "Ittigen", 10.0 + index, 10.0) for index in range(98)]
        out = [transformers.Building(900 + index, "Ittigen", 5000.0, 10.0 + index) for index in range(2)]
        self.assertEqual(transformers.AREA_BUILDING_SHARE, 0.99)
        transformers.require_buildings_inside(inside + [transformers.Building(98, "Ittigen", 500.0, 500.0), out[0]], [area])
        with self.assertRaises(transformers.ScanFailure) as raised:
            transformers.require_buildings_inside(inside + out, [area])
        self.assertEqual(str(raised.exception), jobs.SCAN_AREA_MISMATCH)

    def test_a_result_that_names_far_fewer_buildings_than_the_stored_rows_is_refused(self):
        """A map that changed must not empty the stations (and with them the derived circuits)."""
        named = [(egid, "Ittigen", "Ittigen_TRA12", "exact") for egid in range(1, 11)]
        self.store(named, ("Ittigen",))
        self.assertEqual(transformers.NAMED_SHARE_KEPT, 0.5)
        fewer = [(egid, "Ittigen", "Ittigen_TRA12" if egid <= 4 else "", "exact" if egid <= 4 else "none") for egid in range(1, 11)]
        with self.assertRaises(transformers.ScanFailure) as raised:
            self.store(fewer, ("Ittigen",))
        self.assertEqual(str(raised.exception), jobs.SCAN_NAMES_DROPPED)
        self.assertEqual(len(self.rows("Ittigen")), 10)
        self.assertEqual(TransformerStation.objects.exclude(name="").count(), 10)
        with self.assertRaises(transformers.ScanFailure):
            self.store([], ("Ittigen",))
        # Half of them is accepted; another municipality is judged by its own rows; more names are never refused.
        half = [(egid, "Ittigen", "Ittigen_TRA12" if egid <= 5 else "", "exact") for egid in range(1, 11)]
        self.store(half + [(2001, "Bolligen", "", "none")], ("Bolligen", "Ittigen"))
        self.assertEqual(TransformerStation.objects.exclude(name="").count(), 5)
        self.store(named, ("Ittigen",))

    def test_the_first_scan_after_the_update_is_judged_against_the_rows_of_scans_by_postal_code(self):
        """Rows with an empty municipality name the same buildings: a first scan without names must not empty them."""
        for egid in range(1, 11):
            TransformerStation.objects.create(
                egid=egid, municipality="", name="TRA12", match="exact", scanned_at=timezone.now(),
            )
        # Rows of buildings outside the result do not count, whatever their number.
        for egid in range(101, 131):
            TransformerStation.objects.create(
                egid=egid, municipality="", name="TRA99", match="exact", scanned_at=timezone.now(),
            )
        self.assertEqual(transformers.named_before("Ittigen", range(1, 11)), 10)
        with self.assertRaises(transformers.ScanFailure) as raised:
            self.store([(egid, "Ittigen", "", "none") for egid in range(1, 11)], ("Ittigen",))
        self.assertEqual(str(raised.exception), jobs.SCAN_NAMES_DROPPED)
        self.assertEqual(TransformerStation.objects.filter(municipality="").exclude(name="").count(), 40)
        # A first scan that names them is stored and replaces the rows of the earlier scans of its buildings.
        with self.assertLogs("leg_platform.addresses.transformers", "WARNING") as logs:
            with self.assertRaises(transformers.ScanFailure):
                self.store([(egid, "Ittigen", "Ittigen_TRA12" if egid < 5 else "", "exact") for egid in range(1, 11)], ("Ittigen",))
        self.assertIn("4 buildings of Ittigen got a name, the stored rows name 10", logs.output[0])
        self.store([(egid, "Ittigen", "Ittigen_TRA12", "exact") for egid in range(1, 11)], ("Ittigen",))
        # The rows of the scanned buildings are replaced; the rows of buildings outside the result stay.
        self.assertEqual(sorted(TransformerStation.objects.filter(municipality="").values_list("egid", flat=True)),
                         list(range(101, 131)))
        self.assertEqual(len(self.rows("Ittigen")), 10)

    @needs_packages
    def test_dots_without_one_readable_label_refuse_the_scan_while_stored_rows_name_the_buildings(self):
        buildings = [transformers.Building(1001, "Ittigen", 2600001.0, 1200001.0)]
        area = square("Ittigen", 2599000.0, 1199000.0, 2000.0)
        unread = [transformers.Dot(2600002.0, 1200001.0, raw_label=""), transformers.Dot(2600009.0, 1200001.0, raw_label="x")]
        dots = transformers.settle_names(unread, [area], buildings)
        transformers.require_labels_read(buildings, dots)  # nothing stored yet: a first scan of an empty map is stored
        TransformerStation.objects.create(egid=1001, municipality="", name="TRA12", match="exact", scanned_at=timezone.now())
        with self.assertLogs("leg_platform.addresses.transformers", "WARNING") as logs:
            with self.assertRaises(transformers.ScanFailure) as raised:
                transformers.require_labels_read(buildings, dots)
        self.assertEqual(str(raised.exception), jobs.SCAN_NO_LABEL_FORM)
        self.assertIn("no label of Ittigen could be read", logs.output[0])
        # No dot at all is left to ``require_names_kept``; a named dot passes.
        transformers.require_labels_read(buildings, [])
        named = transformers.settle_names(
            [transformers.Dot(2600002.0, 1200001.0, raw_label="Ittigen_TRA1")], [area], buildings,
        )
        transformers.require_labels_read(buildings, named)

    @needs_packages
    def test_a_whole_scan_without_a_readable_label_is_refused_and_keeps_the_rows_of_the_earlier_scans(self):
        px = transformers.FETCH_PX
        for egid in (1001, 1002):
            TransformerStation.objects.create(egid=egid, municipality="", name="TRA12", match="exact", scanned_at=timezone.now())
        ServiceMunicipality.objects.filter(name="Bolligen").delete()
        png, _canvas = tile_png(px, dots=((300, 300), (300, 500)))  # dots, no label
        session = MapSession(png, {"Ittigen": boundary_answer("Ittigen")})
        self.assertEqual(self.scan_failure(session=session, clock=lambda: 0.0), jobs.SCAN_NO_LABEL_FORM)
        # And without any dot (an empty map): refused by the drop against the stored rows.
        empty, _canvas = tile_png(px, dots=())
        session = MapSession(empty, {"Ittigen": boundary_answer("Ittigen")})
        self.assertEqual(self.scan_failure(session=session, clock=lambda: 0.0), jobs.SCAN_NAMES_DROPPED)
        self.assertEqual(TransformerStation.objects.filter(municipality="", name="TRA12").count(), 2)

    @needs_packages
    def test_labels_without_a_clear_form_refuse_the_scan_and_store_nothing(self):
        px = transformers.FETCH_PX
        self.store([(1001, "Ittigen", "Ittigen_TRA12", "exact")], ("Ittigen",))
        png, _canvas = tile_png(px, dots=((300, 300), (300, 500)), bars=((311, 294, 130, 12), (311, 494, 130, 12)))
        session = MapSession(png, {
            "Bolligen": boundary_answer("Bolligen", west=2610000.0), "Ittigen": boundary_answer("Ittigen"),
        })
        ServiceMunicipality.objects.filter(name="Bolligen").delete()
        with self.assertRaises(transformers.ScanFailure) as raised:
            transformers.run_scan(
                self.claim.token, session=session, reader=FakeReader(["Ittigen_TRA1", "Bolligen_TRA2"]),
                sleep=lambda seconds: None, clock=lambda: 0.0,
            )
        self.assertEqual(str(raised.exception), jobs.SCAN_NO_LABEL_FORM)
        self.assertEqual(self.rows("Ittigen"), [(1001, "Ittigen_TRA12", "exact")])

    @needs_packages
    def test_a_scan_asks_again_for_a_dot_without_a_label_after_the_tiles_and_before_the_guards(self):
        px = transformers.FETCH_PX
        ServiceMunicipality.objects.filter(name="Bolligen").delete()
        # Two buildings that the stored rows name; the tile alone reads one label, the picture of the dot the other.
        Address.objects.all().delete()
        Municipality.objects.all().delete()
        publish([
            {"egid": 1, "postal_code": "3063", "municipality": "Ittigen", "easting": 2600050, "northing": 1200050},
            {"egid": 2, "postal_code": "3063", "municipality": "Ittigen", "easting": 2600150, "northing": 1200050},
        ], generation=Directory.objects.get(pk=1).generation)
        for egid in (1, 2):
            TransformerStation.objects.create(egid=egid, municipality="Ittigen", name="Ittigen_TRA1", match="exact", scanned_at=timezone.now())
        metres = transformers.TILE_SIZE + 2 * transformers.TILE_OVERLAP
        origin = (2600050 - transformers.CELL_MARGIN, 1200050 - transformers.CELL_MARGIN)

        def pixel(east, north):
            col = (east - (origin[0] - transformers.TILE_OVERLAP)) * px / metres - 0.5
            row = ((origin[1] + transformers.TILE_SIZE + transformers.TILE_OVERLAP) - north) * px / metres - 0.5
            return round(col), round(row)

        first, second = pixel(2600051, 1200050), pixel(2600151, 1200050)
        # The first dot has a label in the tile, the second has none (as in a tight row).
        png, _canvas = tile_png(px, dots=(first, second), bars=((first[0] + 11, first[1] - 6, 130, 12),))
        centre = transformers.ZOOM_PX // 2
        zoomed, _canvas = tile_png(transformers.ZOOM_PX, dots=((centre, centre),), bars=((centre + 11, centre - 6, 130, 12),))
        session = MapSession(png, {"Ittigen": boundary_answer("Ittigen")}, zoomed=[zoomed])
        pauses = []
        progress = Progress()
        phases = []
        original_phase = progress.phase

        def phase(name):
            phases.append(name)
            original_phase(name)

        progress.phase = phase
        result = transformers.run_scan(
            self.claim.token, session=session, reader=FakeReader(["Ittigen_TRA12", "Ittigen_TRA13"]),
            sleep=pauses.append, clock=lambda: 0.0, progress=progress,
        )
        # The steps of the scan in words on the page (D-132 amendment 2026-12-19): the tiles, the second reading and the
        # matching, the saving.
        self.assertEqual(phases, ["scanning", "matching", "publishing"])
        self.assertEqual(progress.units()["done"], progress.units()["total"])
        self.assertEqual(
            [(call["url"], call.get("params", {}).get("WIDTH")) for call in session.calls],
            [(boundaries.FIND_URL, None), (transformers.WMS_URL, px), (transformers.WMS_URL, transformers.ZOOM_PX)],
        )
        self.assertEqual(pauses, [transformers.TILE_PAUSE_SECONDS])  # before the picture of the dot
        self.assertEqual((result.tiles, result.with_name), (1, 2))
        self.assertEqual(self.rows("Ittigen"), [(1, "Ittigen_TRA12", "exact"), (2, "Ittigen_TRA13", "exact")])

    @needs_packages
    def test_a_failing_picture_of_a_dot_fails_the_whole_scan_and_keeps_the_stored_rows(self):
        px = transformers.FETCH_PX
        ServiceMunicipality.objects.filter(name="Bolligen").delete()
        self.store([(1001, "Ittigen", "Ittigen_TRA12", "exact"), (1002, "Ittigen", "Ittigen_TRA12", "exact")], ("Ittigen",))
        # Two dots in the tile, one with a label; the picture asked for the other one is answered with an error.
        png, _canvas = tile_png(px, dots=((300, 300), (300, 500)), bars=((311, 294, 130, 12),))
        for answer, reason in (
            (FakeResponse(b"refused", status=400, content_type="text/xml"), jobs.MAP_ANSWER),
            (requests.ConnectionError("down"), jobs.MAP_UNREACHABLE),
        ):
            with self.subTest(reason=reason):
                session = MapSession(png, {"Ittigen": boundary_answer("Ittigen")}, zoomed=[answer])
                with self.assertRaises(transformers.ScanFailure) as raised:
                    transformers.run_scan(
                        self.claim.token, session=session, reader=FakeReader(["Ittigen_TRA5"]),
                        sleep=lambda seconds: None, clock=lambda: 0.0,
                    )
                self.assertEqual(str(raised.exception), reason)
                self.assertEqual(
                    [call.get("params", {}).get("WIDTH") for call in session.calls], [None, px, transformers.ZOOM_PX],
                )
                self.assertEqual(
                    self.rows("Ittigen"), [(1001, "Ittigen_TRA12", "exact"), (1002, "Ittigen_TRA12", "exact")],
                )
                jobs.record_failure(running_scan(self.claim.token), raised.exception)
                job = ImportRequest.objects.get(pk=1)
                self.assertEqual((job.last_transformer_state, job.last_transformer_error), ("failed", reason))

    @needs_packages
    def test_a_tile_with_more_dots_than_a_map_can_show_ends_the_scan(self):
        px = transformers.FETCH_PX
        png, _canvas = tile_png(px, dots=((300, 300), (300, 500), (300, 700)))
        buildings = [transformers.Building(1, "Ittigen", 2600000.0, 1200000.0)]
        self.assertEqual(transformers.MAX_DOTS_PER_TILE, 2000)
        with patch.object(transformers, "MAX_DOTS_PER_TILE", 2):
            with self.assertRaises(transformers.ScanFailure) as raised:
                transformers.scan_tiles(
                    buildings, session=FakeSession(png), reader=FakeReader(), sleep=lambda seconds: None, clock=lambda: 0.0,
                )
        self.assertEqual(str(raised.exception), jobs.MAP_ANSWER)

    @needs_packages
    def test_the_time_limit_also_ends_the_scan_while_the_labels_of_a_tile_are_read(self):
        px = transformers.FETCH_PX
        png, _canvas = tile_png(px, dots=((300, 300),), bars=((311, 294, 130, 12),))
        buildings = [transformers.Building(1, "Ittigen", 2600000.0, 1200000.0)]
        now = [0.0]

        class SlowReader:
            def read_lines(self, crops):
                now[0] += transformers.MAX_SCAN_SECONDS + 1  # the reading took longer than the whole run may
                return ["Ittigen_TRA1"] * len(crops)

        with self.assertRaises(transformers.ScanFailure) as raised:
            transformers.scan_tiles(
                buildings, session=FakeSession(png), reader=SlowReader(), sleep=lambda seconds: None, clock=lambda: now[0],
            )
        self.assertEqual(str(raised.exception), jobs.MAP_TOO_LONG)

    @needs_packages
    def test_a_failed_boundary_ends_the_scan_before_the_first_tile_and_keeps_the_rows(self):
        self.store([(1001, "Ittigen", "Ittigen_TRA12", "exact")], ("Ittigen",))
        cases = (
            (FakeResponse(b"{}", content_type="application/json"), jobs.BOUNDARY_ANSWER),
            (FakeResponse(boundary_answer("Bolligen", current=False), content_type="application/json"), jobs.BOUNDARY_MISSING),
            (FakeResponse(b"", status=302, content_type="application/json"), jobs.BOUNDARY_ANSWER),
        )
        for response, reason in cases:
            with self.subTest(reason=reason):
                session = FakeSession(responses=[response])
                self.assertEqual(self.scan_failure(session=session), reason)
                # One request, to the boundary service; "Bolligen" is the first name. No map tile.
                self.assertEqual([call["url"] for call in session.calls], [boundaries.FIND_URL])
                self.assertEqual(session.calls[0]["params"]["searchText"], "Bolligen")
        session = FakeSession(error=requests.ConnectionError("down"))
        self.assertEqual(self.scan_failure(session=session), jobs.BOUNDARY_UNREACHABLE)
        self.assertEqual(self.rows("Ittigen"), [(1001, "Ittigen_TRA12", "exact")])

    @needs_packages
    def test_a_scan_asks_for_the_boundaries_first_then_the_tiles_and_stores_the_names_by_area(self):
        """The whole run with fakes: two municipalities, one tile; the area decides which dot names which building."""
        px = transformers.FETCH_PX
        metres = transformers.TILE_SIZE + 2 * transformers.TILE_OVERLAP
        Address.objects.all().delete()
        Municipality.objects.all().delete()
        publish([
            # Ittigen is west of easting 2600100, Bolligen east of it.
            {"egid": 1, "postal_code": "3063", "municipality": "Ittigen", "easting": 2600050, "northing": 1200050},
            {"egid": 2, "postal_code": "3063", "municipality": "Ittigen", "easting": 2600095, "northing": 1200050},
            {"egid": 3, "postal_code": "3065", "municipality": "Bolligen", "easting": 2600150, "northing": 1200050},
        ], generation=Directory.objects.get(pk=1).generation)
        origin = (2600050 - transformers.CELL_MARGIN, 1200050 - transformers.CELL_MARGIN)

        def pixel(east, north):
            col = (east - (origin[0] - transformers.TILE_OVERLAP)) * px / metres - 0.5
            row = ((origin[1] + transformers.TILE_SIZE + transformers.TILE_OVERLAP) - north) * px / metres - 0.5
            return round(col), round(row)

        # A dot of Ittigen at building 1; a dot of Bolligen 3 m east of the border, 8 m from building 2 of Ittigen.
        dots_at = [pixel(2600051, 1200050), pixel(2600103, 1200050), pixel(2600151, 1200050)]
        bars = [(col + 11, row - 6, 130, 12) for col, row in dots_at]
        png, _canvas = tile_png(px, dots=dots_at, bars=bars)
        session = MapSession(png, {
            "Bolligen": boundary_answer("Bolligen", west=2600100.0, south=1199000.0, size=2000.0),
            "Ittigen": boundary_answer("Ittigen", west=2598100.0, south=1199000.0, size=2000.0),
        })
        reader = FakeReader(["Ittigen_TRA12", "Bolligen_TRA7", "Bolligen_TRA7"])
        pauses = []
        result = transformers.run_scan(
            self.claim.token, session=session, reader=reader, sleep=pauses.append, clock=lambda: 0.0,
        )
        self.assertEqual(
            [call["url"] for call in session.calls], [boundaries.FIND_URL, boundaries.FIND_URL, transformers.WMS_URL],
        )
        for call in session.calls:
            self.assertIs(call["allow_redirects"], False)
            self.assertIs(call["verify"], True)
        self.assertEqual(pauses, [transformers.TILE_PAUSE_SECONDS])  # between the two boundary requests
        self.assertEqual((result.municipalities, result.tiles, result.buildings, result.with_name), (("Bolligen", "Ittigen"), 1, 3, 3))
        self.assertEqual(
            sorted(TransformerStation.objects.values_list("egid", "municipality", "name", "match")),
            # Building 2 takes the dot of Ittigen 44 m away, not the dot of Bolligen 8 m away.
            [(1, "Ittigen", "Ittigen_TRA12", "exact"), (2, "Ittigen", "Ittigen_TRA12", "fallback"),
             (3, "Bolligen", "Bolligen_TRA7", "exact")],
        )


@needs_packages
class ZoomTests(SimpleTestCase):
    """A dot without an accepted label is asked for again in closer and closer pictures of its own (``read_zoomed``)."""

    CENTRE = transformers.ZOOM_PX // 2  # a dot drawn here is found within a pixel of the middle of the picture
    BOXES = (
        "2600090.000,1200090.000,2600110.000,1200110.000", "2600097.500,1200097.500,2600102.500,1200102.500",
        "2600099.375,1200099.375,2600100.625,1200100.625", "2600099.844,1200099.844,2600100.156,1200100.156",
    )

    def picture(self, dots=None, bars=None):
        centre = self.CENTRE
        dots = ((centre, centre),) if dots is None else dots
        bars = ((centre + 11, centre - 6, 130, 12),) if bars is None else bars
        return tile_png(transformers.ZOOM_PX, dots=dots, bars=bars)[0]

    def empty(self):
        return self.picture((), ())

    def crowded(self):
        """Two dots within the tolerance of the centre."""
        return self.picture(((self.CENTRE - 5, self.CENTRE), (self.CENTRE + 6, self.CENTRE)))

    def in_a_row(self, label=True):
        """The dot at the centre (with or without its label) and a neighbour of its row, 4 m away, with a label."""
        centre = self.CENTRE
        bars = [(centre + 216, centre - 6, 130, 12)]
        if label:
            bars.insert(0, (centre + 11, centre - 6, 130, 12))
        return self.picture(((centre, centre), (centre + 205, centre)), bars)

    def dots(self, unnamed=1):
        named = [
            transformers.Dot(2600000.0 + index, 1200000.0, raw_label="Ittigen_TRA1", name="Ittigen_TRA1", municipality="Ittigen")
            for index in range(3)
        ]
        return named + [
            transformers.Dot(2600100.0 + 30 * index, 1200100.0, raw_label="", municipality="Ittigen")
            for index in range(unnamed)
        ]

    def zoom(self, dots, pictures, texts, clock=lambda: 0.0, deadline=1000.0):
        session = MapSession(zoomed=pictures)
        reader = FakeReader(texts)
        pauses = []
        requests_made = transformers.read_zoomed(
            dots, session=session, reader=reader, sleep=pauses.append, clock=clock, deadline=deadline,
        )
        return requests_made, session, pauses, reader

    def test_the_values_are_the_decided_ones(self):
        self.assertEqual((transformers.ZOOM_STEPS, transformers.ZOOM_PX), ((20.0, 5.0, 1.25, 0.3125), 1024))
        self.assertEqual(transformers.ZOOM_PX / transformers.ZOOM_STEPS[0], 5 * 10.24)  # five times the normal scale
        for wide, close in zip(transformers.ZOOM_STEPS, transformers.ZOOM_STEPS[1:]):
            self.assertEqual(wide / close, 4)  # each step four times closer; four steps are the safety stop
        self.assertEqual(transformers.ZOOM_CENTRE_METRES, 0.25)
        self.assertEqual(transformers.MAX_ZOOM_REQUESTS, 60)
        # The whole label of the dot at the centre fits at every step, also to the left of the dot or below it: the
        # longest label that can be stored needs 256 pixels, the widest line the reader takes 400.
        self.assertGreater(transformers.ZOOM_PX / 2, transformers.MAX_LINE_WIDTH + transformers.LABEL_TOUCH)

    def test_the_first_picture_of_a_dot_names_it_with_one_polite_checked_request(self):
        dots = self.dots()
        with self.assertLogs("leg_platform.addresses.transformers", "INFO") as logs:
            requests_made, session, pauses, reader = self.zoom(dots, [self.in_a_row()], ["Ittigen_TRA26175", "Ittigen_TRA8"])
        self.assertEqual(requests_made, 1)
        self.assertEqual((dots[3].name, dots[3].raw_label, dots[3].municipality), ("Ittigen_TRA26175", "Ittigen_TRA26175", "Ittigen"))
        (call,) = session.calls  # the first accepted label ends the ladder
        self.assertEqual(call["url"], transformers.WMS_URL)
        self.assertEqual((call["params"]["WIDTH"], call["params"]["HEIGHT"]), (1024, 1024))
        self.assertEqual(call["params"]["BBOX"], self.BOXES[0])
        self.assertEqual((call["params"]["LAYERS"], call["params"]["CRS"]), (transformers.WMS_LAYER, transformers.CRS))
        self.assertEqual((call["allow_redirects"], call["verify"]), (False, True))
        self.assertEqual(pauses, [transformers.TILE_PAUSE_SECONDS])
        self.assertEqual(len(logs.output), 1)
        self.assertIn(
            "1 dots without a readable label, 1 asked for again at a larger scale with 1 requests, 1 named by it, "
            "0 groups of dots at one place read together, 0 not asked",
            logs.output[0],
        )
        self.assertNotIn("TRA", logs.output[0])

    def test_the_ladder_goes_closer_while_the_dot_is_not_alone_and_ends_at_the_first_accepted_label(self):
        cases = (
            # (pictures, texts the reader returns, requests, name)
            ([self.crowded(), self.picture()], ["Ittigen_TRA7"], 2, "Ittigen_TRA7"),  # two dots at the centre: closer
            ([self.in_a_row(label=False), self.picture()], ["Ittigen_TRA8", "Ittigen_TRA7"], 2, "Ittigen_TRA7"),
            ([self.in_a_row(), self.picture()], ["", "Ittigen_TRA8", "Ittigen_TRA7"], 2, "Ittigen_TRA7"),  # rejected label
            # A whole label with another place name is not accepted; the closer picture is, and nothing is compared.
            ([self.in_a_row(), self.picture()], ["Bolligen_TRA5", "Ittigen_TRA8", "Ittigen_TRA7"], 2, "Ittigen_TRA7"),
            ([self.crowded(), self.crowded(), self.picture()], ["TRA7"], 3, "Ittigen_TRA7"),  # the number alone
            ([self.crowded(), self.in_a_row(label=False), self.crowded(), self.picture()], ["Ittigen_TRA8", "Ittigen_TRA7"], 4, "Ittigen_TRA7"),
        )
        for pictures, texts, expected, name in cases:
            with self.subTest(pictures=len(pictures), texts=texts):
                dots = self.dots()
                requests_made, session, pauses, _reader = self.zoom(dots, pictures, texts)
                self.assertEqual((requests_made, dots[3].name), (expected, name))
                self.assertEqual([call["params"]["BBOX"] for call in session.calls], list(self.BOXES[:expected]))
                self.assertEqual({call["params"]["WIDTH"] for call in session.calls}, {1024})
                self.assertEqual(pauses, [transformers.TILE_PAUSE_SECONDS] * expected)

    def test_the_ladder_ends_without_a_name_when_a_closer_picture_cannot_help(self):
        cases = (
            # The dot is alone in the picture and its label is not accepted: nothing more to see.
            ([self.picture(bars=())], [], 1),  # no label drawn
            ([self.picture()], [""], 1),  # read below the confidence floor
            ([self.picture()], ["Ittigen1_TRA7"], 1),  # not a whole label
            ([self.picture()], ["Bolligen_TRA7"], 1),  # the place name of the neighbour
            ([self.crowded(), self.picture()], ["Bolligen_TRA7"], 2),
            # A valid picture without a dot at its centre: the map does not show the dot there.
            ([self.empty()], [], 1),
            ([self.picture(((self.CENTRE + 300, self.CENTRE),), ())], [], 1),  # only a dot far from the centre
            ([self.crowded(), self.empty()], [], 2),
            # The safety stop: four steps, then no more (the last picture still shows two dots; its one label line is
            # rejected by the reader, so the dots at one place get no name either).
            ([self.crowded()] * 4, [""], 4),
        )
        for pictures, texts, expected in cases:
            with self.subTest(pictures=len(pictures), texts=texts):
                dots = self.dots()
                requests_made, session, _pauses, _reader = self.zoom(dots, pictures, texts)
                self.assertEqual((requests_made, len(session.calls)), (expected, expected))
                self.assertEqual((dots[3].name, dots[3].raw_label, session.zoomed), ("", "", []))

    def together(self, labels=1):
        """The last step (0.3125 m across) still shows two dots, 0.1 m apart: the one asked for at the centre and a
        partner 328 pixels to the right, with one label (of the first) or one label each."""
        centre = self.CENTRE
        bars = [(centre + 11, centre - 6, 130, 12), (centre + 339, centre - 6, 130, 12)][:labels]
        return self.picture(((centre, centre), (centre + 328, centre)), bars)

    def pair(self):
        """Three named dots and two unnamed ones 0.1 m apart (as the tiles would leave them if they were not merged)."""
        dots = self.dots()
        dots.append(transformers.Dot(dots[3].east + 0.1, dots[3].north, raw_label="", municipality="Ittigen"))
        return dots

    def test_dots_still_together_at_the_last_step_take_the_one_label_of_their_place(self):
        """Dots that the closest picture cannot part are connections at one address, in one transformer circuit."""
        self.assertEqual(transformers.ZOOM_STEPS[-1], 0.3125)
        cases = (
            # (labels drawn at the last step, texts the reader returns, names of the two dots)
            (1, ["Ittigen_TRA7"], ["Ittigen_TRA7", "Ittigen_TRA7"]),  # one label for both
            (2, ["Ittigen_TRA7", "Ittigen_TRA7"], ["Ittigen_TRA7", "Ittigen_TRA7"]),  # two labels that agree
            (2, ["Ittigen_TRA7", "TRA7"], ["Ittigen_TRA7", "Ittigen_TRA7"]),
            (2, ["Ittigen_TRA7", ""], ["Ittigen_TRA7", "Ittigen_TRA7"]),  # the second line rejected by the reader
            (2, ["Ittigen_TRA7", "Ittigen_TRA8"], ["", ""]),  # two different labels: nobody knows
            (1, ["Bolligen_TRA7"], ["", ""]),  # the place name of the neighbour
            (2, ["Ittigen_TRA7", "Bolligen_TRA7"], ["", ""]),  # a whole label of another place among them
            (1, [""], ["", ""]),  # nothing accepted
            (1, ["Ittigen1_TRA7"], ["", ""]),
        )
        for labels, texts, names in cases:
            with self.subTest(labels=labels, texts=texts):
                dots = self.pair()
                with self.assertLogs("leg_platform.addresses.transformers", "INFO") as logs:
                    requests_made, session, _pauses, _reader = self.zoom(
                        dots, [self.crowded()] * 3 + [self.together(labels)], texts,
                    )
                # Four requests for the first dot; the partner is in its last picture and is not asked for again.
                self.assertEqual((requests_made, len(session.calls)), (4, 4))
                self.assertEqual([call["params"]["BBOX"] for call in session.calls], list(self.BOXES))
                self.assertEqual([dot.name for dot in dots[3:]], names)
                self.assertIn(
                    f"2 dots without a readable label, 1 asked for again at a larger scale with 4 requests, "
                    f"{sum(1 for name in names if name)} named by it, 1 groups of dots at one place read together, 0 not asked",
                    logs.output[0],
                )
                self.assertNotIn("TRA", logs.output[0])

    def test_only_the_last_step_names_dots_together_and_a_disputed_dot_keeps_its_own_rule(self):
        # At an earlier step two dots at the centre only send the ladder closer: the label of that picture names nobody.
        dots = self.pair()
        requests_made, _session, _pauses, reader = self.zoom(
            dots, [self.crowded(), self.picture(bars=()), self.picture(bars=())], [],
        )
        # Two requests for the first dot (two dots at the centre, then alone without a label), one for the partner.
        self.assertEqual((requests_made, [dot.name for dot in dots[3:]], reader.crops), (3, ["", ""], []))
        # A kept dot of another municipality, or one that is not in the picture, is not named with the group.
        dots = self.pair()
        dots[4].municipality = "Bolligen"
        far = transformers.Dot(dots[3].east + 5.0, dots[3].north, raw_label="", municipality="Ittigen")
        dots.append(far)
        self.zoom(dots, [self.crowded()] * 3 + [self.together(), self.picture(bars=())], ["Ittigen_TRA7"])
        self.assertEqual([dot.name for dot in dots[3:]], ["Ittigen_TRA7", "", ""])
        # Only dots inside the last picture are partners. Kept dots just outside it (0.6 m away: within the same-dot
        # distance of a dot of the picture, but not in the picture), a dot with a whole label of another place name
        # and a dot that already has a name are left exactly as they are.
        dots = self.dots()
        asked = dots[3]
        outside = transformers.Dot(asked.east + 0.6, asked.north, raw_label="", municipality="Ittigen")
        other_place = transformers.Dot(asked.east + 0.05, asked.north + 0.05, raw_label="Bolligen_TRA5", municipality="Ittigen")
        named = transformers.Dot(
            asked.east - 0.05, asked.north, raw_label="Ittigen_TRA3", name="Ittigen_TRA3", municipality="Ittigen",
        )
        dots += [other_place, named, outside]
        with self.assertLogs("leg_platform.addresses.transformers", "INFO") as logs:
            requests_made, _session, _pauses, _reader = self.zoom(
                dots, [self.crowded()] * 3 + [self.together(), self.picture(bars=())], ["Ittigen_TRA7"],
            )
        self.assertEqual(
            [(dot.name, dot.raw_label) for dot in (asked, other_place, named, outside)],
            [("Ittigen_TRA7", "Ittigen_TRA7"), ("", "Bolligen_TRA5"), ("Ittigen_TRA3", "Ittigen_TRA3"), ("", "")],
        )
        # The dot outside the picture was asked for in its own ladder (one more request), not dealt with in the group.
        self.assertEqual(requests_made, 5)
        self.assertIn(
            "2 dots without a readable label, 2 asked for again at a larger scale with 5 requests, 1 named by it, "
            "1 groups of dots at one place read together, 0 not asked",
            logs.output[0],
        )
        # The number of dots not asked for is exact when the request limit ends the ladder of the first dot.
        dots = self.pair() + [transformers.Dot(2600500.0, 1200100.0, raw_label="", municipality="Ittigen")]
        with patch.object(transformers, "MAX_ZOOM_REQUESTS", 4):
            with self.assertLogs("leg_platform.addresses.transformers", "INFO") as logs:
                self.zoom(dots, [self.crowded()] * 3 + [self.together()], ["Ittigen_TRA7"])
        self.assertEqual([dot.name for dot in dots[3:]], ["Ittigen_TRA7", "Ittigen_TRA7", ""])
        self.assertIn("3 dots without a readable label, 1 asked for again", logs.output[0])
        self.assertIn("1 groups of dots at one place read together, 1 not asked", logs.output[0])
        # A dot that two tiles read differently takes the common label only when it is one of its two readings.
        dots = self.pair()
        dots[3].disputed = ("Ittigen_TRA7", "Ittigen_TRA9")
        dots[4].disputed = ("Ittigen_TRA1", "Ittigen_TRA2")
        self.zoom(dots, [self.crowded()] * 3 + [self.together()], ["Ittigen_TRA7"])
        self.assertEqual([dot.name for dot in dots[3:]], ["Ittigen_TRA7", ""])

    def test_a_line_next_to_another_dot_is_not_taken_as_the_label_of_the_dot_at_the_centre(self):
        """The dot at the centre has no label of its own; the label of its neighbour, moved to the left of the
        neighbour, ends 6 pixels right of it. That line must not name the dot with the neighbour's station."""
        centre = self.CENTRE
        self.assertEqual(transformers.ZOOM_LINE_CLEARANCE, 2 * transformers.LABEL_TOUCH)
        # The neighbour 150 pixels to the right; its label lies between the two dots: from 6 pixels right of the
        # centre dot to 11 pixels left of the neighbour.
        moved = self.picture(((centre, centre), (centre + 150, centre)), ((centre + 6, centre - 6, 133, 12),))
        dots = self.dots()
        requests_made, _session, _pauses, reader = self.zoom(dots, [moved, self.picture(bars=())], ["Ittigen_TRA8"])
        # The line was read (it is the nearest line of the centre dot), but it gives no label at that step; the other
        # dot being visible, the next step follows, where the dot is alone and has no label.
        self.assertEqual((requests_made, dots[3].name, dots[3].raw_label, len(reader.crops)), (2, "", "", 1))
        # The same picture without the neighbour: the line is the label of the dot.
        alone = self.picture(((centre, centre),), ((centre + 6, centre - 6, 133, 12),))
        dots = self.dots()
        self.assertEqual(self.zoom(dots, [alone], ["Ittigen_TRA8"])[0], 1)
        self.assertEqual(dots[3].name, "Ittigen_TRA8")
        # A neighbour further from the line than the clearance does not matter.
        clearance = transformers.ZOOM_LINE_CLEARANCE
        far = self.picture(((centre, centre), (centre + 139 + clearance + 6, centre)), ((centre + 6, centre - 6, 133, 12),))
        dots = self.dots()
        self.assertEqual(self.zoom(dots, [far], ["Ittigen_TRA8"])[0], 1)
        self.assertEqual(dots[3].name, "Ittigen_TRA8")

    def test_a_label_cut_at_the_edge_of_the_picture_or_too_many_dots_give_no_name(self):
        centre, px = self.CENTRE, transformers.ZOOM_PX
        # The label of the dot at the centre runs to the right edge of the picture: cut, never read.
        cut = self.picture(((centre, centre), (centre - 300, centre)), ((centre + 11, centre - 6, px - centre - 11, 12),))
        dots = self.dots()
        requests_made, _session, _pauses, reader = self.zoom(dots, [cut, self.picture(bars=())], [])
        self.assertEqual((requests_made, dots[3].name, reader.crops), (2, "", []))
        # More dots than a map can show: the answer is not the expected map, the scan ends.
        dots = self.dots()
        with patch.object(transformers, "MAX_DOTS_PER_TILE", 1):
            with self.assertRaises(transformers.ScanFailure) as raised:
                self.zoom(dots, [self.in_a_row()], [])
        self.assertEqual(str(raised.exception), jobs.MAP_ANSWER)

    def test_the_dot_of_a_picture_is_the_one_dot_within_the_tolerance_of_its_centre(self):
        centre = self.CENTRE
        steps = transformers.ZOOM_STEPS
        self.assertEqual(
            [transformers.ZOOM_CENTRE_METRES * transformers.ZOOM_PX / side for side in steps], [12.8, 51.2, 204.8, 819.2],
        )
        # The nearest dot 20 pixels from the centre, a neighbour further away: outside the tolerance at the first step
        # (no dot at the centre: the ladder ends), inside it at the second step (the same 0.25 m are 51.2 pixels).
        off = self.picture(((centre + 20, centre), (centre + 300, centre)), ((centre + 31, centre - 6, 130, 12),))
        dots = self.dots()
        self.assertEqual(self.zoom(dots, [off], [])[0], 1)
        self.assertEqual(dots[3].name, "")
        dots = self.dots()
        requests_made, _session, _pauses, reader = self.zoom(dots, [self.crowded(), off], ["Ittigen_TRA9"])
        self.assertEqual((requests_made, dots[3].name, len(reader.crops)), (2, "Ittigen_TRA9", 1))

    def test_a_dot_that_two_tiles_read_differently_is_decided_by_its_own_picture(self):
        dot = transformers.Dot(2600100.0, 1200100.0, raw_label="Ittigen_TRA12", municipality="Ittigen")
        dots = self.dots(unnamed=0) + [dot]
        spare = [(2600100.0, 1200100.0, "Ittigen_TRA12"), (2600100.1, 1200100.0, "Ittigen_TRA72")]
        self.assertEqual(transformers._borrow_from_neighbours(dots, spare), 1)
        self.assertEqual((dot.raw_label, dot.disputed), ("", ("Ittigen_TRA12", "Ittigen_TRA72")))
        self.assertEqual([other.disputed for other in dots[:3]], [(), (), ()])
        requests_made, _session, _pauses, _reader = self.zoom(dots, [self.picture()], ["Ittigen_TRA72"])
        self.assertEqual((requests_made, dot.name), (1, "Ittigen_TRA72"))
        # The number alone that is one of the two readings is accepted too.
        dot.raw_label, dot.name = "", ""
        self.zoom(dots, [self.picture()], ["TRA12"])
        self.assertEqual(dot.name, "Ittigen_TRA12")
        # A third number: three views, three readings. The dot stays without a name, and no closer picture is asked
        # for, although the dot is not alone in the picture.
        dot.raw_label, dot.name = "", ""
        requests_made, session, _pauses, _reader = self.zoom(dots, [self.in_a_row()], ["Ittigen_TRA42", "Ittigen_TRA8"])
        self.assertEqual((requests_made, len(session.calls), dot.name, dot.raw_label), (1, 1, "", ""))
        # Without an accepted label in its picture it stays without a name.
        dot.raw_label, dot.name = "", ""
        self.zoom(dots, [self.picture(bars=())], [])
        self.assertEqual(dot.name, "")

    def test_only_dots_without_a_whole_label_of_a_municipality_with_a_form_are_asked_for(self):
        dots = self.dots(unnamed=0) + [
            # A readable label with another place name: read, not unreadable; it stays as it is.
            transformers.Dot(2600200.0, 1200000.0, raw_label="Bolligen_TRA5", municipality="Ittigen"),
            # No label, in a municipality without any named dot: no form to check a reading against.
            transformers.Dot(2600300.0, 1200000.0, raw_label="", municipality="Bolligen"),
        ]
        requests_made, session, pauses, _reader = self.zoom(dots, [], [])
        self.assertEqual((requests_made, session.calls, pauses), (0, [], []))
        self.assertEqual([dot.name for dot in dots[3:]], ["", ""])
        # Without a reader (a scan that reads no labels) nothing is asked for either.
        self.assertEqual(transformers.read_zoomed(
            self.dots(), session=MapSession(), reader=None, sleep=lambda seconds: None, clock=lambda: 0.0, deadline=10.0,
        ), 0)

    def test_every_request_counts_against_the_limit_and_the_other_dots_stay_without_a_name(self):
        dots = self.dots(unnamed=4)
        # The first dot needs two steps, the second is named at the first: three requests, the limit.
        with patch.object(transformers, "MAX_ZOOM_REQUESTS", 3):
            with self.assertLogs("leg_platform.addresses.transformers", "INFO") as logs:
                requests_made, session, pauses, _reader = self.zoom(
                    dots, [self.crowded(), self.picture(), self.picture()], ["Ittigen_TRA7", "Ittigen_TRA8"],
                )
        self.assertEqual((requests_made, len(session.calls), len(pauses)), (3, 3, 3))
        self.assertEqual([dot.name for dot in dots[3:]], ["Ittigen_TRA7", "Ittigen_TRA8", "", ""])
        self.assertIn(
            "4 dots without a readable label, 2 asked for again at a larger scale with 3 requests, 2 named by it, "
            "0 groups of dots at one place read together, 2 not asked",
            logs.output[0],
        )
        # The limit reached between two steps of one dot: its next step is not asked for.
        dots = self.dots(unnamed=2)
        with patch.object(transformers, "MAX_ZOOM_REQUESTS", 1):
            requests_made, session, _pauses, _reader = self.zoom(dots, [self.crowded()], [])
        self.assertEqual((requests_made, len(session.calls), [dot.name for dot in dots[3:]]), (1, 1, ["", ""]))

    def test_the_time_limit_of_the_run_ends_the_scan_before_and_after_a_picture(self):
        dots = self.dots(unnamed=2)
        with self.assertRaises(transformers.ScanFailure) as raised:
            self.zoom(dots, [self.picture()], ["Ittigen_TRA7"], clock=lambda: 50.0, deadline=50.0)
        self.assertEqual(str(raised.exception), jobs.MAP_TOO_LONG)
        now = [0.0]

        class SlowReader(FakeReader):
            def read_lines(self, crops):
                now[0] += 100.0
                return super().read_lines(crops)

        session = MapSession(zoomed=[self.in_a_row(), self.picture()])
        with self.assertRaises(transformers.ScanFailure) as raised:
            transformers.read_zoomed(
                dots, session=session, reader=SlowReader(["", "Ittigen_TRA8", "Ittigen_TRA7"]),
                sleep=lambda seconds: None, clock=lambda: now[0], deadline=50.0,
            )
        self.assertEqual(str(raised.exception), jobs.MAP_TOO_LONG)
        self.assertEqual(len(session.calls), 1)  # no request follows the time limit, also not the next step

    def test_a_failing_request_at_any_step_fails_the_scan_like_a_failing_tile(self):
        cases = (
            (requests.ConnectionError("down"), jobs.MAP_UNREACHABLE),
            (FakeResponse(b"", status=302), jobs.MAP_ANSWER),
            (FakeResponse(b"refused", status=400, content_type="text/xml"), jobs.MAP_ANSWER),  # a scale the server refuses
            (FakeResponse(self.picture(), content_type="text/html"), jobs.MAP_ANSWER),
            (FakeResponse(self.picture(), encoding="gzip"), jobs.MAP_ANSWER),
            (tile_png(64)[0], jobs.MAP_ANSWER),  # a picture of another size
        )
        for answer, reason in cases:
            for step in (0, 1, 3):
                with self.subTest(reason=reason, answer=type(answer).__name__, step=step):
                    dots = self.dots(unnamed=2)
                    session = MapSession(zoomed=[self.crowded()] * step + [answer, self.picture()])
                    with self.assertRaises(transformers.ScanFailure) as raised:
                        transformers.read_zoomed(
                            dots, session=session, reader=FakeReader(["Ittigen_TRA7"]), sleep=lambda seconds: None,
                            clock=lambda: 0.0, deadline=10.0,
                        )
                    self.assertEqual(str(raised.exception), reason)
                    self.assertEqual(len(session.calls), step + 1)
                    self.assertEqual([dot.name for dot in dots[3:]], ["", ""])


@needs_packages
class BoundaryTests(SimpleTestCase):
    """The area of a municipality from the answer of the boundary service (``boundaries``, D-118)."""

    def test_the_current_year_of_the_named_municipality_is_the_area(self):
        area = boundaries.parse(boundary_answer("Ittigen"), "Ittigen", "BE")
        self.assertEqual((area.name, area.canton, len(area.rings), len(area.rings[0])), ("Ittigen", "BE", 1, 5))
        self.assertEqual(
            area.inside([2599001.0, 2598999.0, 2600999.0, 2601001.0], [1199001.0, 1199001.0, 1200999.0, 1200999.0]).tolist(),
            [True, False, True, False],
        )

    def test_an_answer_without_one_current_boundary_of_that_name_and_canton_is_refused(self):
        cases = (
            (boundary_answer("Ittigen", current=False), jobs.BOUNDARY_MISSING),
            (boundary_answer("Ittigen", canton="ZH"), jobs.BOUNDARY_MISSING),
            (boundary_answer("Ittigen bei Bern"), jobs.BOUNDARY_MISSING),
            (json.dumps({"results": []}).encode(), jobs.BOUNDARY_MISSING),
            (boundary_answer("Ittigen", extra=[("Ittigen", "BE")]), jobs.BOUNDARY_ANSWER),
            (b"not json", jobs.BOUNDARY_ANSWER),
            (b"[]", jobs.BOUNDARY_ANSWER),
            (json.dumps({"results": [{"attributes": {}}]}).encode(), jobs.BOUNDARY_ANSWER),
            (b"[" * 100000, jobs.BOUNDARY_ANSWER),
            (boundary_answer("Ittigen").replace(b"2599000.0, 1199000.0", b"NaN, 1199000.0"), jobs.BOUNDARY_ANSWER),
            (boundary_answer("Ittigen").replace(b"2599000.0, 1199000.0", b"Infinity, 1199000.0"), jobs.BOUNDARY_ANSWER),
            (boundary_answer("Ittigen").replace(b"2599000.0, 1199000.0", b"2599000.0, -Infinity"), jobs.BOUNDARY_ANSWER),
        )
        for body, reason in cases:
            with self.subTest(reason=reason, body=body[:30]):
                with self.assertRaises(boundaries.BoundaryFailure) as raised:
                    boundaries.parse(body, "Ittigen", "BE")
                self.assertEqual(str(raised.exception), reason)
                self.assertIn(reason, jobs.TRANSFORMER_FAILURES)

    def test_the_same_name_in_another_canton_is_left_aside(self):
        area = boundaries.parse(boundary_answer("Wald", extra=[("Wald", "ZH")]), "Wald", "BE")
        self.assertEqual(area.canton, "BE")

    def test_a_full_answer_without_the_current_year_says_nothing_about_the_municipality(self):
        feature = json.loads(boundary_answer("Ittigen", current=False))["results"][0]
        body = json.dumps({"results": [feature] * boundaries.MAX_FEATURES}).encode()
        with self.assertRaises(boundaries.BoundaryFailure) as raised:
            boundaries.parse(body, "Ittigen", "BE")
        self.assertEqual(str(raised.exception), jobs.BOUNDARY_ANSWER)
        with self.assertRaises(boundaries.BoundaryFailure):
            boundaries.parse(json.dumps({"results": [feature] * (boundaries.MAX_FEATURES + 1)}).encode(), "Ittigen", "BE")

    def test_a_geometry_that_is_not_lv95_rings_is_refused(self):
        def body(change):
            answer = json.loads(boundary_answer("Ittigen"))
            change(answer["results"][1]["geometry"])
            return json.dumps(answer).encode()

        changes = (
            lambda g: g.update(rings=[]),
            lambda g: g.update(rings="x"),
            lambda g: g.update(rings=[[[2600000, 1200000], [2600001, 1200000], [2600000, 1200001]]]),  # three points
            lambda g: g["rings"][0].__setitem__(0, [7.4, 46.9]),  # degrees, not LV95
            lambda g: g["rings"][0].__setitem__(0, [2600000, 1200000, 5]),
            lambda g: g["rings"][0].__setitem__(0, ["2600000", 1200000]),
            lambda g: g["rings"][0].__setitem__(0, [True, 1200000]),
            lambda g: g.update(spatialReference={"wkid": 21781}),
            lambda g: g.pop("spatialReference"),
            lambda g: g.update(rings=g["rings"] * (boundaries.MAX_RINGS + 1)),
            # One point more than the limit, over two rings.
            lambda g: g.update(rings=[[[2600000, 1200000]] * (boundaries.MAX_POINTS // 2 + 1)] * 2),
        )
        for index, change in enumerate(changes):
            with self.subTest(change=index):
                with self.assertRaises(boundaries.BoundaryFailure) as raised:
                    boundaries.parse(body(change), "Ittigen", "BE")
                self.assertEqual(str(raised.exception), jobs.BOUNDARY_ANSWER)

    def test_an_area_of_two_parts_with_a_hole_holds_the_right_points(self):
        def ring(west, south, size):
            return ((west, south), (west, south + size), (west + size, south + size), (west + size, south), (west, south))

        # A square of 100 m with a hole of 20 m in its middle, and a second part 300 m to the east.
        area = boundaries.Area("Example", "BE", (ring(0.0, 0.0, 100.0), ring(40.0, 40.0, 20.0), ring(300.0, 0.0, 50.0)))
        east = [10.0, 50.0, 41.0, 99.9, 100.1, 150.0, 310.0, 351.0, 50.0, 50.0]
        north = [10.0, 50.0, 59.0, 0.1, 50.0, 50.0, 10.0, 10.0, -0.1, 39.0]
        self.assertEqual(
            area.inside(east, north).tolist(), [True, False, False, True, False, False, True, False, False, True],
        )
        # The direction of a ring does not matter, and many points are answered in steps.
        reverse_area = boundaries.Area("Example", "BE", tuple(tuple(reversed(r)) for r in area.rings))
        self.assertEqual(reverse_area.inside(east, north).tolist(), area.inside(east, north).tolist())
        many = [index % 150 + 0.5 for index in range(boundaries.INSIDE_CHUNK * 2 + 3)]
        self.assertEqual(int(area.inside(many, [10.0] * len(many)).sum()), sum(1 for value in many if value < 100))
        self.assertEqual(area.inside([], []).tolist(), [])

    def test_a_boundary_at_the_point_limit_is_accepted_and_answered_within_the_memory_bound(self):
        import numpy as np

        self.assertEqual((boundaries.MAX_POINTS, boundaries.INSIDE_CELLS), (200_000, 2_000_000))
        # A square of 1 km whose west side is drawn with as many points as the limit allows.
        side = [[2600000.0, 1200000.0 + 1000.0 * index / (boundaries.MAX_POINTS - 4)] for index in range(boundaries.MAX_POINTS - 3)]
        ring = side + [[2601000.0, 1201000.0], [2601000.0, 1200000.0], [2600000.0, 1200000.0]]
        answer = json.loads(boundary_answer("Ittigen"))
        answer["results"][1]["geometry"]["rings"] = [ring]
        area = boundaries.parse(json.dumps(answer).encode(), "Ittigen", "BE")
        self.assertEqual(len(area.rings[0]), boundaries.MAX_POINTS)
        sizes = []
        original = np.roll

        def watching(values, shift):
            sizes.append(values.size)
            return original(values, shift)

        east = [2600500.0, 2599999.0, 2600001.0, 2601001.0] * 5
        north = [1200500.0, 1200500.0, 1200999.0, 1200500.0] * 5
        with patch.object(np, "roll", watching):
            held = area.inside(east, north)
        self.assertEqual(held.tolist(), [True, False, True, False] * 5)
        # One step holds at most INSIDE_CELLS point-edge pairs: 10 points for a ring of 200,000 edges.
        self.assertEqual(boundaries.INSIDE_CELLS // sizes[0], 10)

    def test_one_get_to_the_fixed_address_without_redirects_and_with_limits(self):
        session = FakeSession(responses=[FakeResponse(boundary_answer("Ittigen"), content_type="application/json; charset=utf-8")])
        area = boundaries.fetch(session, "Ittigen", "BE")
        self.assertEqual(area.name, "Ittigen")
        (call,) = session.calls
        self.assertEqual(call["url"], "https://api3.geo.admin.ch/rest/services/api/MapServer/find")
        self.assertEqual(call["params"], {
            "layer": "ch.swisstopo.swissboundaries3d-gemeinde-flaeche.fill", "searchField": "gemname",
            "searchText": "Ittigen", "contains": "false", "returnGeometry": "true", "sr": "2056",
        })
        self.assertEqual(
            (call["allow_redirects"], call["verify"], call["stream"], call["timeout"]), (False, True, True, (10, 30)),
        )
        self.assertEqual(boundaries.MAX_RESPONSE_BYTES, 16 * 1024 * 1024)

    def test_a_redirect_another_type_a_large_or_a_missing_answer_gives_a_fixed_reason(self):
        ok = boundary_answer("Ittigen")
        cases = (
            (FakeSession(responses=[FakeResponse(ok, status=301, content_type="application/json")]), jobs.BOUNDARY_ANSWER),
            (FakeSession(responses=[FakeResponse(ok, status=500, content_type="application/json")]), jobs.BOUNDARY_ANSWER),
            (FakeSession(responses=[FakeResponse(ok, content_type="text/html")]), jobs.BOUNDARY_ANSWER),
            (FakeSession(responses=[FakeResponse(ok, content_type="application/json", encoding="gzip")]), jobs.BOUNDARY_ANSWER),
            (FakeSession(error=requests.Timeout("slow")), jobs.BOUNDARY_UNREACHABLE),
        )
        for session, reason in cases:
            with self.subTest(reason=reason):
                with self.assertRaises(boundaries.BoundaryFailure) as raised:
                    boundaries.fetch(session, "Ittigen", "BE")
                self.assertEqual(str(raised.exception), reason)
        with patch.object(boundaries, "MAX_RESPONSE_BYTES", len(ok) - 1):
            with self.assertRaises(boundaries.BoundaryFailure) as raised:
                boundaries.fetch(FakeSession(responses=[FakeResponse(ok, content_type="application/json")]), "Ittigen", "BE")
        self.assertEqual(str(raised.exception), jobs.BOUNDARY_ANSWER)

    def test_an_answer_that_trickles_is_cut_off_at_the_deadline(self):
        class Hanging:
            def mount(self, prefix, adapter):
                pass

            def get(self, url, **kwargs):
                time.sleep(5)
                raise requests.ConnectionError("closed")

        started = time.monotonic()
        with self.assertRaises(boundaries.BoundaryFailure) as raised:
            boundaries.fetch(Hanging(), "Ittigen", "BE", seconds=0.2)
        self.assertEqual(str(raised.exception), jobs.BOUNDARY_UNREACHABLE)
        self.assertLess(time.monotonic() - started, 3)


class BoundaryDeadlineTests(SimpleTestCase):
    """The hard total deadline of the boundary request, against a real socket that trickles (as ``TileDeadlineTests``)."""

    def test_a_boundary_answer_that_trickles_is_cut_off_at_the_deadline_and_its_socket_is_closed(self):
        server = _TrickleServer(content_type="application/json", drip=b" ")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close()))
        with patch.object(boundaries, "FIND_URL", server.url):
            started = time.monotonic()
            with self.assertRaises(boundaries.BoundaryFailure) as raised:
                boundaries.fetch(transformers.make_session(), "Ittigen", "BE", seconds=1.0)
            elapsed = time.monotonic() - started
        self.assertEqual(str(raised.exception), jobs.BOUNDARY_UNREACHABLE)
        self.assertTrue(server.connected.is_set())
        self.assertGreaterEqual(elapsed, 0.9)
        self.assertLess(elapsed, 4.0, f"the boundary request was held for {elapsed:.1f} s")
        self.assertTrue(server.closed.wait(5), "the connection was not closed")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and any(t.name == "municipality-boundary" for t in threading.enumerate()):
            time.sleep(0.05)
        self.assertFalse(any(t.name == "municipality-boundary" for t in threading.enumerate()))


@needs_packages
class CellTests(SimpleTestCase):
    """Which tiles are requested (D-118): the cells with a building and the cells next to a building at a cell edge."""

    def cells(self, buildings, areas=None):
        return transformers.occupied_cells(buildings, transformers.grid_origin(buildings), areas)

    def test_a_cell_with_a_building_and_a_cell_within_the_margin_of_a_building_are_requested(self):
        margin, size = transformers.CELL_MARGIN, transformers.TILE_SIZE
        self.assertEqual(margin, 25.0)
        first = transformers.Building(1, "Ittigen", 2600000.0, 1200000.0)
        self.assertEqual(transformers.grid_origin([first]), (2600000.0 - margin, 1200000.0 - margin))
        # The outermost building needs no tile for its margin.
        self.assertEqual(self.cells([first]), [(0, 0)])
        # 5 m west of the next cell: that cell is requested too; 5 m more than the margin west of it: not.
        near = transformers.Building(2, "Ittigen", 2600000.0 - margin + size - 5.0, 1200000.0)
        far = transformers.Building(3, "Ittigen", 2600000.0 - margin + size - (margin + 5.0), 1200000.0)
        self.assertEqual(self.cells([first, far]), [(0, 0)])
        self.assertEqual(self.cells([first, near]), [(0, 0), (1, 0)])

    def test_a_cell_without_a_building_is_requested_only_when_it_shows_a_chosen_municipality(self):
        margin, size = transformers.CELL_MARGIN, transformers.TILE_SIZE
        first = transformers.Building(1, "Ittigen", 2600000.0, 1200000.0)
        near = transformers.Building(2, "Ittigen", 2600000.0 - margin + size - 5.0, 1200000.0)
        border = 2600000.0 - margin + size
        inside_only = square("Ittigen", border - 1001.0, 1199000.0, 1000.0)  # ends 1 m before the cell edge
        beyond = square("Ittigen", border - 1000.0, 1199000.0, 1030.0)  # reaches 30 m into the next cell
        sliver = square("Ittigen", border + 3.0, 1200001.0, 4.0)  # a small part between the sample points
        self.assertEqual(self.cells([first, near], [inside_only]), [(0, 0)])
        self.assertEqual(self.cells([first, near], [beyond]), [(0, 0), (1, 0)])
        self.assertEqual(self.cells([first, near], [inside_only, sliver]), [(0, 0), (1, 0)])
        # A cell with a building is requested whatever the area says.
        other = transformers.Building(3, "Ittigen", border + 50.0, 1200000.0)
        self.assertEqual(self.cells([first, other], [inside_only]), [(0, 0), (1, 0)])


class ServiceAreaPermissionTests(TestCase):
    def setUp(self):
        self.admin = ServiceMunicipalityAdmin(ServiceMunicipality, admin.site)

    def request_for(self, *, allowed):
        user = create_active_user(email=f"service-{uuid.uuid4().hex[:8]}@example.org")
        if allowed:
            user.user_permissions.add(Permission.objects.get(codename="manage_service_areas"))
        request = RequestFactory().get("/")
        request.user = type(user).objects.get(pk=user.pk)
        return request

    def test_only_the_service_area_right_gives_access_to_the_municipalities(self):
        self.assertEqual(SERVICE_AREA_PERMISSION, "addresses.manage_service_areas")
        denied = self.request_for(allowed=False)
        self.assertFalse(self.admin.has_module_permission(denied))
        self.assertFalse(self.admin.has_view_permission(denied))
        self.assertFalse(self.admin.has_add_permission(denied))
        self.assertFalse(self.admin.has_change_permission(denied))
        self.assertFalse(self.admin.has_delete_permission(denied))
        allowed = self.request_for(allowed=True)
        self.assertTrue(self.admin.has_module_permission(allowed))
        self.assertTrue(self.admin.has_view_permission(allowed))
        self.assertTrue(self.admin.has_add_permission(allowed))
        self.assertTrue(self.admin.has_change_permission(allowed))
        self.assertTrue(self.admin.has_delete_permission(allowed))

    def test_the_right_is_declared_once_on_the_model_of_the_municipalities(self):
        permission = Permission.objects.get(codename="manage_service_areas", content_type__app_label="addresses")
        self.assertEqual(permission.content_type.model, "servicemunicipality")


class WeeklyStepTests(TestCase):
    databases = {"default", "addresses"}

    def setUp(self):
        ImportRequest.objects.create(pk=1, last_automatic_attempt_at=timezone.now() - timedelta(days=1))
        publish([])

    def run_weekly(self, moment):
        claim = jobs.Claim(uuid.uuid4(), False, False, ImportRequest.Source.TRANSFORMER)
        with override_settings(ADDRESS_IMPORT_AUTOMATIC=True), \
                patch.object(schedule.jobs, "claim", return_value=claim) as claimed, \
                patch.object(schedule, "_execute_with_heartbeat") as executed:
            outcome = schedule.run_transformer_weekly(moment)
        return outcome, claimed.call_count, executed.call_count

    def test_the_scan_runs_only_on_saturday(self):
        friday = datetime(2026, 10, 23, 12, 0, tzinfo=ZURICH)
        saturday = datetime(2026, 10, 24, 12, 0, tzinfo=ZURICH)
        self.assertEqual(self.run_weekly(friday), (schedule.NOT_SATURDAY, 0, 0))
        self.assertEqual(self.run_weekly(saturday), (schedule.IMPORTED, 1, 1))

    def test_once_per_saturday_and_not_before_the_daily_time(self):
        early = datetime(2026, 10, 24, 2, 0, tzinfo=ZURICH)
        self.assertEqual(self.run_weekly(early)[0], schedule.BEFORE_TIME)
        noon = datetime(2026, 10, 24, 12, 0, tzinfo=ZURICH)
        self.assertEqual(self.run_weekly(noon)[0], schedule.IMPORTED)
        self.assertEqual(self.run_weekly(noon)[0], schedule.ALREADY_RAN)

    def test_a_queued_address_request_holds_the_scan_back(self):
        ImportRequest.objects.filter(pk=1).update(state=ImportRequest.State.QUEUED)
        with override_settings(ADDRESS_IMPORT_AUTOMATIC=True):
            outcome = schedule.run_transformer_weekly(datetime(2026, 10, 24, 12, 0, tzinfo=ZURICH))
        self.assertEqual(outcome, schedule.BUSY)
        self.assertIsNone(ImportRequest.objects.get(pk=1).last_transformer_scheduled_run_on)


class DailyOrderTests(TestCase):
    databases = {"default", "addresses"}

    def run_saturday(self, plant_fails=False):
        started = []

        def execute(claimed, progress=None):
            started.append(claimed.source)
            if plant_fails and claimed.source == ImportRequest.Source.PLANT:
                raise importer.ImportFailure("Official download failed.")

        def claim(**kwargs):
            return jobs.Claim(uuid.uuid4(), False, False, kwargs.get("source", ImportRequest.Source.ADDRESS))

        with override_settings(ADDRESS_IMPORT_AUTOMATIC=True), \
                patch.object(schedule, "_run_address", return_value=schedule.NOT_DUE), \
                patch.object(schedule.jobs, "claim", side_effect=claim), \
                patch.object(schedule, "_execute_with_heartbeat", side_effect=execute):
            try:
                schedule.run_daily(datetime(2026, 10, 24, 12, 0, tzinfo=ZURICH))
                failed = False
            except importer.ImportFailure:
                failed = True
        return started, failed

    def test_on_saturday_the_scan_runs_after_the_plant_register(self):
        started, failed = self.run_saturday()
        self.assertEqual(started, [ImportRequest.Source.PLANT, ImportRequest.Source.TRANSFORMER])
        self.assertFalse(failed)

    def test_a_failed_plant_register_stops_nothing_and_the_failure_is_raised_afterwards(self):
        started, failed = self.run_saturday(plant_fails=True)
        self.assertEqual(started, [ImportRequest.Source.PLANT, ImportRequest.Source.TRANSFORMER])
        self.assertTrue(failed)


class StatusPageTests(TestCase):
    databases = {"default", "addresses"}

    def test_the_block_shows_no_map_address_and_no_map_text(self):
        publish([])
        ServiceMunicipality.objects.create(name="Ittigen", canton="BE")
        claimed = running_scan()
        result = transformers.Result(
            municipalities=("Ittigen",), buildings=2, with_name=1, tiles=1,
            stations=(transformers.Station(1001, "Ittigen", "Ittigen_TRA12", "exact"),
                      transformers.Station(1002, "Ittigen", "", "none")),
        )
        jobs.record_success(claimed, 2, transformer=result)
        row = status.build()["sources"][2]
        text = " ".join(str(value) for value in row.values())
        for forbidden in ("http", "qgisserver", "bkw.ch", "TRA12", "/ogc/"):
            self.assertNotIn(forbidden, text)
        figures = {figure["key"]: figure["published"] for figure in row["figures"]}
        self.assertEqual((figures["rows"], figures["with_name"], figures["municipalities"]), ("2", "1", "Ittigen"))


class MigrationAndRoutingTests(SimpleTestCase):
    def test_the_scan_migration_makes_the_setup_rebuild_the_directory_file(self):
        migration = MigrationLoader(None, ignore_no_migrations=True).get_migration("addresses", "0011_transformer_scan")
        self.assertTrue(setup._changes_directory(migration))

    def test_the_station_table_lives_in_the_directory_file_and_the_right_list_in_the_application_database(self):
        self.assertEqual(AddressRouter().db_for_write(TransformerStation), "addresses")
        self.assertIsNone(AddressRouter().db_for_write(ServiceMunicipality))
        self.assertEqual(AddressRouter().db_for_write(Municipality), "addresses")

    def test_the_municipality_migration_keeps_the_addresses_and_the_setting_migration_leaves_the_file_alone(self):
        loader = MigrationLoader(None, ignore_no_migrations=True)
        directory = loader.get_migration("addresses", "0025_municipalities")
        self.assertTrue(setup._changes_directory(directory))
        self.assertIs(directory.in_place, True)  # applied to the existing file: no rebuild, no lost stations
        for name in ("0026_clear_service_postal_codes", "0027_service_municipalities"):
            self.assertFalse(setup._changes_directory(loader.get_migration("addresses", name)))
        self.assertIn(Municipality, setup.DIRECTORY_MODEL_CLASSES)


class NoWebStartTests(TestCase):
    """No web view and no administration action starts a scan (D-118): only the weekly run and the command do."""

    databases = {"default", "addresses"}

    def setUp(self):
        person = create_active_user(f"scan-{uuid.uuid4().hex[:8]}@example.org")
        person.set_privileges(is_staff=True, is_superuser=False)
        for codename in ("request_directory_import", "manage_service_areas"):
            person.user_permissions.add(Permission.objects.get(codename=codename))
        self.client = VerifiedClient()
        self.client.force_login(person)
        publish([
            {"egid": 1, "postal_code": "3063", "municipality": name, "easting": 2600001, "northing": 1200001}
            for name in ("Ittigen", "Bolligen", "Zollikofen")
        ])
        ServiceMunicipality.objects.create(name="Ittigen", canton="BE")

    def test_the_pages_and_actions_of_the_administration_never_start_a_scan(self):
        directory = reverse("admin:addresses_importrequest_changelist")
        postal = reverse("admin:addresses_servicemunicipality_changelist")
        code = ServiceMunicipality.objects.get(name="Ittigen")
        with patch.object(transformers, "run_scan") as scan, \
                patch.object(schedule, "run_transformer_weekly") as weekly, \
                patch.object(schedule, "run_transformer_now") as now, \
                patch.object(jobs, "claim", wraps=jobs.claim) as claim, \
                patch.object(jobs, "execute") as execute, \
                patch("leg_platform.addresses.admin.allow_request", return_value=True):
            self.assertEqual(self.client.get(directory).status_code, 200)
            self.assertEqual(self.client.get(reverse("admin:addresses_importrequest_status")).status_code, 200)
            self.assertEqual(self.client.post(directory).status_code, 405)  # the page itself starts nothing
            start_address = reverse("admin:addresses_importrequest_start", kwargs={"source": "address"})
            self.assertEqual(self.client.get(start_address).status_code, 405)
            self.assertEqual(self.client.post(start_address).status_code, 302)
            self.assertEqual(self.client.get(postal).status_code, 200)
            self.client.post(reverse("admin:addresses_servicemunicipality_add"), {"canton": "BE", "name": "Bolligen"})
            self.client.post(
                reverse("admin:addresses_servicemunicipality_change", args=[code.pk]),
                {"canton": "BE", "name": "Zollikofen"},
            )
            self.assertEqual(
                sorted(ServiceMunicipality.objects.values_list("name", flat=True)), ["Bolligen", "Zollikofen"],
            )
            self.client.post(postal, {"action": "delete_selected", "_selected_action": [code.pk], "post": "yes"})
        # Since D-132 the transformer row has its own start button; only that explicit POST queues a scan, and it runs
        # through the queue (jobs.claim), never directly through these calls.
        scan.assert_not_called()
        weekly.assert_not_called()
        now.assert_not_called()
        execute.assert_not_called()  # the address start button only queues its job; the import worker runs it
        for call in claim.call_args_list:
            self.assertNotEqual(call.kwargs.get("source"), ImportRequest.Source.TRANSFORMER)

    def test_only_the_weekly_run_the_command_and_their_job_code_name_the_scan(self):
        # Every module of the project (tests and migrations aside) that names the scan or its module. A web view, a form
        # or an administration class is not on this list; a new one must be added here on purpose (D-118).
        project = Path(transformers.__file__).resolve().parents[1]  # the package leg_platform
        pattern = re.compile(
            r"\b(run_transformer_weekly|run_transformer_now|run_scan|scan_tiles|fetch_tile)\b"
            r"|\bSource\.TRANSFORMER\b|\bimport transformers\b|\bfrom \.transformers\b"
        )
        named = set()
        for path in project.rglob("*.py"):
            relative = path.relative_to(project).as_posix()
            if "tests" in path.parts or "migrations" in path.parts:
                continue
            if pattern.search(path.read_text(encoding="utf-8")):
                named.add(relative)
        self.assertEqual(sorted(named), [
            "addresses/install.py",
            "addresses/jobs.py",
            "addresses/management/commands/scan_transformer_stations.py",
            "addresses/models.py",
            "addresses/schedule.py",
            "addresses/status.py",
            "addresses/transformers.py",
        ])




class ServiceAreaEventTests(TestCase):
    """The municipalities of the service area are chosen from the address directory, never typed; every change is a
    security event whose log line names the municipalities only."""

    databases = {"default", "addresses"}

    def setUp(self):
        person = create_active_user(f"area-{uuid.uuid4().hex[:8]}@example.org")
        person.set_privileges(is_staff=True, is_superuser=False)
        person.user_permissions.add(Permission.objects.get(codename="manage_service_areas"))
        self.person = person
        self.client = VerifiedClient()
        self.client.force_login(person)
        generation = publish([
            {"egid": 1, "postal_code": "3063", "municipality": name, "easting": 2600001, "northing": 1200001}
            for name in ("Ittigen", "Bolligen", "Oberhofen am Thunersee")
        ])
        Municipality.objects.create(generation=generation, name="Wald (ZH)", canton="ZH")
        # A municipality of an older generation is not offered.
        Municipality.objects.create(generation=uuid.uuid4(), name="Gone", canton="BE")
        self.add = reverse("admin:addresses_servicemunicipality_add")

    def events(self):
        return SecurityEvent.objects.filter(event=SecurityEvent.Event.SERVICE_AREA_CHANGED).count()

    def logged(self, action):
        with self.assertLogs("leg_platform.security", "WARNING") as logs:
            with self.captureOnCommitCallbacks(execute=True):
                action()
        return logs.output

    def test_the_form_offers_the_cantons_and_the_municipalities_of_the_published_directory(self):
        html = self.client.get(self.add).content.decode()
        self.assertIn('<select name="canton"', html)
        self.assertIn('<select name="name"', html)
        self.assertNotIn('<input type="text" name="name"', html)
        for expected in (
            '<option value="BE">BE</option>', '<option value="ZH">ZH</option>', '<optgroup label="BE">',
            '<option value="Oberhofen am Thunersee">Oberhofen am Thunersee</option>',
            '<option value="Wald (ZH)">Wald (ZH)</option>',
        ):
            self.assertIn(expected, html)
        self.assertNotIn("Gone", html)
        self.assertIn("js/service-municipality.js", html)

    def test_add_change_and_delete_are_each_one_event_and_the_log_names_the_municipalities_only(self):
        output = self.logged(lambda: self.client.post(self.add, {"canton": "BE", "name": "Ittigen"}))
        self.assertEqual(self.events(), 1)
        self.assertEqual(output, [
            "WARNING:leg_platform.security:The municipalities of the service area were changed "
            f"(actor {self.person.pk}, municipalities: Ittigen)."
        ])
        chosen = ServiceMunicipality.objects.get(name="Ittigen")
        self.assertEqual((chosen.canton, str(chosen)), ("BE", "Ittigen (BE)"))
        change = reverse("admin:addresses_servicemunicipality_change", args=[chosen.pk])
        output = self.logged(lambda: self.client.post(change, {"canton": "BE", "name": "Oberhofen am Thunersee"}))
        self.assertEqual(self.events(), 2)
        self.assertIn("municipalities: Oberhofen am Thunersee)", output[0])
        output = self.logged(lambda: self.client.post(self.add, {"canton": "BE", "name": "Bolligen"}))
        self.assertIn("municipalities: Bolligen, Oberhofen am Thunersee)", output[0])
        output = self.logged(
            lambda: self.client.post(
                reverse("admin:addresses_servicemunicipality_changelist"),
                {"action": "delete_selected", "post": "yes",
                 "_selected_action": list(ServiceMunicipality.objects.values_list("pk", flat=True))},
            )
        )
        self.assertEqual(self.events(), 4)
        self.assertIn("municipalities: none)", output[0])

    def test_a_typed_name_a_wrong_canton_or_a_double_entry_changes_nothing_and_records_nothing(self):
        for data in (
            {"canton": "BE", "name": "Anywhere"},  # not in the directory
            {"canton": "BE", "name": "Gone"},  # of an older generation
            {"canton": "ZH", "name": "Ittigen"},  # not of that canton
            {"canton": "BE", "name": "Wald (ZH)"},
            {"canton": "XX", "name": "Ittigen"},
            {"canton": "", "name": "Ittigen"},
            {"canton": "BE", "name": ""},
        ):
            with self.subTest(data=data):
                self.assertEqual(self.client.post(self.add, data).status_code, 200)
                self.assertFalse(ServiceMunicipality.objects.exists())
        self.assertEqual(self.events(), 0)
        self.client.post(self.add, {"canton": "BE", "name": "Ittigen"})
        self.assertEqual(self.client.post(self.add, {"canton": "BE", "name": "Ittigen"}).status_code, 200)
        self.assertEqual(ServiceMunicipality.objects.count(), 1)
        self.assertEqual(self.events(), 1)

    def test_staff_without_the_right_get_403_on_every_address_of_the_list(self):
        chosen = ServiceMunicipality.objects.create(name="Ittigen", canton="BE")
        other = create_active_user(f"plain-{uuid.uuid4().hex[:8]}@example.org")
        other.set_privileges(is_staff=True, is_superuser=False)
        other.user_permissions.add(Permission.objects.get(codename="request_directory_import"))
        client = VerifiedClient()
        client.force_login(other)
        change = reverse("admin:addresses_servicemunicipality_change", args=[chosen.pk])
        delete = reverse("admin:addresses_servicemunicipality_delete", args=[chosen.pk])
        listing = reverse("admin:addresses_servicemunicipality_changelist")
        for method, url, data in (
            ("get", listing, None), ("get", self.add, None), ("get", change, None), ("get", delete, None),
            ("post", self.add, {"canton": "BE", "name": "Bolligen"}),
            ("post", change, {"canton": "BE", "name": "Bolligen"}),
            ("post", delete, {"post": "yes"}),
            ("post", listing, {"action": "delete_selected", "_selected_action": [chosen.pk], "post": "yes"}),
        ):
            with self.subTest(method=method, url=url):
                self.assertEqual(getattr(client, method)(url, data).status_code, 403)
        self.assertEqual(list(ServiceMunicipality.objects.values_list("name", flat=True)), ["Ittigen"])
        self.assertEqual(self.events(), 0)

    def test_without_municipalities_in_the_directory_the_form_says_so_and_nothing_can_be_chosen(self):
        Municipality.objects.all().delete()
        response = self.client.get(self.add)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("<optgroup", response.content.decode())
        self.assertTrue(str(response.context["adminform"].form.fields["name"].help_text))
        self.client.post(self.add, {"canton": "BE", "name": "Ittigen"})
        self.assertFalse(ServiceMunicipality.objects.exists())


class ServiceAreaMigrationTests(TransactionTestCase):
    """Migrations 0026 (data) and 0027 (schema) on the application database, from the state of 0025 with postal codes
    and holders of the right (D-118): the postal codes go, the holders keep the right, nobody gains one."""

    databases = {"default", "addresses"}

    def migrate(self, target=None):
        arguments = ["addresses"] if target is None else ["addresses", target]
        call_command("migrate", *arguments, database="default", interactive=False, verbosity=0)

    def setUp(self):
        self.addCleanup(self.migrate)  # whatever happens, the schema is the current one again
        self.addCleanup(ContentType.objects.clear_cache)

    def test_the_postal_codes_go_and_the_holders_of_the_right_keep_it(self):
        # Written with the current schema; the way back to 0025 renames the column and keeps the value.
        ImportRequest.objects.update_or_create(pk=1, defaults={"last_transformer_municipalities": "3063, 3065"})
        self.migrate("0025_municipalities")
        ContentType.objects.clear_cache()
        with connection.cursor() as cursor:
            tables = connection.introspection.table_names(cursor)
            self.assertIn("addresses_servicepostalcode", tables)
            self.assertNotIn("addresses_servicemunicipality", tables)
            cursor.executemany("INSERT INTO addresses_servicepostalcode (postal_code) VALUES (%s)", [["3063"], ["3065"]])
        permission = Permission.objects.get(codename="manage_service_areas", content_type__app_label="addresses")
        self.assertEqual(permission.content_type.model, "servicepostalcode")
        Permission.objects.filter(pk=permission.pk).update(name="Can manage the postal codes of the service area")
        group = Group.objects.create(name=f"area-{uuid.uuid4().hex[:8]}")
        group.permissions.add(permission)
        holder = create_active_user(f"holder-{uuid.uuid4().hex[:8]}@example.org")
        holder.set_privileges(is_staff=True, is_superuser=False)
        holder.user_permissions.add(permission)
        member = create_active_user(f"member-{uuid.uuid4().hex[:8]}@example.org")
        member.set_privileges(is_staff=True, is_superuser=False)
        member.groups.add(group)
        plain = create_active_user(f"plain-{uuid.uuid4().hex[:8]}@example.org")
        plain.set_privileges(is_staff=True, is_superuser=False)
        with connection.cursor() as cursor:
            cursor.execute("SELECT last_transformer_postal_codes FROM addresses_importrequest WHERE id = 1")
            self.assertEqual(cursor.fetchall(), (("3063, 3065",),))
        user_rights = sorted(type(holder).user_permissions.through.objects.values_list("user_id", "permission_id"))
        group_rights = sorted(Group.permissions.through.objects.values_list("group_id", "permission_id"))
        permissions = Permission.objects.count()

        self.migrate()
        ContentType.objects.clear_cache()

        self.assertEqual(ServiceMunicipality.objects.count(), 0)
        with connection.cursor() as cursor:
            self.assertNotIn("addresses_servicepostalcode", connection.introspection.table_names(cursor))
        self.assertEqual(ImportRequest.objects.get(pk=1).last_transformer_municipalities, "")
        # One right, the same row, on the renamed model, with the new text.
        after = Permission.objects.get(codename="manage_service_areas", content_type__app_label="addresses")
        self.assertEqual((after.pk, after.content_type.model), (permission.pk, "servicemunicipality"))
        self.assertEqual(after.name, "Can manage the municipalities of the service area")
        self.assertFalse(ContentType.objects.filter(app_label="addresses", model="servicepostalcode").exists())
        self.assertEqual(Permission.objects.count(), permissions)
        # The same holders as before, no more and no fewer.
        self.assertEqual(
            sorted(type(holder).user_permissions.through.objects.values_list("user_id", "permission_id")), user_rights,
        )
        self.assertEqual(sorted(Group.permissions.through.objects.values_list("group_id", "permission_id")), group_rights)
        fresh = type(holder).objects
        self.assertTrue(fresh.get(pk=holder.pk).has_perm(SERVICE_AREA_PERMISSION))
        self.assertTrue(fresh.get(pk=member.pk).has_perm(SERVICE_AREA_PERMISSION))
        self.assertFalse(fresh.get(pk=plain.pk).has_perm(SERVICE_AREA_PERMISSION))


class RemoveStationsCommandTests(TestCase):
    """``remove_transformer_stations`` (D-118): the stored rows of one municipality, under the lock of the claim."""

    databases = {"default", "addresses"}

    def setUp(self):
        now = timezone.now()
        # Buildings 1, 2 and 5 are in Ittigen, 3 and 6 in Bolligen; 7 is in no municipality of the directory.
        publish([
            {"egid": egid, "postal_code": "3063", "municipality": name, "easting": 2600001, "northing": 1200001}
            for egid, name in ((1, "Ittigen"), (2, "Ittigen"), (5, "Ittigen"), (3, "Bolligen"), (6, "Bolligen"))
        ])
        # Rows of scans by postal code (no municipality): 5 in Ittigen, 6 in Bolligen, 7 elsewhere, 4 unknown.
        for egid, municipality in ((1, "Ittigen"), (2, "Ittigen"), (3, "Bolligen"), (4, ""), (5, ""), (6, ""), (7, "")):
            TransformerStation.objects.create(
                egid=egid, municipality=municipality, name="Ittigen_TRA1", match="exact", scanned_at=now,
            )

    def run_command(self, name):
        out = io.StringIO()
        with self.assertLogs("leg_platform.security", "WARNING") as logs:
            with self.captureOnCommitCallbacks(execute=True):
                call_command("remove_transformer_stations", name, stdout=out)
        return out.getvalue(), logs.output

    def test_the_rows_of_the_named_municipality_go_and_one_event_is_recorded(self):
        output, logged = self.run_command(" Ittigen ")
        self.assertEqual(
            output,
            "Removed the stored transformer stations of the municipality: 2 rows, and 1 rows of earlier scans of its "
            "buildings.\n",
        )
        # The rows of Ittigen and the row of an earlier scan of its building 5; nothing of Bolligen or of others.
        self.assertEqual(sorted(TransformerStation.objects.values_list("egid", flat=True)), [3, 4, 6, 7])
        self.assertEqual(
            SecurityEvent.objects.filter(event=SecurityEvent.Event.TRANSFORMER_STATIONS_REMOVED).count(), 1,
        )
        self.assertEqual(logged, [
            "WARNING:leg_platform.security:The stored transformer stations of a municipality were removed "
            "(municipality: Ittigen, rows: 2, rows of earlier scans: 1)."
        ])

    def test_a_municipality_with_rows_of_earlier_scans_only_can_be_cleared(self):
        """The way out for the first scan after the update: the rows that hold it back have no municipality."""
        TransformerStation.objects.exclude(municipality="").delete()
        self.assertEqual(transformers.named_before("Bolligen", [3, 6]), 1)
        output, logged = self.run_command("Bolligen")
        self.assertIn("0 rows, and 1 rows of earlier scans", output)
        self.assertIn("(municipality: Bolligen, rows: 0, rows of earlier scans: 1).", logged[0])
        self.assertEqual(sorted(TransformerStation.objects.values_list("egid", flat=True)), [4, 5, 7])
        self.assertEqual(transformers.named_before("Bolligen", [3, 6]), 0)

    def test_the_rows_stay_when_the_event_cannot_be_recorded(self):
        with patch.object(security_log, "record", side_effect=DatabaseError("no event")):
            with self.assertRaises(DatabaseError):
                call_command("remove_transformer_stations", "Ittigen", stdout=io.StringIO())
        self.assertEqual(TransformerStation.objects.count(), 7)
        self.assertFalse(SecurityEvent.objects.filter(event=SecurityEvent.Event.TRANSFORMER_STATIONS_REMOVED).exists())

    def test_the_event_is_committed_first_and_stays_when_the_removal_fails(self):
        """Two databases cannot commit together: the gap is a recorded removal that did not happen, never the
        reverse."""
        with patch.object(transformers, "remove_stations", side_effect=DatabaseError("no removal")):
            with self.assertRaises(DatabaseError):
                call_command("remove_transformer_stations", "Ittigen", stdout=io.StringIO())
        self.assertEqual(TransformerStation.objects.count(), 7)
        self.assertEqual(
            SecurityEvent.objects.filter(event=SecurityEvent.Event.TRANSFORMER_STATIONS_REMOVED).count(), 1,
        )

    def test_a_scan_that_started_after_the_event_stops_the_removal(self):
        counted = transformers.count_stations

        def count_then_start_a_scan(municipality):
            numbers = counted(municipality)
            running_scan()
            return numbers

        with patch.object(transformers, "count_stations", side_effect=count_then_start_a_scan):
            with self.assertRaises(CommandError) as raised:
                call_command("remove_transformer_stations", "Ittigen", stdout=io.StringIO())
        self.assertIn("The removal was recorded, but nothing was removed.", str(raised.exception))
        self.assertEqual(TransformerStation.objects.count(), 7)

    def test_an_unknown_or_empty_name_removes_nothing(self):
        for name in ("Nowhere", "  ", "ittigen"):
            with self.subTest(name=name), self.assertRaises(CommandError):
                call_command("remove_transformer_stations", name, stdout=io.StringIO())
        self.assertEqual(TransformerStation.objects.count(), 7)
        self.assertFalse(SecurityEvent.objects.filter(event=SecurityEvent.Event.TRANSFORMER_STATIONS_REMOVED).exists())

    def test_nothing_is_removed_while_a_scan_or_an_import_runs(self):
        running_scan()
        with self.assertRaises(CommandError) as raised:
            call_command("remove_transformer_stations", "Ittigen", stdout=io.StringIO())
        self.assertIn("Nothing was removed", str(raised.exception))
        self.assertEqual(TransformerStation.objects.count(), 7)

    def test_after_the_removal_a_scan_of_the_municipality_is_stored_again(self):
        """The way out of a lasting "dropped too much": without the stored rows nothing holds the scan back."""
        TransformerStation.objects.all().delete()
        now = timezone.now()
        for egid in range(1, 11):
            TransformerStation.objects.create(egid=egid, municipality="Ittigen", name="Ittigen_TRA1", match="exact", scanned_at=now)
        claim = running_scan()
        result = transformers.Result(
            municipalities=("Ittigen",), buildings=10, with_name=1, tiles=1,
            stations=tuple(transformers.Station(egid, "Ittigen", "Ittigen_TRA1" if egid == 1 else "", "exact") for egid in range(1, 11)),
        )
        with self.assertRaises(transformers.ScanFailure):
            transformers.store(result, claim.token, now)
        ImportRequest.objects.filter(pk=1).update(state=ImportRequest.State.FAILED, heartbeat_at=None)
        call_command("remove_transformer_stations", "Ittigen", stdout=io.StringIO())
        transformers.store(result, running_scan().token, now)
        self.assertEqual(TransformerStation.objects.exclude(name="").count(), 1)
