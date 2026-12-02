"""The area of a political municipality: its current boundary from swisstopo (D-118, amendment of 2026-12-02).

The transformer station scan decides by position which municipality a dot of the map belongs to. At the start of a
scan the boundary of every chosen municipality is read from the find service of the geo.admin.ch API (layer
``ch.swisstopo.swissboundaries3d-gemeinde-flaeche.fill``, public data; ``docs/SERVICES.md`` S-4). Nothing of the
answer is stored: the area lives in memory for one scan. The request carries the name of the municipality only (a
public name of the official address directory), never an address or anything about a person.

Source (checked 2026-12-02 with five municipalities): https://docs.geo.admin.ch/access-data/find-features.html
(parameters ``layer``, ``searchField``, ``searchText``, ``contains``, ``returnGeometry``, ``sr``). With
``contains=false`` the service answers the features whose ``gemname`` is exactly the search text: one per year of the
boundary history (44 to 177 in the checks, at most 200 per request), exactly one of them with the attribute
``is_current_jahr`` true. The geometry is ``rings`` of [easting, northing] in LV95 (``sr=2056``). The layer has no
attribute that ``layerDefs`` can filter, so the history cannot be left out of the answer.

Same hardening as the other outbound requests of the import code (``docs/SECURITY.md`` section 6): one fixed https
address, GET, no redirect, certificate verification, a session without proxy variables or ``.netrc``
(``transformers.make_session``), timeouts, a size limit, a hard total deadline (``http_budget``), strict checks of
the JSON. Every failure is a fixed sentence (``jobs.BOUNDARY_*``); nothing of the answer is logged.

numpy is imported where it is used, like the other packages of the scan.
"""

import json
import threading
from dataclasses import dataclass

import requests

from . import jobs
from .http_budget import Adapter, Budget
from .importer import ImportFailure

# The find service of the geo.admin.ch API: the same address as the building search (``swisstopo.FIND_URL``), written
# here again because only ``buildings`` may import that module (it carries what a person typed).
FIND_URL = "https://api3.geo.admin.ch/rest/services/api/MapServer/find"
LAYER = "ch.swisstopo.swissboundaries3d-gemeinde-flaeche.fill"
# (connect, read) seconds of one wait, and the hard limit of the whole request (connect, headers and body).
TIMEOUT = (10, 30)
TOTAL_SECONDS = 60
# The largest answer of the checks was 3.3 MB (177 years of a large municipality).
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
CHUNK_SIZE = 64 * 1024
# The service answers at most this many features; a full answer may have cut the current one.
MAX_FEATURES = 200
MAX_RINGS = 1000
MAX_POINTS = 200_000
# LV95 bounds of Switzerland (the same as ``importer.EASTING_RANGE`` and ``NORTHING_RANGE``).
EASTING_RANGE = (2480000.0, 2840000.0)
NORTHING_RANGE = (1070000.0, 1300000.0)
# ``Area.inside`` works in steps of at most this many points, and of at most ``INSIDE_CELLS`` point-edge pairs (a few
# arrays of that size are alive in one step: about 2 million pairs bound the memory to tens of MiB for any ring).
INSIDE_CHUNK = 512
INSIDE_CELLS = 2_000_000


class BoundaryFailure(ImportFailure):
    """A fixed, safe reason (``jobs.BOUNDARY_*``); never a part of the answer."""


