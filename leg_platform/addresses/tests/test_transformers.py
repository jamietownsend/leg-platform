"""Transformer station scan (D-118): the map reading, the limits and politeness, the weekly step, the stored result.

No test reaches the network or loads an OCR model: the session, the map tiles and the label reader are fakes. The tests
that read pixels need numpy, scipy and Pillow (``requirements/transformers.txt``) and are skipped without them; the test
of the reader's own arithmetic also needs OpenCV.
"""

import importlib.util
import io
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
from django.db.migrations.loader import MigrationLoader
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from leg_platform.accounts.models import SecurityEvent
from leg_platform.accounts.tests.helpers import VerifiedClient, create_active_user
from leg_platform.addresses import importer, jobs, schedule, setup, status, transformers
from leg_platform.addresses.admin import SERVICE_AREA_PERMISSION, ServicePostalCodeAdmin
from leg_platform.addresses.models import Address, Directory, ImportRequest, ServicePostalCode, TransformerStation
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
    for row in rows:
        Address.objects.create(generation=generation, street="Example Street", house_number="1", locality="Town", **row)
    return generation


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
    def __init__(self, body=b"", status=200, content_type="image/png"):
        self.body = body
        self.status_code = status
        self.headers = {"Content-Type": content_type}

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

    def test_the_raw_label_is_split_into_place_and_number(self):
        self.assertEqual(transformers.normalise_trafo("Ittigen TRA12"), ("Ittigen", "12"))
        self.assertEqual(transformers.normalise_trafo("Ittigen_TRA12"), ("Ittigen", "12"))
        self.assertIsNone(transformers.normalise_trafo("Strasse 5"))

    def test_only_the_clean_form_can_be_stored(self):
        self.assertTrue(transformers.CLEAN_NAME.fullmatch("Ittigen_TRA12"))
        self.assertTrue(transformers.CLEAN_NAME.fullmatch("TRA7"))
        for raw in ("Ittigen TRA12 Strasse", "TRA1234567", "Ittigen_TRA12; https://example.org", "12 TRA"):
            with self.subTest(raw=raw):
                self.assertFalse(transformers.CLEAN_NAME.fullmatch(raw))

    def test_a_place_name_is_kept_as_read_also_when_other_dots_of_the_number_carry_another_one(self):
        """Dots of one number in two municipalities keep their own place name (no vote over the run)."""
        dots = [
            transformers.Dot(2617066.0, 1175864.0, raw_label="Oberhofen_TRA20841"),
            transformers.Dot(2616980.0, 1175864.0, raw_label="Hilterfingen_TRA20841"),
            transformers.Dot(2616960.0, 1175864.0, raw_label="Hilterfingen_TRA20841"),
            transformers.Dot(2616940.0, 1175864.0, raw_label="Hilterfingen TRA20841"),
            # Also right next to each other: a place name that was read is never replaced.
            transformers.Dot(2616945.0, 1175864.0, raw_label="Oberhofen_TRA20841"),
            transformers.Dot(0, 0, raw_label="Strasse 5"),
            transformers.Dot(0, 0, raw_label="TRA7"),
        ]
        transformers.settle_names(dots)
        self.assertEqual(
            [dot.name for dot in dots],
            ["Oberhofen_TRA20841", "Hilterfingen_TRA20841", "Hilterfingen_TRA20841", "Hilterfingen_TRA20841",
             "Oberhofen_TRA20841", "", "TRA7"],
        )

    def test_a_missing_or_garbled_place_name_is_repaired_only_by_near_dots_of_the_same_number(self):
        radius = transformers.PLACE_REPAIR_RADIUS
        self.assertEqual(radius, 50.0)
        dots = [
            transformers.Dot(1000.0, 1000.0, raw_label="Hilterfingen_TRA20841"),
            transformers.Dot(1020.0, 1000.0, raw_label="Hilterfingen_TRA20841"),
            transformers.Dot(1010.0, 1005.0, raw_label="e1_TRA20841"),  # the place name was lost: repaired
            transformers.Dot(1000.0, 1000.0 + radius, raw_label="TRA20841"),  # at the radius: repaired
            transformers.Dot(1000.0, 1000.5 + radius, raw_label="TRA20841"),  # just outside of every named dot
            transformers.Dot(1015.0, 1000.0, raw_label="ilterfingen_TRA20841"),  # no capital: not a place name
            transformers.Dot(1010.0, 1000.0, raw_label="TRA1540"),  # another number: its neighbours do not count
            transformers.Dot(5000.0, 5000.0, raw_label="ttigen_TRA12"),  # nothing near: stays as read
        ]
        transformers.settle_names(dots)
        self.assertEqual(
            [dot.name for dot in dots],
            ["Hilterfingen_TRA20841", "Hilterfingen_TRA20841", "Hilterfingen_TRA20841", "Hilterfingen_TRA20841",
             "TRA20841", "Hilterfingen_TRA20841", "TRA1540", "ttigen_TRA12"],
        )

    def test_a_missing_place_name_between_two_place_names_is_not_guessed(self):
        dots = [
            transformers.Dot(1000.0, 1000.0, raw_label="Oberhofen_TRA20841"),
            transformers.Dot(1020.0, 1000.0, raw_label="Hilterfingen_TRA20841"),
            transformers.Dot(1010.0, 1000.0, raw_label="TRA20841"),
        ]
        transformers.settle_names(dots)
        self.assertEqual([dot.name for dot in dots], ["Oberhofen_TRA20841", "Hilterfingen_TRA20841", "TRA20841"])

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
            transformers.Dot(2600001.0, 1200000.0, name="Ittigen_TRA12"),
            transformers.Dot(2600040.0, 1200000.0, name=""),
        ]
        stations = transformers.match_stations(buildings, dots)
        self.assertEqual(
            [(s.egid, s.match, s.name) for s in stations],
            # Building 2 is 9 m from the first dot and 30 m from the second: the nearest dot within 50 m is its match.
            [(1, "exact", "Ittigen_TRA12"), (2, "fallback", "Ittigen_TRA12"), (3, "none", "")],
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
        transformers.settle_names(dots)
        self.assertEqual(sorted(dot.name for dot in dots if dot.name), ["Ittigen_TRA12", "Ittigen_TRA3", "Ittigen_TRA5"])

    def test_of_two_labels_in_one_line_the_dot_takes_the_one_at_its_end(self):
        self.assertEqual(transformers._own_label("Ittigen_TRA5Ittigen_TRA6", "left"), "Ittigen_TRA5")
        self.assertEqual(transformers._own_label("Ittigen_TRA5Ittigen_TRA6", "right"), "Ittigen_TRA6")
        self.assertEqual(transformers._own_label("Ittigen_TRA5", "right"), "Ittigen_TRA5")
        self.assertEqual(transformers._own_label("Strasse", "left"), "Strasse")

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
        self.assertEqual(reader.read_lines([wide, narrow]), ["1_b", "AAb1_"])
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
        px = transformers.TILE_PX + 102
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
            return [dot.name for dot in dots], len(reader.crops)

        # The cut label is never given to the reader; the dot counts once, in the tile of its core.
        self.assertEqual(scan([first, second], ["Ittigen_TRA12"]), (["Ittigen_TRA12"], 1))
        # Without the neighbouring reading the dot has no name, rather than a wrong one.
        self.assertEqual(scan([empty, second], []), ([""], 0))

    def test_the_reading_of_another_dot_is_never_borrowed(self):
        dots = [transformers.Dot(1000.0, 1000.0), transformers.Dot(2000.0, 2000.0, raw_label="Ittigen_TRA3")]
        limit = transformers.SAME_DOT_METRES
        transformers._borrow_from_neighbours(dots, [(1000.0 + limit + 0.1, 1000.0, "Ittigen_TRA12")])
        self.assertEqual([dot.raw_label for dot in dots], ["", "Ittigen_TRA3"])
        transformers._borrow_from_neighbours(dots, [(1000.0 + limit - 0.1, 1000.0, "Ittigen_TRA12"),
                                                    (2000.0, 2000.0, "Ittigen_TRA99")])
        self.assertEqual([dot.raw_label for dot in dots], ["Ittigen_TRA12", "Ittigen_TRA3"])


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


class TileBodyTests(SimpleTestCase):
    """What the answer of one tile may be (D-118): a PNG of the requested size, at most ``MAX_TILE_BYTES``."""

    def fetch(self, session):
        return transformers.fetch_tile(session, (0, 0, 1, 1), transformers.TILE_PX + 102, (10, 60))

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
    def test_a_png_of_another_size_is_refused(self):
        png, _canvas = tile_png(64)
        with self.assertRaises(transformers.ScanFailure) as raised:
            self.fetch(FakeSession(responses=[FakeResponse(png, content_type="image/png")]))
        self.assertEqual(str(raised.exception), jobs.MAP_ANSWER)


class _TrickleServer(socketserver.ThreadingTCPServer):
    """A test-only server on 127.0.0.1 whose tile trickles: one byte every 0.3 s, as a faulty map server may do."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(self):
        self.closed = threading.Event()  # the client side went away
        self.connected = threading.Event()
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
            self.request.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: image/png\r\n\r\n")
            while time.monotonic() < ended:
                self.request.sendall(b"\x89")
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
                    transformers.make_session(), (0, 0, 1, 1), transformers.TILE_PX + 102, (10, 60), seconds=1.0,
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
        png, _canvas = tile_png(transformers.TILE_PX + 102)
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
        png, _canvas = tile_png(transformers.TILE_PX + 102)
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
                transformers.fetch_tile(session, (0, 0, 1, 1), transformers.TILE_PX + 102, (10, 60))
            self.assertEqual(str(raised.exception), reason)

    def test_the_session_has_no_proxy_or_netrc_and_names_the_purpose(self):
        session = transformers.make_session()
        self.assertIs(session.trust_env, False)
        self.assertIn("LEG-Platform", session.headers["User-Agent"])
        self.assertIn("transformer", session.headers["User-Agent"])

    def test_only_the_approved_map_address_is_requested(self):
        with patch.object(transformers, "WMS_URL", "https://example.org/ogc/"):
            with self.assertRaises(transformers.ScanFailure):
                transformers.fetch_tile(FakeSession(png=b""), (0, 0, 1, 1), transformers.TILE_PX + 102, (10, 60))

    def test_the_allowlist_of_the_import_code_holds_only_the_map_host(self):
        self.assertEqual(importer.APPROVED_WMS_URLS, frozenset({"https://qgisserver-extern.bkw.ch/ogc/"}))


class StoreTests(TestCase):
    databases = {"default", "addresses"}

    def setUp(self):
        publish([
            {"egid": 1001, "postal_code": "3063", "easting": 2600001, "northing": 1200001},
            {"egid": 1002, "postal_code": "3063", "easting": 2600002, "northing": 1200002},
            {"egid": 2001, "postal_code": "3048", "easting": 2600003, "northing": 1200003},
        ])
        ServicePostalCode.objects.create(postal_code="3063")
        ServicePostalCode.objects.create(postal_code="3048")
        self.claim = running_scan()

    def store(self, stations, codes):
        result = transformers.Result(
            postal_codes=tuple(codes), buildings=len(stations), with_name=0, tiles=1,
            stations=tuple(transformers.Station(*row) for row in stations),
        )
        transformers.store(result, self.claim.token, timezone.now())
        return result

    def rows(self, code):
        return sorted(TransformerStation.objects.filter(postal_code=code).values_list("egid", "name", "match"))

    def test_a_scan_replaces_only_the_rows_of_the_postal_codes_it_scanned(self):
        self.store([(1001, "3063", "Ittigen_TRA12", "exact"), (1002, "3063", "", "none"),
                    (2001, "3048", "TRA3", "fallback")], ("3048", "3063"))
        self.store([(1001, "3063", "Ittigen_TRA5", "exact")], ("3063",))
        self.assertEqual(self.rows("3063"), [(1001, "Ittigen_TRA5", "exact")])
        self.assertEqual(self.rows("3048"), [(2001, "TRA3", "fallback")])

    def test_a_row_whose_egid_left_the_generation_is_not_shown_by_a_lookup(self):
        self.store([(1001, "3063", "Ittigen_TRA12", "exact"), (9999, "3063", "TRA9", "exact")], ("3063",))
        self.assertEqual(transformers.station_of(1001), {"name": "Ittigen_TRA12", "match": "exact"})
        self.assertIsNone(transformers.station_of(9999))

    def test_a_building_moved_to_another_postal_code_keeps_one_row(self):
        self.store([(1001, "3063", "Ittigen_TRA12", "exact")], ("3063",))
        self.store([(1001, "3048", "TRA4", "exact")], ("3048",))
        self.assertEqual(TransformerStation.objects.filter(egid=1001).count(), 1)

    def test_a_failed_scan_changes_nothing_and_its_reason_stays_visible(self):
        self.store([(1001, "3063", "Ittigen_TRA12", "exact")], ("3063",))
        jobs.record_failure(running_scan(self.claim.token), transformers.ScanFailure(jobs.MAP_UNREACHABLE))
        self.assertEqual(self.rows("3063"), [(1001, "Ittigen_TRA12", "exact")])
        job = ImportRequest.objects.get(pk=1)
        self.assertEqual((job.last_transformer_state, job.last_transformer_error), ("failed", jobs.MAP_UNREACHABLE))
        self.assertEqual(status.build()["sources"][2]["error"], str(status.REASONS[jobs.MAP_UNREACHABLE]))

    def test_a_later_success_replaces_the_failure_and_sets_the_statistic(self):
        jobs.record_failure(running_scan(self.claim.token), transformers.ScanFailure(jobs.MAP_UNREACHABLE))
        claimed = running_scan(self.claim.token)
        result = transformers.Result(
            postal_codes=("3048", "3063"), buildings=2, with_name=1, tiles=2,
            stations=(transformers.Station(1001, "3063", "Ittigen_TRA12", "exact"),
                      transformers.Station(1002, "3063", "", "none")),
        )
        transformers.store(result, claimed.token, timezone.now())
        jobs.record_success(claimed, 2, transformer=result)
        job = ImportRequest.objects.get(pk=1)
        self.assertEqual((job.last_transformer_state, job.last_transformer_error), ("succeeded", ""))
        self.assertEqual((job.last_transformer_buildings, job.last_transformer_with_name), (2, 1))

    def test_a_server_without_the_reader_gets_a_fixed_reason_and_requests_no_tile(self):
        session = FakeSession()
        with patch.object(transformers, "LabelReader", side_effect=ImportError("not installed")):
            with self.assertRaises(transformers.ScanFailure) as raised:
                transformers.run_scan(self.claim.token, session=session)
        self.assertEqual(str(raised.exception), jobs.SCAN_READER_MISSING)
        self.assertEqual(session.calls, [])
        self.assertEqual(self.rows("3063"), [])

    def test_a_lost_claim_writes_nothing(self):
        ImportRequest.objects.filter(pk=1).update(claim_token=uuid.uuid4())
        with self.assertRaises(importer.ImportFailure):
            self.store([(1001, "3063", "TRA1", "exact")], ("3063",))
        self.assertEqual(self.rows("3063"), [])

    def test_the_buildings_are_those_of_the_postal_codes_with_an_egid_and_a_position(self):
        Address.objects.all().delete()
        publish([
            {"egid": 1001, "postal_code": "3063", "easting": 2600001, "northing": 1200001},
            {"egid": None, "postal_code": "3063", "easting": 2600002, "northing": 1200002},
            {"egid": 1003, "postal_code": "3063", "easting": None, "northing": None},
            {"egid": 1004, "postal_code": "9999", "easting": 2600004, "northing": 1200004},
        ], generation=Directory.objects.get(pk=1).generation)
        self.assertEqual([(b.egid, b.postal_code) for b in transformers.load_buildings(["3063"])], [(1001, "3063")])


class PostalCodePermissionTests(TestCase):
    def setUp(self):
        self.admin = ServicePostalCodeAdmin(ServicePostalCode, admin.site)

    def request_for(self, *, allowed):
        user = create_active_user(email=f"service-{uuid.uuid4().hex[:8]}@example.org")
        if allowed:
            user.user_permissions.add(Permission.objects.get(codename="manage_service_areas"))
        request = RequestFactory().get("/")
        request.user = type(user).objects.get(pk=user.pk)
        return request

    def test_only_the_service_area_right_gives_access_to_the_postal_codes(self):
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

    def test_the_right_is_declared_on_the_model(self):
        self.assertTrue(Permission.objects.filter(
            codename="manage_service_areas", content_type__app_label="addresses",
        ).exists())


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
        ServicePostalCode.objects.create(postal_code="3063")
        claimed = running_scan()
        result = transformers.Result(
            postal_codes=("3063",), buildings=2, with_name=1, tiles=1,
            stations=(transformers.Station(1001, "3063", "Ittigen_TRA12", "exact"),
                      transformers.Station(1002, "3063", "", "none")),
        )
        jobs.record_success(claimed, 2, transformer=result)
        row = status.build()["sources"][2]
        text = " ".join(str(value) for value in row.values())
        for forbidden in ("http", "qgisserver", "bkw.ch", "TRA12", "/ogc/"):
            self.assertNotIn(forbidden, text)
        figures = {figure["key"]: figure["published"] for figure in row["figures"]}
        self.assertEqual((figures["rows"], figures["with_name"], figures["postal_codes"]), ("2", "1", "3063"))


class MigrationAndRoutingTests(SimpleTestCase):
    def test_the_scan_migration_makes_the_setup_rebuild_the_directory_file(self):
        migration = MigrationLoader(None, ignore_no_migrations=True).get_migration("addresses", "0011_transformer_scan")
        self.assertTrue(setup._changes_directory(migration))

    def test_the_station_table_lives_in_the_directory_file_and_the_right_list_in_the_application_database(self):
        self.assertEqual(AddressRouter().db_for_write(TransformerStation), "addresses")
        self.assertIsNone(AddressRouter().db_for_write(ServicePostalCode))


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
        publish([])
        ServicePostalCode.objects.create(postal_code="3063")

    def test_the_pages_and_actions_of_the_administration_never_start_a_scan(self):
        directory = reverse("admin:addresses_importrequest_changelist")
        postal = reverse("admin:addresses_servicepostalcode_changelist")
        code = ServicePostalCode.objects.get(postal_code="3063")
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
            self.client.post(reverse("admin:addresses_servicepostalcode_add"), {"postal_code": "3048"})
            self.client.post(
                reverse("admin:addresses_servicepostalcode_change", args=[code.pk]), {"postal_code": "3049"},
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
    """Every change of the postal codes of the service area is a security event; the log line names the codes only."""

    databases = {"default", "addresses"}

    def setUp(self):
        person = create_active_user(f"area-{uuid.uuid4().hex[:8]}@example.org")
        person.set_privileges(is_staff=True, is_superuser=False)
        person.user_permissions.add(Permission.objects.get(codename="manage_service_areas"))
        self.person = person
        self.client = VerifiedClient()
        self.client.force_login(person)

    def events(self):
        return SecurityEvent.objects.filter(event=SecurityEvent.Event.SERVICE_AREA_CHANGED).count()

    def logged(self, action):
        with self.assertLogs("leg_platform.security", "WARNING") as logs:
            with self.captureOnCommitCallbacks(execute=True):
                action()
        return logs.output

    def test_add_change_and_delete_are_each_one_event_and_the_log_names_the_codes_only(self):
        add = reverse("admin:addresses_servicepostalcode_add")
        output = self.logged(lambda: self.client.post(add, {"postal_code": "3063"}))
        self.assertEqual(self.events(), 1)
        self.assertEqual(output, [
            "WARNING:leg_platform.security:The postal codes of the service area were changed "
            f"(actor {self.person.pk}, postal codes: 3063)."
        ])
        code = ServicePostalCode.objects.get(postal_code="3063")
        change = reverse("admin:addresses_servicepostalcode_change", args=[code.pk])
        output = self.logged(lambda: self.client.post(change, {"postal_code": "3048"}))
        self.assertEqual(self.events(), 2)
        self.assertIn("postal codes: 3048)", output[0])
        output = self.logged(
            lambda: self.client.post(
                reverse("admin:addresses_servicepostalcode_changelist"),
                {"action": "delete_selected", "_selected_action": [code.pk], "post": "yes"},
            )
        )
        self.assertEqual(self.events(), 3)
        self.assertIn("postal codes: none)", output[0])

    def test_a_refused_input_changes_nothing_and_records_nothing(self):
        self.client.post(reverse("admin:addresses_servicepostalcode_add"), {"postal_code": "0000"})
        self.assertFalse(ServicePostalCode.objects.exists())
        self.assertEqual(self.events(), 0)