@dataclass(frozen=True)
class Area:
    """The area of one municipality: its rings (tuples of (easting, northing)) in LV95.

    A point is inside when a ray from it crosses the rings an odd number of times. This holds for an area of several
    parts and for an area with holes, whatever the direction of the rings.
    """

    name: str
    canton: str
    rings: tuple

    def inside(self, east, north):
        """A boolean array: which of the points (arrays of eastings and northings) lie inside the area."""
        import numpy as np

        east = np.asarray(east, dtype=np.float64)
        north = np.asarray(north, dtype=np.float64)
        result = np.zeros(east.shape, dtype=bool)
        for ring in self.rings:
            points = np.asarray(ring, dtype=np.float64)
            x1, y1 = points[:, 0], points[:, 1]
            x2, y2 = np.roll(x1, -1), np.roll(y1, -1)
            rise = y2 - y1
            # An edge without a rise is never crossed by the test below; its slope is not used.
            slope = np.divide(x2 - x1, rise, out=np.zeros_like(rise), where=rise != 0)
            step = max(1, min(INSIDE_CHUNK, INSIDE_CELLS // len(points)))
            for start in range(0, east.size, step):
                x = east[start:start + step, None]
                y = north[start:start + step, None]
                crossed = ((y1 > y) != (y2 > y)) & (x < x1 + (y - y1) * slope)
                result[start:start + step] ^= (crossed.sum(axis=1) % 2).astype(bool)
        return result


def _ring(value, counted):
    if not isinstance(value, list) or len(value) < 4:
        raise BoundaryFailure(jobs.BOUNDARY_ANSWER)
    counted[0] += len(value)
    if counted[0] > MAX_POINTS:
        raise BoundaryFailure(jobs.BOUNDARY_ANSWER)
    ring = []
    for point in value:
        if (
            not isinstance(point, list) or len(point) != 2
            or any(isinstance(number, bool) or not isinstance(number, (int, float)) for number in point)
            or not EASTING_RANGE[0] <= point[0] <= EASTING_RANGE[1]
            or not NORTHING_RANGE[0] <= point[1] <= NORTHING_RANGE[1]
        ):
            raise BoundaryFailure(jobs.BOUNDARY_ANSWER)
        ring.append((float(point[0]), float(point[1])))
    return tuple(ring)


def parse(body, name, canton):
    """The ``Area`` of the municipality from the bytes of an answer: the one feature of the current year with exactly
    this name and canton. ``BoundaryFailure`` when there is none, more than one, or the answer is not as documented."""
    try:
        answer = json.loads(body)
    except (ValueError, UnicodeError, RecursionError):
        raise BoundaryFailure(jobs.BOUNDARY_ANSWER) from None
    results = answer.get("results") if isinstance(answer, dict) else None
    if not isinstance(results, list) or len(results) > MAX_FEATURES:
        raise BoundaryFailure(jobs.BOUNDARY_ANSWER)
    current = []
    for feature in results:
        attributes = feature.get("attributes") if isinstance(feature, dict) else None
        if not isinstance(attributes, dict) or feature.get("layerBodId") != LAYER:
            raise BoundaryFailure(jobs.BOUNDARY_ANSWER)
        if (
            attributes.get("is_current_jahr") is True
            and attributes.get("gemname") == name and attributes.get("kanton") == canton
        ):
            current.append(feature)
    if not current:
        # A full answer may have cut the current year: that is no statement about the municipality.
        raise BoundaryFailure(jobs.BOUNDARY_ANSWER if len(results) >= MAX_FEATURES else jobs.BOUNDARY_MISSING)
    if len(current) != 1:
        raise BoundaryFailure(jobs.BOUNDARY_ANSWER)
    geometry = current[0].get("geometry")
    rings = geometry.get("rings") if isinstance(geometry, dict) else None
    reference = geometry.get("spatialReference") if isinstance(geometry, dict) else None
    if (
        not isinstance(rings, list) or not 1 <= len(rings) <= MAX_RINGS
        or not isinstance(reference, dict) or reference.get("wkid") != 2056
    ):
        raise BoundaryFailure(jobs.BOUNDARY_ANSWER)
    counted = [0]
    return Area(name=name, canton=canton, rings=tuple(_ring(ring, counted) for ring in rings))


def _body(session, params):
    """One GET and its checks; returns the bytes. Runs in the helper thread of ``fetch``."""
    try:
        response = session.get(
            FIND_URL, params=params, timeout=TIMEOUT, allow_redirects=False, stream=True, verify=True,
            headers={"Accept-Encoding": "identity"},
        )
    except requests.RequestException:
        raise BoundaryFailure(jobs.BOUNDARY_UNREACHABLE) from None
    data = bytearray()
    try:
        with response:
            if response.status_code != 200:
                raise BoundaryFailure(jobs.BOUNDARY_ANSWER)
            if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                raise BoundaryFailure(jobs.BOUNDARY_ANSWER)
            media = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
            if media != "application/json":
                raise BoundaryFailure(jobs.BOUNDARY_ANSWER)
            for chunk in response.iter_content(CHUNK_SIZE):
                data.extend(chunk)
                if len(data) > MAX_RESPONSE_BYTES:
                    raise BoundaryFailure(jobs.BOUNDARY_ANSWER)
    except requests.RequestException:
        raise BoundaryFailure(jobs.BOUNDARY_UNREACHABLE) from None
    return bytes(data)


def fetch(session, name, canton, *, seconds=TOTAL_SECONDS):
    """The ``Area`` of the municipality ``name`` of ``canton``: one GET to the fixed address, at most ``seconds`` in
    all. At the deadline every socket of the request is shut down and ``BoundaryFailure`` is raised (``http_budget``)."""
    params = {
        "layer": LAYER, "searchField": "gemname", "searchText": name, "contains": "false",
        "returnGeometry": "true", "sr": "2056",
    }
    budget = Budget()
    adapter = Adapter(budget)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    outcome = {}

    def work():
        try:
            outcome["area"] = parse(_body(session, params), name, canton)
        except BoundaryFailure as failure:
            outcome["failure"] = failure
        except Exception:  # noqa: BLE001 - nothing of the answer may reach the caller or a log
            outcome["failure"] = BoundaryFailure(jobs.BOUNDARY_ANSWER)

    thread = threading.Thread(target=work, name="municipality-boundary", daemon=True)
    thread.start()
    try:
        thread.join(seconds)
        if thread.is_alive():
            budget.expire()
            thread.join(1)
            raise BoundaryFailure(jobs.BOUNDARY_UNREACHABLE)
    finally:
        adapter.close()
    if "failure" in outcome:
        raise outcome["failure"]
    return outcome["area"]
