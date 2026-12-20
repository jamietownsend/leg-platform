"""Transformer station of each building, from the public BKW high-discount map (D-118).

The weekly run (``schedule.run_transformer_weekly``, Saturdays after the plant register) and the command
``scan_transformer_stations`` read one WMS layer of the public map server of BKW Netz. Only the map tiles that contain a
building of the municipalities of the service area (``ServiceMunicipality``) are requested. Coloured dots are found by their
colour, each dot is matched to the nearest address point (``Address.easting``, ``Address.northing``), and the transformer
name is read from the label of the dot. Only the cleaned name is stored, one row per building in ``TransformerStation``
(no raw label, no image, no URL). The map, the dots and the matching follow ``bkw_leg_scanner.py`` of the project owner.

Reading the labels (D-118, method of 2026-12-01): the text lines of a tile are located with plain image morphology
(``label_lines``), each dot takes the nearest line within ``LABEL_TOUCH`` pixels (``assign_lines``; the map server moves
a label that would collide, so it is not always right of the dot), and only the small crop of that line is given to the
text recognition model (``LabelReader``). No text detection runs on the whole tile: that step needed several GiB. A
label that is cut at the tile edge gives no name (``read_labels``); the same dot seen whole in the overlap of the
neighbouring tile lends its reading (``_borrow_from_neighbours``). A dot that still has no readable label is asked for
again in small pictures of its own at a larger scale (``read_zoomed``).

Which municipality a dot belongs to is decided by its position (D-118 of 2026-12-02): the boundary of every chosen
municipality is fetched from swisstopo at the start of a scan (``boundaries``) and discarded afterwards. A dot outside
every chosen municipality is left out, whatever its label says. The place name of the label is only a consistency
check: the place name that the large majority of the dots of a municipality carry is that municipality's form on the
map; a dot with another place name gets no name (``settle_names``).

Politeness and limits (D-118): one request at a time; at least ``TILE_PAUSE_SECONDS`` between two requests; a total time
limit ``MAX_SCAN_SECONDS`` per run; a hard total time limit ``REQUEST_SECONDS`` per tile request (``http_budget``, as in
the downloads of ``importer``); at most ``MAX_TILES_PER_RUN`` tiles per run (a larger area is refused, never cut) and
at most ``MAX_ZOOM_REQUESTS`` pictures of single dots; a
user agent that names LEG-Platform and the purpose; HTTPS only; no redirects; certificate verification on; no proxy
variables and no ``.netrc``; no credentials.

The image and OCR packages (numpy, scipy, Pillow, OpenCV, onnxruntime; ``requirements/transformers.txt``, server only) are
imported where they are used, so the rest of the application and its tests never load them. rapidocr-onnxruntime is
installed for its recognition model file only; the package itself is never imported.
"""

import importlib.util
import io
import logging
from collections import Counter
from pathlib import Path
import re
import threading
import time
from dataclasses import dataclass

import requests
from django.db import transaction
from django.utils import timezone

from . import boundaries, importer, jobs
from .http_budget import Adapter, Budget
from .importer import ImportFailure
from .models import (
    DIRECTORY_ALIAS, Address, Directory, ImportRequest, Municipality, ServiceMunicipality, TransformerStation,
)

logger = logging.getLogger(__name__)

WMS_URL = importer.TRANSFORMER_WMS_URL
WMS_MAP = "/home/qgisuser/QGIS_Data_base_extern/extern/leg/high_discount.qgz"  # the map on the BKW server
WMS_LAYER = "high_discount"
CRS = "EPSG:2056"  # LV95
USER_AGENT = "LEG-Platform/1.0 (transformer station match of the LEG; read only, one request at a time)"
# Map geometry (the values of bkw_leg_scanner.py): tiles of 200 m, 2048 pixels, about 10 cm per pixel.
TILE_SIZE = 200.0
TILE_PX = 2048
# Every tile shows this much of its neighbours on each side, so that the label of every dot of its core is whole in
# it. Measured on 172 tiles of two areas (2026-12-02): a label reaches at most 146 pixels (14.3 m) to the left or right
# of its dot (8 pixels of gap, then 6.24 pixels per character; the longest label seen has 22 characters) and 22 pixels
# up or down. 25 m (256 pixels) hold a label of 38 characters: a place name of 28 letters with a number of six digits.
# With 5 m (until 2026-12-02) about 1 % of the dots had their label cut in every tile. The map server declares no
# largest picture size (GetCapabilities of 2026-12-01).
TILE_OVERLAP = 25.0
# The side of a requested picture in pixels: the tile and its overlap at the same scale (about 10 pixels per metre;
# the label reader depends on that scale).
FETCH_PX = TILE_PX + int(round(2 * TILE_OVERLAP / (TILE_SIZE / TILE_PX)))
# A cell without a building is requested too when a building lies within this distance of it (in east or north): the
# dot of a building at the edge of its cell can lie in the next cell (owner decision 2026-12-02: 25 m). Measured on two
# municipalities: 64 and 108 tiles instead of 56 and 96, and 5 of the 6 reference dots that no tile showed before.
CELL_MARGIN = 25.0
# A dot whose label could not be read at the normal scale is asked for again in a small picture of its own at five
# times the scale (D-118, 2026-12-02): in tight rows of dots the map server leaves a label out or prints labels over
# each other, and draws them at the larger scale. Dots and labels keep their size in pixels, so the reader works as it
# is. Measured: 0 of 1,237 and 7 of 1,864 dots of two municipalities needed it, and all 7 were then read correctly.
# The pictures of one dot, in order: the side in metres of a picture centred on the dot, each step four times closer
# (owner decision 2026-12-02), four steps at most (the safety stop). 20 m is the measured step (51.2 pixels per metre);
# then 204.8, 819.2 and 3,276.8 pixels per metre. The ladder ends earlier: at the first accepted label, or when the
# dot is alone in the picture and still has no accepted label (a closer picture cannot show more). At 5 m the next dot
# of the tightest measured row (4.4 m away) is already outside the picture. At every step the whole label of the dot
# fits, wherever the map server puts it: dots and labels keep their size in pixels, a label reaches at most 146 pixels
# sideways and 22 pixels up or down from its dot (256 pixels for the longest label that can be stored), and the dot is
# 512 pixels from every edge.
ZOOM_STEPS = (20.0, 5.0, 1.25, 0.3125)
ZOOM_PX = 1024
# The dot of a picture is the one at its centre: exactly one dot within this distance (metres). Half the distance
# within which two sightings are the same dot (``SAME_DOT_METRES``); in the 7 measured pictures the dot lay 1 to 4
# pixels (at most 0.08 m) from the centre. More than one dot there: a closer picture is asked for. None: no name.
ZOOM_CENTRE_METRES = 0.25
# Politeness (D-118). The pause is measured from the end of one request to the start of the next.
TILE_PAUSE_SECONDS = 1.0
# At most this many tiles per run. A tile is one request; 300 requests with the pause take about 5 minutes of pauses
# plus the rendering of the server. A municipality of the service area needs well under this; a larger area is refused
# and the owner decides (D-118).
MAX_TILES_PER_RUN = 300
# At most this many requests for single dots per run (every step of every dot is one), a fifth of the tile limit:
# eight times the largest measured need (7 dots, one request each), at most 60 more requests and about two more
# minutes. The dots beyond it stay without a name.
MAX_ZOOM_REQUESTS = MAX_TILES_PER_RUN // 5
# The whole run, from the first tile request to the last picture of a single dot: at most one hour.
MAX_SCAN_SECONDS = 3600
# Per request: connect and read (seconds); each one is also cut at the rest of the run's time.
REQUEST_TIMEOUT = (10, 60)
# Per request, hard: connect, headers and body together (a socket timeout alone lets a trickling server hold the run).
# The request is also cut at the rest of the run's time (D-118, docs/SECURITY.md section 6).
REQUEST_SECONDS = 60
MAX_TILE_BYTES = 16 * 1024 * 1024
# Matching and labels (the values of bkw_leg_scanner.py).
EXACT_RADIUS = 3.0  # metres: a dot this close to an address point is an exact match
FALLBACK_RADIUS = 50.0  # metres: otherwise the nearest dot within this radius
SATURATION_MIN = 50  # max(R, G, B) - min(R, G, B): dots are saturated, labels are grey
MIN_DOT_PIXELS = 6
MAX_DOT_PIXELS = 400
# Labels, in pixels of a tile (about 10 pixels per metre; measured on 63 tiles on 2026-12-01: a text line is 12 pixels
# high, the outline of a dot has a radius of 5 pixels, the usual label starts 11 pixels right of the dot centre).
INK_BELOW = 200  # grey below this is ink: the text is dark grey on a white halo or on transparent ground
DOT_ERASE_RADIUS = 7  # the dark outline ring of a dot is not text
LINE_JOIN = (5, 2)  # (columns, rows): ink this close on each side is one line; the underscore sits low
MIN_LINE_WIDTH = 30
MIN_LINE_HEIGHT = 7
MAX_LINE_HEIGHT = 18  # higher: two labels printed over each other, not readable
# Wider: not one label (the longest name ``CLEAN_NAME`` allows, 51 characters, is about 320 pixels wide).
MAX_LINE_WIDTH = 400
# More dots in one tile than a map of buildings can show (the densest measured tile has fewer than 150): the answer is
# not the expected map, the scan ends (bounds the work of one tile).
MAX_DOTS_PER_TILE = 2000
LABEL_TOUCH = 16  # a dot's label line is at most this far from the dot centre
# In a picture of one dot (``read_zoomed``), the label line of the dot at the centre counts only when no other dot of
# the picture lies within this many pixels of the line: the label of a neighbour, moved by the map server to the left
# of the neighbour or below it, can end next to a dot whose own label is not drawn, and would name it with the
# neighbour's station.
ZOOM_LINE_CLEARANCE = 2 * LABEL_TOUCH
# White margin of the crop given to the recognition. The vertical one matters: with 2 pixels every place name of the
# measured tiles was read correctly, with 5 or 6 pixels the model dropped letters ("Hiterfingen").
CROP_MARGIN = (4, 2)  # (columns, rows)
SAME_DOT_METRES = 0.5  # the same dot seen in two overlapping tiles
# The recognition model: the file bundled with rapidocr-onnxruntime (PP-OCRv3 recognition, CTC), run with onnxruntime.
RECOGNITION_PACKAGE = "rapidocr_onnxruntime"
RECOGNITION_MODEL = "models/ch_PP-OCRv3_rec_infer.onnx"
RECOGNITION_HEIGHT = 48  # the input height of the model
RECOGNITION_BATCH = 16  # lines per model call (bounds the memory of one call)
RECOGNITION_THREADS = 1
# A label of the map, the whole text: an optional place name of letters with an underscore, "TRA" and the number. A
# text with anything else (a digit in the place name, text before or after) is no label.
LABEL = r"(?:[^\W\d_]{1,40}_)?TRA\d{1,6}"
TRAFO_PATTERN = re.compile(r"(?:([^\W\d_]{1,40})_)?TRA(\d{1,6})")
MERGED_LABELS = re.compile(rf"(?:{LABEL}){{2,}}")
# A line gives no name when the mean score of its characters is below this (``LabelReader.read_lines``). Measured on
# 3,385 lines of two areas (2026-12-02): the lowest score of a correctly read label is 0.888, the median 0.94 to 0.95.
# A second rule, "no character outside the alphabet may score highest at any step", was measured and not built: it
# dropped 10 lines and no wrong one: 9 correctly read labels (8 of one station number, 1 of a neighbouring
# municipality) and one line of two labels printed into each other, which is no label anyway.
MIN_CONFIDENCE = 0.8
# What can be stored: a place name, "_TRA" and the number (e.g. "Ittigen_TRA12"); nothing else. A scan always stores
# the place name (the form of the municipality on the map, ``settle_names``); the bare form "TRA12" is still accepted
# for rows of earlier scans.
CLEAN_NAME = re.compile(r"(?:[^\W\d_]{1,40}_)?TRA\d{1,6}")
MAX_NAME_LENGTH = 64
# The place name of a municipality on the map (``settle_names``): the one that at least this share of its dots with a
# readable place name carry. Below it the municipality has no form and none of its dots gets a name.
LABEL_FORM_SHARE = 0.8
# At least this share of the buildings of a municipality must lie inside its fetched boundary, else the two sources do
# not describe the same municipality and the scan is refused before the first map tile (measured: 100 % on two areas).
AREA_BUILDING_SHARE = 0.99
# A scan that names fewer than this share of the buildings that the stored rows of the municipality name is refused
# (a changed map would otherwise empty the stations, and with them the derived circuits).
NAMED_SHARE_KEPT = 0.5
# A cell without a building is requested only when it shows a part of a chosen municipality: checked at points this far
# apart (metres) and at the corner points of the boundary.
CELL_SAMPLE_STEP = 25.0
# Rows per statement that lists primary or EGID values (SQLite < 3.32 allows 999 host parameters, D-075).
IN_CHUNK = 900
BATCH_SIZE = 2000


class ScanFailure(ImportFailure):
    """A fixed, safe reason of a failed scan (``jobs.TRANSFORMER_FAILURES``); never map data or addresses."""


@dataclass(frozen=True)
class Building:
    egid: int
    municipality: str
    east: float
    north: float


@dataclass
class Dot:
    east: float
    north: float
    col: float = 0.0
    row: float = 0.0
    # The raw text of the label: held in memory for the name only, never stored, logged or shown.
    raw_label: str = ""
    name: str = ""
    # The chosen municipality whose area holds the dot (its name in the directory). Set by ``settle_names``.
    municipality: str = ""
    # The rectangle (left, top, right, bottom) of the label line that was read for the dot; () when none was read.
    label_box: tuple = ()
    # The raw labels of a dot that two tiles read differently (in memory only, like ``raw_label``); () otherwise.
    disputed: tuple = ()


@dataclass(frozen=True)
class Station:
    egid: int
    municipality: str
    name: str
    match: str


@dataclass(frozen=True)
class Result:
    """The outcome of a successful scan (the statistic of the last success and the rows to store)."""

    municipalities: tuple
    buildings: int
    with_name: int
    tiles: int
    stations: tuple


# ---------------------------------------------------------------- buildings


def service_municipalities():
    """(name, canton) of the municipalities of the service area, sorted (``ServiceMunicipality``, chosen by staff)."""
    return list(ServiceMunicipality.objects.order_by("name").values_list("name", "canton"))


def published_generation():
    """The published address generation, or None while no address directory has been imported.

    The import creates the row with an unused generation and no rows before its first publication (``importer``), so a
    directory counts as published only with addresses (the rule of ``jobs.directory_is_empty``). A read error is raised.
    """
    return Directory.objects.filter(pk=1, row_count__gt=0).values_list("generation", flat=True).first()


def load_buildings(municipalities, generation):
    """One building per EGID of the municipalities ((name, canton) pairs), from the address generation ``generation``
    (with LV95 coordinates).

    A building with several address rows keeps its first row (the position is the same for its entrances). No postal
    code is involved. ``ScanFailure`` when the generation holds no municipalities (imported before they were kept) or
    one of the pairs is not in it (a merger, or the same name in another canton: staff choose again; nothing is guessed).
    """
    if generation is None or not municipalities:
        return []
    wanted = set(municipalities)
    names = sorted({name for name, _canton in wanted})
    found = {
        key: name
        for key, name, canton in Municipality.objects.filter(generation=generation, name__in=names).values_list(
            "pk", "name", "canton",
        )
        if (name, canton) in wanted
    }
    if len(found) != len(wanted):
        if not Municipality.objects.filter(generation=generation).exists():
            raise ScanFailure(jobs.SCAN_NO_MUNICIPALITY_DATA)
        raise ScanFailure(jobs.SCAN_MUNICIPALITY_UNKNOWN)
    rows = (
        # The key of a municipality belongs to one generation: no filter on the generation, so that the index
        # ``addr_municipality`` is used.
        Address.objects.filter(
            municipality_id__in=list(found), egid__isnull=False, easting__isnull=False, northing__isnull=False,
        )
        .order_by("egid", "pk")
        .values_list("egid", "municipality_id", "easting", "northing")
    )
    seen = {}
    for egid, municipality, east, north in rows:
        seen.setdefault(egid, Building(egid, found[municipality], float(east), float(north)))
    return list(seen.values())


def load_areas(municipalities, *, session, sleep):
    """The area (``boundaries.Area``) of every chosen municipality ((name, canton) pairs), fetched from swisstopo, one
    request each.

    Nothing of it is stored. A failure is a fixed ``ScanFailure``: the scan ends before the first map tile.
    """
    areas = []
    for index, (name, canton) in enumerate(municipalities):
        if index:
            sleep(TILE_PAUSE_SECONDS)
        try:
            areas.append(boundaries.fetch(session, name, canton))
        except boundaries.BoundaryFailure as failure:
            raise ScanFailure(str(failure)) from None
    return areas


def require_buildings_inside(buildings, areas):
    """Refuse the scan unless ``AREA_BUILDING_SHARE`` of the buildings of every municipality lie inside its own area.

    The buildings come from the address directory, the area from the boundary service: when they do not describe the
    same municipality (a boundary change that one source has and the other has not, a wrong answer), every dot would
    be left out and a scan without names would be stored. Checked before the first map tile.
    """
    import numpy as np

    by_name = {}
    for building in buildings:
        by_name.setdefault(building.municipality, []).append(building)
    for area in areas:
        members = by_name.get(area.name, [])
        if not members:
            continue
        held = area.inside(np.array([b.east for b in members]), np.array([b.north for b in members]))
        if int(held.sum()) < AREA_BUILDING_SHARE * len(members):
            logger.warning(
                "Transformer scan refused: %d of %d buildings of %s lie inside its boundary.",
                int(held.sum()), len(members), area.name,
            )
            raise ScanFailure(jobs.SCAN_AREA_MISMATCH)


def grid_origin(buildings):
    """The south-west corner of the tile grid: ``CELL_MARGIN`` south-west of the smallest easting and northing of the
    buildings, so that the margin of the outermost buildings needs no tile of its own."""
    return min(b.east for b in buildings) - CELL_MARGIN, min(b.north for b in buildings) - CELL_MARGIN


def occupied_cells(buildings, origin, areas=None):
    """Grid cells (column, row) of ``TILE_SIZE`` to request: those with a building, and those within ``CELL_MARGIN``
    of a building (the four corners of the square around it) that show a part of a chosen municipality (``areas``;
    None: not checked)."""
    ox, oy = origin
    own, near = set(), set()
    for building in buildings:
        own.add((int((building.east - ox) // TILE_SIZE), int((building.north - oy) // TILE_SIZE)))
        for east in (building.east - CELL_MARGIN, building.east + CELL_MARGIN):
            for north in (building.north - CELL_MARGIN, building.north + CELL_MARGIN):
                near.add((int((east - ox) // TILE_SIZE), int((north - oy) // TILE_SIZE)))
    extra = near - own
    if areas is not None:
        extra = {cell for cell in extra if _cell_shows(areas, ox + cell[0] * TILE_SIZE, oy + cell[1] * TILE_SIZE)}
    return sorted(own | extra)


def _cell_shows(areas, west, south):
    """Whether the cell with this south-west corner shows a part of one of the areas (sampled, see CELL_SAMPLE_STEP)."""
    import numpy as np

    steps = np.arange(0.0, TILE_SIZE + 1e-9, CELL_SAMPLE_STEP)
    east, north = (grid.ravel() for grid in np.meshgrid(west + steps, south + steps))
    for area in areas:
        if area.inside(east, north).any():
            return True
        for ring in area.rings:
            points = np.asarray(ring)
            if (
                (points[:, 0] >= west) & (points[:, 0] <= west + TILE_SIZE)
                & (points[:, 1] >= south) & (points[:, 1] <= south + TILE_SIZE)
            ).any():
                return True
    return False


# ---------------------------------------------------------------- map


def make_session():
    """A session without proxy variables, ``.netrc`` or redirects; certificate verification stays on."""
    session = requests.Session()
    session.trust_env = False
    session.headers.update({"User-Agent": USER_AGENT, "Accept-Encoding": "identity"})
    return session


def _png(data, px):
    """The tile as an RGBA array; ``ScanFailure`` unless it is a PNG of the requested size."""
    import numpy as np
    from PIL import Image

    try:
        with Image.open(io.BytesIO(bytes(data))) as picture:
            if picture.format != "PNG" or picture.size != (px, px):
                raise ScanFailure(jobs.MAP_ANSWER)
            return np.asarray(picture.convert("RGBA"))
    except (OSError, ValueError):
        raise ScanFailure(jobs.MAP_ANSWER) from None


def _render(session, params, px, timeout):
    """One GET of a tile and its checks; returns the RGBA array. Runs in the helper thread of ``fetch_tile``."""
    try:
        response = session.get(
            WMS_URL, params=params, timeout=timeout, allow_redirects=False, stream=True, verify=True,
        )
    except requests.RequestException:
        raise ScanFailure(jobs.MAP_UNREACHABLE) from None
    data = bytearray()
    try:
        with response:
            if response.status_code != 200:
                raise ScanFailure(jobs.MAP_ANSWER)
            if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                raise ScanFailure(jobs.MAP_ANSWER)
            media = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
            if media != "image/png":
                raise ScanFailure(jobs.MAP_ANSWER)
            for chunk in response.iter_content(64 * 1024):
                data.extend(chunk)
                if len(data) > MAX_TILE_BYTES:
                    raise ScanFailure(jobs.MAP_ANSWER)
    except requests.RequestException:
        raise ScanFailure(jobs.MAP_UNREACHABLE) from None
    return _png(data, px)


def fetch_tile(session, bbox, px, timeout, seconds=REQUEST_SECONDS):
    """Render one WMS tile (GetMap, PNG) and return it as an RGBA array.

    One GET, no redirect, the answer must be a PNG of at most ``MAX_TILE_BYTES``. Every failure is a fixed ``ScanFailure``.

    Hard total deadline (D-118, ``docs/SECURITY.md`` section 6): the request runs in a helper thread and the caller waits
    at most ``seconds`` (connect, headers and body together). At the deadline every socket of the request is shut down
    (``http_budget.Budget``), so that a read which trickles bytes ends at once, and ``ScanFailure`` is raised. The helper
    thread does not touch the database.
    """
    if WMS_URL not in importer.APPROVED_WMS_URLS:
        raise ScanFailure(jobs.MAP_ANSWER)
    params = {
        "MAP": WMS_MAP, "SERVICE": "WMS", "VERSION": "1.3.0", "REQUEST": "GetMap",
        "LAYERS": WMS_LAYER, "STYLES": "", "CRS": CRS,
        "BBOX": ",".join(f"{value:.3f}" for value in bbox),
        "WIDTH": px, "HEIGHT": px, "FORMAT": "image/png", "TRANSPARENT": "TRUE",
    }
    budget = Budget()
    adapter = Adapter(budget)
    # The approved address is HTTPS; the plain HTTP prefix is mounted too, so that the budget covers any scheme.
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    outcome = {}

    def work():
        try:
            outcome["png"] = _render(session, params, px, timeout)
        except ScanFailure as failure:
            outcome["failure"] = failure
        except Exception:  # noqa: BLE001 - nothing of the answer may reach the caller or a log
            outcome["failure"] = ScanFailure(jobs.MAP_ANSWER)

    thread = threading.Thread(target=work, name="transformer-tile", daemon=True)
    thread.start()
    try:
        thread.join(seconds)
        if thread.is_alive():
            budget.expire()
            thread.join(1)
            raise ScanFailure(jobs.MAP_TOO_LONG)
    finally:
        adapter.close()
    if "failure" in outcome:
        raise outcome["failure"]
    return outcome["png"]


def find_dots(img):
    """Return (col, row) of every coloured dot of the tile (saturated, of a size between the two limits)."""
    from scipy import ndimage

    import numpy as np

    # int16 holds every channel value (0 to 255) and every difference of two of them exactly; int64 would copy 4x the bytes.
    rgb = img[..., :3].astype(np.int16)
    alpha = img[..., 3]
    saturation = rgb.max(axis=-1) - rgb.min(axis=-1)
    mask = (alpha >= 128) & (saturation >= SATURATION_MIN)
    labels, count = ndimage.label(mask)
    if count == 0:
        return []
    index = range(1, count + 1)
    sizes = ndimage.sum(mask, labels, index)
    centres = ndimage.center_of_mass(mask, labels, index)
    dots = []
    for size, (row, col) in zip(sizes, centres):
        if MIN_DOT_PIXELS <= size <= MAX_DOT_PIXELS:
            dots.append((float(col), float(row)))
    return dots


def _grey_on_white(img):
    """The tile as a grey picture on white ground; the saturated pixels (the fill of the dots) are white, never ink."""
    import numpy as np

    rgb = img[..., :3]
    saturated = (rgb.max(axis=-1) - rgb.min(axis=-1)) >= SATURATION_MIN
    alpha = img[..., 3].astype(np.uint16)
    # uint16 holds every step: a mean of at most 255 times an alpha of at most 255, plus the white share.
    grey = rgb.sum(axis=-1, dtype=np.uint16) // 3
    grey = ((grey * alpha + 255 * (255 - alpha)) // 255).astype(np.uint8)
    grey[saturated] = 255
    return grey


def label_lines(grey, positions):
    """Boxes (left, top, right, bottom; right and bottom exclusive) of the text lines of a grey tile.

    Plain morphology, a few MiB: the outline ring of every dot (``positions``: column and row) is painted white in
    ``grey``, ink pixels are joined along the line, and each connected group that is large enough is one line.
    """
    import numpy as np
    from scipy import ndimage

    height, width = grey.shape
    radius = DOT_ERASE_RADIUS
    yy, xx = np.ogrid[-radius:radius + 1, -radius:radius + 1]
    disc = xx * xx + yy * yy <= radius * radius
    for col, row in positions:
        c, r = int(round(col)), int(round(row))
        top, left = max(r - radius, 0), max(c - radius, 0)
        bottom, right = min(r + radius + 1, height), min(c + radius + 1, width)
        if top < bottom and left < right:
            window = disc[top - (r - radius):bottom - (r - radius), left - (c - radius):right - (c - radius)]
            grey[top:bottom, left:right][window] = 255
    join_x, join_y = LINE_JOIN
    ink = (grey < INK_BELOW).view(np.uint8)
    joined = ndimage.maximum_filter(ink, size=(2 * join_y + 1, 2 * join_x + 1), mode="constant", cval=0)
    del ink
    groups, _count = ndimage.label(joined, structure=np.ones((3, 3), dtype=bool))
    del joined
    boxes = []
    for found in ndimage.find_objects(groups):
        rows, cols = found
        # The box of the ink itself: the joining added LINE_JOIN on each side (not beyond the tile edge).
        left = cols.start + join_x if cols.start > 0 else 0
        top = rows.start + join_y if rows.start > 0 else 0
        right = cols.stop - join_x if cols.stop < width else width
        bottom = rows.stop - join_y if rows.stop < height else height
        if right - left >= MIN_LINE_WIDTH and bottom - top >= MIN_LINE_HEIGHT:
            boxes.append((left, top, right, bottom))
    return boxes


def assign_lines(positions, boxes):
    """{dot index: (box index, side)}: each dot takes its nearest line within ``LABEL_TOUCH``; a line serves one dot.

    The distance is from the dot centre to the rectangle of the line. ``side`` is the end of the line at which the dot
    is ("left": the line starts at the dot, "right": it ends there), for two labels that run into each other.
    """
    import numpy as np

    if not positions or not boxes:
        return {}
    box = np.array(boxes, dtype=np.float32)
    pairs = []
    for index, (col, row) in enumerate(positions):
        dx = np.maximum(np.maximum(box[:, 0] - col, col - (box[:, 2] - 1)), 0)
        dy = np.maximum(np.maximum(box[:, 1] - row, row - (box[:, 3] - 1)), 0)
        distances = np.hypot(dx, dy)
        for line in np.flatnonzero(distances <= LABEL_TOUCH):
            pairs.append((float(distances[line]), index, int(line)))
    pairs.sort()
    taken_dots, taken_lines, assigned = set(), set(), {}
    for _distance, index, line in pairs:
        if index in taken_dots or line in taken_lines:
            continue
        taken_dots.add(index)
        taken_lines.add(line)
        left, _top, right, _bottom = boxes[line]
        col = positions[index][0]
        assigned[index] = (line, "left" if abs(col - left) <= abs(col - right) else "right")
    return assigned


def _own_label(text, side):
    """The text of the dot's own label: of two labels read as one line, the one at the dot's end of the line."""
    if not MERGED_LABELS.fullmatch(text):
        return text
    found = list(TRAFO_PATTERN.finditer(text))
    return (found[0] if side == "left" else found[-1]).group(0)


def read_labels(img, dots, reader):
    """Set ``raw_label`` of the dots of one tile from the label line of each dot (in memory only).

    ``reader.read_lines(crops)`` returns one text per crop (a grey ``uint8`` array of one text line on white). A dot
    gets no text when it has no line, when its line reaches the tile edge (a cut label reads as a plausible but wrong
    name, for example a shorter number) or when the line is too high or too wide to be one label.
    """
    if not dots:
        return
    grey = _grey_on_white(img)
    height, width = grey.shape
    positions = [(dot.col, dot.row) for dot in dots]
    boxes = label_lines(grey, positions)
    margin_x, margin_y = CROP_MARGIN
    crops, readers = [], []
    for index, (line, side) in sorted(assign_lines(positions, boxes).items()):
        left, top, right, bottom = boxes[line]
        if left <= 0 or top <= 0 or right >= width or bottom >= height:
            continue  # cut at the tile edge
        if bottom - top > MAX_LINE_HEIGHT or right - left > MAX_LINE_WIDTH:
            continue
        crops.append(grey[max(top - margin_y, 0):bottom + margin_y, max(left - margin_x, 0):right + margin_x])
        dots[index].label_box = (left, top, right, bottom)
        readers.append((dots[index], side))
    if not crops:
        return
    for (dot, side), text in zip(readers, reader.read_lines(crops), strict=True):
        dot.raw_label = _own_label(str(text).strip(), side)


class LabelReader:
    """Reads single text lines with the recognition model of rapidocr-onnxruntime (D-118).

    Only the model file of that package is used, with onnxruntime: the package is located, never imported, so its text
    detection, its angle classifier and their packages are not loaded. The output is limited to Latin letters, digits
    and the underscore (the model also knows Chinese characters). The interface is ``read_lines``; tests pass a fake.

    A line gives no text ("") when the model is not sure of it: when the mean score of its characters is below
    ``MIN_CONFIDENCE``. No name is better than a guessed one.
    """

    def __init__(self):
        spec = importlib.util.find_spec(RECOGNITION_PACKAGE)  # located only
        model = Path(spec.origin).parent / RECOGNITION_MODEL if spec is not None and spec.origin else None
        if model is None or not model.is_file():
            raise ImportError("The recognition model of the map reader is not installed.")
        import onnxruntime

        options = onnxruntime.SessionOptions()
        options.intra_op_num_threads = RECOGNITION_THREADS
        options.inter_op_num_threads = 1
        options.enable_cpu_mem_arena = False  # no growing arena: the memory stays near the largest batch
        options.log_severity_level = 3
        self._session = onnxruntime.InferenceSession(str(model), options, providers=["CPUExecutionProvider"])
        self._input = self._session.get_inputs()[0].name
        # The alphabet of the model is stored in the model file (one character per line; index 0 is the CTC blank).
        self._set_alphabet(self._session.get_modelmeta().custom_metadata_map["character"].splitlines())

    def _set_alphabet(self, characters):
        import numpy as np

        table = ["", *characters, " "]
        self._allowed = np.array([index == 0 or _is_label_character(ch) for index, ch in enumerate(table)])
        self._table = [ch for ch, keep in zip(table, self._allowed) if keep]

    def read_lines(self, crops):
        """Return the text of each crop (grey ``uint8`` arrays of one text line, any size), in the same order."""
        return ["" if confidence < MIN_CONFIDENCE else text for text, confidence, _digits in self.read_scored(crops)]

    def read_scored(self, crops):
        """(text, mean score of its characters, lowest score of a digit after the last "TRA") per crop, in the same
        order. The third value is 1.0 for a text without such digits; it is measured, not used (D-118)."""
        import cv2
        import numpy as np

        texts = [("", 0.0, 1.0)] * len(crops)
        # Lines of similar shape share a batch, so that little white padding is computed.
        order = sorted(range(len(crops)), key=lambda index: crops[index].shape[1] / crops[index].shape[0])
        for start in range(0, len(order), RECOGNITION_BATCH):
            batch = order[start:start + RECOGNITION_BATCH]
            resized = []
            for index in batch:
                crop = crops[index]
                width = max(8, int(round(crop.shape[1] * RECOGNITION_HEIGHT / crop.shape[0])))
                resized.append(cv2.resize(crop, (width, RECOGNITION_HEIGHT), interpolation=cv2.INTER_CUBIC))
            widest = max(picture.shape[1] for picture in resized)
            pixels = np.ones((len(batch), 3, RECOGNITION_HEIGHT, widest), dtype=np.float32)  # white padding
            for position, picture in enumerate(resized):
                pixels[position, :, :, :picture.shape[1]] = (picture.astype(np.float32) / 255 - 0.5) / 0.5
            scores = self._session.run(None, {self._input: pixels})[0][:, :, self._allowed]
            best = scores.argmax(axis=2)
            top = scores.max(axis=2)
            for position, index in enumerate(batch):
                characters, sure, last = [], [], 0
                for choice, score in zip(best[position], top[position]):
                    # CTC: a repeated choice is one character, index 0 is the blank between characters.
                    if choice != 0 and choice != last:
                        characters.append(self._table[choice])
                        sure.append(float(score))
                    last = choice
                confidence = sum(sure) / len(sure) if sure else 0.0
                text = "".join(characters)
                digits = sure[text.rfind("TRA") + 3:] if "TRA" in text else []
                texts[index] = (text, confidence, min(digits) if digits else 1.0)
        return texts


def _is_label_character(character):
    """A character a label of the map can hold: a Latin letter, an ASCII digit or the underscore."""
    if character == "_":
        return True
    if len(character) != 1:
        return False
    return (character.isdigit() and character.isascii()) or (character.isalpha() and ord(character) < 0x180)


def normalise_trafo(raw):
    """Split a raw label into (place name, transformer number), or None unless the whole text is one label.

    The place name is "" only when the whole text is "TRA" and the number.
    """
    match = TRAFO_PATTERN.fullmatch(raw)
    if not match:
        return None
    return match.group(1) or "", match.group(2)


def _label_form(places):
    """The place name of a municipality on the map: the one that ``LABEL_FORM_SHARE`` of the read place names are, or ""."""
    counts = Counter(place for place in places if place)
    if not counts:
        return ""
    form, count = counts.most_common(1)[0]
    if count < LABEL_FORM_SHARE * sum(counts.values()) or not CLEAN_NAME.fullmatch(f"{form}_TRA0"):
        return ""
    return form


def _municipality_of_dots(dots, areas, buildings):
    """Set ``Dot.municipality``: the municipality of the buildings within ``EXACT_RADIUS`` when they all belong to one
    (the dot of a building at the border can lie just outside the area), otherwise the chosen municipality whose area
    holds the dot, otherwise ""."""
    import numpy as np
    from scipy.spatial import cKDTree

    positions = np.array([[dot.east, dot.north] for dot in dots])
    for dot in dots:
        dot.municipality = ""
    if buildings:
        tree = cKDTree(np.array([[b.east, b.north] for b in buildings]))
        for dot, near in zip(dots, tree.query_ball_point(positions, EXACT_RADIUS)):
            owners = {buildings[index].municipality for index in near}
            # Buildings of two chosen municipalities this close to one dot: the buildings do not tell, the area does.
            if len(owners) == 1:
                dot.municipality = owners.pop()
    for area in areas:
        for dot, held in zip(dots, area.inside(positions[:, 0], positions[:, 1])):
            if held and not dot.municipality:
                dot.municipality = area.name


def settle_names(dots, areas, buildings=()):
    """Build the clean names from the raw labels and return the dots that can name a building (D-118).

    * The municipality of a dot is decided by its position (``_municipality_of_dots``): the municipality of a building
      of the scan within ``EXACT_RADIUS``, otherwise the chosen municipality whose area (``boundaries.Area``) holds it.
      A dot of no chosen municipality is left out of the result: it can never name a building, whatever its label.
    * The place name of the labels is a check, not a source: the place name that the large majority of the dots of a
      municipality carry is the form of that municipality on the map (``_label_form``; for example the first word of
      its official name). A dot with that place name, or with a label of the number only, is named with the form and
      its number. A dot with another place name gets no name (never a guess), so a building next to it gets none
      rather than the name of a dot further away. The number of such dots is logged, never their text.
    * A municipality whose dots carry readable labels but no such majority is not what the scan expects (a changed
      map, a reader that fails): ``ScanFailure``, nothing is stored.

    Nothing is taken over from other dots. The raw text is not kept in the name.
    """
    if not dots:
        return []
    _municipality_of_dots(dots, areas, buildings)
    kept, differing = [], 0
    for area in areas:
        members = [dot for dot in dots if dot.municipality == area.name]
        parsed = [normalise_trafo(dot.raw_label) for dot in members]
        form = _label_form(parts[0] for parts in parsed if parts)
        if not form and any(parsed):
            logger.warning("Transformer scan refused: the labels of %s do not agree on one place name.", area.name)
            raise ScanFailure(jobs.SCAN_NO_LABEL_FORM)
        for dot, parts in zip(members, parsed):
            dot.name = ""
            if parts and parts[0] and parts[0] != form:
                differing += 1
            elif parts:
                candidate = f"{form}_TRA{parts[1]}"
                if CLEAN_NAME.fullmatch(candidate) and len(candidate) <= MAX_NAME_LENGTH:
                    dot.name = candidate
        kept.extend(members)
    for dot in dots:
        if not dot.municipality:
            dot.name = ""
    logger.info(
        "Transformer scan: %d dots outside the chosen municipalities left out, %d labels with another place name left "
        "without a name.", len(dots) - len(kept), differing,
    )
    return kept


def _borrow_from_neighbours(dots, spare):
    """Settle the label of every dot from all the tiles that show it; returns the number of dots seen with two labels.

    ``spare`` holds (east, north, raw label) of every readable sighting of a dot, in the core or the overlap of a
    tile. The map server places the labels anew for every tile, so a label that is unreadable in one tile is often
    whole in the next one: a dot without a readable label takes the reading of the same dot (within
    ``SAME_DOT_METRES``) in another tile. When two tiles read the same dot differently, one of them is a reading
    mistake and nobody knows which: the dot loses its label here and is asked for again in a picture of its own
    (``read_zoomed``), which decides; without an accepted label there it stays without a name. Still the label of the
    dot itself, never the label of another dot.
    """
    import numpy as np
    from scipy.spatial import cKDTree

    if not dots or not spare:
        return 0
    tree = cKDTree(np.array([[east, north] for east, north, _raw in spare]))
    disputed = 0
    for dot, near in zip(dots, tree.query_ball_point(np.array([[dot.east, dot.north] for dot in dots]), SAME_DOT_METRES)):
        readings = {spare[index][2] for index in near}
        if normalise_trafo(dot.raw_label) is not None:
            readings.add(dot.raw_label)
        if len(readings) == 1:
            if normalise_trafo(dot.raw_label) is None:
                dot.raw_label = readings.pop()
        elif len(readings) > 1:
            dot.raw_label = ""
            dot.disputed = tuple(sorted(readings))
            disputed += 1
    return disputed


def _without_doubles(dots):
    """The dots without those that are the same dot seen in another tile (within ``SAME_DOT_METRES``): one of each is
    kept, a readable one first."""
    import numpy as np
    from scipy.spatial import cKDTree

    if len(dots) < 2:
        return list(dots)
    tree = cKDTree(np.array([[dot.east, dot.north] for dot in dots]))
    order = sorted(range(len(dots)), key=lambda index: (normalise_trafo(dots[index].raw_label) is None, index))
    dropped, kept = set(), []
    for index in order:
        if index in dropped:
            continue
        kept.append(index)
        dropped.update(tree.query_ball_point([dots[index].east, dots[index].north], SAME_DOT_METRES))
    return [dots[index] for index in sorted(kept)]


def _zoomed_picture(dot, side, *, session, reader, sleep, clock, deadline):
    """One picture of ``side`` metres centred on the dot. Returns (text, dots at the centre, dots in the picture,
    sightings): the text of the label of the dot at the centre when exactly one dot lies within
    ``ZOOM_CENTRE_METRES`` of it, else ""; ``sightings`` is (east, north, raw label) of every dot of the picture when
    it is the last step and shows more than one dot (``_name_together``), else ().
    One request, with the pause before it and the time limit of the run around it; a failing request (transport,
    status, type, size, not a picture of the asked size) is a ``ScanFailure`` like for a tile."""
    sleep(TILE_PAUSE_SECONDS)
    remaining = deadline - clock()
    if remaining <= 0:
        raise ScanFailure(jobs.MAP_TOO_LONG)
    half = side / 2
    box = (dot.east - half, dot.north - half, dot.east + half, dot.north + half)
    timeout = (min(REQUEST_TIMEOUT[0], remaining), min(REQUEST_TIMEOUT[1], remaining))
    img = fetch_tile(session, box, ZOOM_PX, timeout, seconds=min(REQUEST_SECONDS, remaining))
    positions = find_dots(img)
    if len(positions) > MAX_DOTS_PER_TILE:
        raise ScanFailure(jobs.MAP_ANSWER)
    found = [Dot(east=0.0, north=0.0, col=col, row=row) for col, row in positions]
    centre = ZOOM_PX / 2 - 0.5  # the pixel position of the middle of the picture (``_pixel_to_lv95``)
    reach = ZOOM_CENTRE_METRES * ZOOM_PX / side
    central = [seen for seen in found if (seen.col - centre) ** 2 + (seen.row - centre) ** 2 <= reach ** 2]
    text = ""
    if len(central) == 1:
        # All dots of the picture take part, so that the dot at the centre gets its own label, not a neighbour's.
        read_labels(img, found, reader)
        text = central[0].raw_label
        if text and _line_is_shared(central[0], found):
            text = ""  # the line may be the label of the other dot: no label here, the next step shows the dot alone
    sightings = ()
    if side == ZOOM_STEPS[-1] and len(found) > 1:
        if len(central) != 1:
            read_labels(img, found, reader)
        sightings = tuple((*_pixel_to_lv95(seen.col, seen.row, box, ZOOM_PX), seen.raw_label) for seen in found)
    del img
    if clock() > deadline:
        raise ScanFailure(jobs.MAP_TOO_LONG)
    return text, len(central), len(found), sightings


def _line_is_shared(dot, found):
    """Whether another dot of the picture lies within ``ZOOM_LINE_CLEARANCE`` pixels of the label line read for ``dot``.

    ``assign_lines`` gives a line to the nearest dot within ``LABEL_TOUCH``. In a picture of one dot the dot at the
    centre may have no label of its own while the label of a neighbour (moved by the map server to the left of the
    neighbour, or below it) ends next to it: that line would name the dot with the neighbour's station.
    """
    left, top, right, bottom = dot.label_box
    for other in found:
        if other is dot:
            continue
        dx = max(left - other.col, other.col - (right - 1), 0)
        dy = max(top - other.row, other.row - (bottom - 1), 0)
        if dx * dx + dy * dy <= ZOOM_LINE_CLEARANCE ** 2:
            return True
    return False


def _name_together(dot, sightings, dots, form):
    """The last step still shows several dots: dots this close together (the picture is ``ZOOM_STEPS[-1]`` across) are
    connections at one address and in one transformer circuit (owner decision 2026-12-02), so they take one label.

    Only the label lines that ``read_labels`` assigned to a dot of the picture are read (a line near no dot is not).
    When they give exactly one accepted label (whole labels with the form of the municipality or the number alone;
    one line, or several with the same number) and no whole label of another place name, the dot asked for and its
    partners are named with it; a dot that two tiles read differently only when the number is one of its two readings.

    A partner is a kept dot of the same municipality that lies inside the picture (its own position inside the box of
    ``ZOOM_STEPS[-1]`` around the dot asked for) at one of the dots found there (within ``SAME_DOT_METRES``), and that
    has no name and no whole label: a dot that carries a whole label of another place name was read and is left as
    it is. Returns the dots it dealt with (named or not): none of them is asked for again.
    """
    half = ZOOM_STEPS[-1] / 2
    partners = [
        other for other in dots
        if other is not dot and not other.name and other.municipality == dot.municipality
        and normalise_trafo(other.raw_label) is None
        and abs(other.east - dot.east) <= half and abs(other.north - dot.north) <= half
        and any(
            (other.east - east) ** 2 + (other.north - north) ** 2 <= SAME_DOT_METRES ** 2
            for east, north, _raw in sightings
        )
    ]
    partners.append(dot)
    whole = [parts for parts in (normalise_trafo(raw) for _east, _north, raw in sightings if raw) if parts]
    numbers = {number for _place, number in whole}
    if len(numbers) == 1 and all(place in ("", form) for place, _number in whole):
        number = numbers.pop()
        candidate = f"{form}_TRA{number}"
        if CLEAN_NAME.fullmatch(candidate) and len(candidate) <= MAX_NAME_LENGTH:
            for other in partners:
                if other.disputed and number not in {normalise_trafo(seen)[1] for seen in other.disputed}:
                    continue
                other.raw_label, other.name = candidate, candidate
    return partners


def read_zoomed(dots, *, session, reader, sleep, clock, deadline):
    """Ask the map again for every dot without an accepted label, in pictures of the dot at a larger and larger scale
    (``ZOOM_STEPS``, ``ZOOM_PX``), and name the dot from them. Returns the number of requests.

    ``dots``: the result of ``settle_names`` (the dots of the chosen municipalities, named where the normal pass read
    a label). A dot is asked for when its text is no label (nothing read, cut, printed over, below the confidence
    floor, or two tiles read it differently: the close picture then decides) and its municipality has a form on the
    map (learned from the normal pass; without one nothing could be checked).

    The ladder of one dot, step by step closer:

    * exactly one dot within ``ZOOM_CENTRE_METRES`` of the centre and its label is accepted (a whole label with the
      form of the municipality or the number alone, read above the confidence floor: the rules of every label; and
      no other dot of the picture next to that label line, ``_line_is_shared``): the dot is named, the ladder ends.
      The first accepted label counts. For a dot that two tiles read differently it must be one of those two
      readings (``Dot.disputed``); a third number leaves the dot without a name and ends the ladder.
    * no dot at the centre of a valid picture: the dot stays without a name, the ladder ends (the map does not show
      the dot where the tiles did).
    * the dot is alone in the picture and its label is still not accepted: a closer picture cannot show more, the
      dot stays without a name, the ladder ends.
    * otherwise (several dots at the centre, or other dots in the picture and no accepted label): the next step,
      until the last one.
    * the last step still shows several dots and gave no name by the rules above: the dots are at one address and
      take one label together (``_name_together``). Only there the rule of the one dot at the centre and the rule of
      the line next to another dot give way.

    Every request is a ``fetch_tile`` with all its checks, at least ``TILE_PAUSE_SECONDS`` after the one before and
    within the time limit of the run. A request that fails (transport, status, type, size) fails the scan like a
    failing tile: the server does not answer as expected, and nothing is stored (the stored rows stay). At most
    ``MAX_ZOOM_REQUESTS`` requests in all; the dots beyond stay without a name. One log line with numbers only.
    """
    forms = {}
    for dot in dots:
        if dot.name:
            forms.setdefault(dot.municipality, dot.name.rsplit("_TRA", 1)[0])
    wanted = [dot for dot in dots if normalise_trafo(dot.raw_label) is None and dot.municipality in forms]
    if not wanted or reader is None:
        return 0
    requests_made = named = asked = groups = 0
    settled = set()  # the dots asked for, and those dealt with in the picture of a partner (by identity)
    for dot in wanted:
        if id(dot) in settled:
            continue
        if requests_made >= MAX_ZOOM_REQUESTS:
            break
        asked += 1
        settled.add(id(dot))
        for side in ZOOM_STEPS:
            if requests_made >= MAX_ZOOM_REQUESTS:
                break
            requests_made += 1
            text, central, visible, sightings = _zoomed_picture(
                dot, side, session=session, reader=reader, sleep=sleep, clock=clock, deadline=deadline,
            )
            if central == 0:
                break
            parts = normalise_trafo(text) if central == 1 else None
            if parts and parts[0] in ("", forms[dot.municipality]):
                if dot.disputed and parts[1] not in {normalise_trafo(seen)[1] for seen in dot.disputed}:
                    break  # neither of the two readings of the tiles: three views, three numbers
                candidate = f"{forms[dot.municipality]}_TRA{parts[1]}"
                if CLEAN_NAME.fullmatch(candidate) and len(candidate) <= MAX_NAME_LENGTH:
                    dot.raw_label, dot.name = text, candidate
                    named += 1
                    break
            if central == 1 and visible == 1:
                break
            if sightings:
                partners = _name_together(dot, sightings, dots, forms[dot.municipality])
                settled.update(id(other) for other in partners)
                groups += 1
                named += sum(1 for other in partners if other.name)
    logger.info(
        "Transformer scan: %d dots without a readable label, %d asked for again at a larger scale with %d requests, "
        "%d named by it, %d groups of dots at one place read together, %d not asked for (request limit).",
        len(wanted), asked, requests_made, named, groups, sum(1 for dot in wanted if id(dot) not in settled),
    )
    return requests_made


def scan_tiles(buildings, *, session, reader, sleep, clock, progress=None, areas=None, deadline=None):
    """Request the tiles that contain the buildings, one at a time, and return (dots, tile count).

    The dots carry the raw text of their label; ``settle_names`` builds the names. Refused before the first request when the buildings need more than ``MAX_TILES_PER_RUN`` tiles. The pause and the
    time limit are checked here, around every request.
    """
    origin = grid_origin(buildings)
    cells = occupied_cells(buildings, origin, areas)
    if len(cells) > MAX_TILES_PER_RUN:
        raise ScanFailure(jobs.MAP_TOO_MANY_TILES)
    if deadline is None:
        deadline = clock() + MAX_SCAN_SECONDS
    fetch_px = FETCH_PX
    # The buildings of each tile core, per municipality: the progress counts them when their tile is done (D-122).
    per_cell = {}
    for building in buildings:
        cell = (int((building.east - origin[0]) // TILE_SIZE), int((building.north - origin[1]) // TILE_SIZE))
        per_cell.setdefault(cell, Counter())[building.municipality] += 1
    requested = set(cells)
    dots = []
    spare = []  # readable labels of dots in the overlap of a tile, for the same dot in the neighbouring tile
    last_end = None
    for i, j in cells:
        if last_end is not None:
            wait = TILE_PAUSE_SECONDS - (clock() - last_end)
            if wait > 0:
                sleep(wait)
        remaining = deadline - clock()
        if remaining <= 0:
            raise ScanFailure(jobs.MAP_TOO_LONG)
        x0 = origin[0] + i * TILE_SIZE
        y0 = origin[1] + j * TILE_SIZE
        x1, y1 = x0 + TILE_SIZE, y0 + TILE_SIZE
        box = (x0 - TILE_OVERLAP, y0 - TILE_OVERLAP, x1 + TILE_OVERLAP, y1 + TILE_OVERLAP)
        timeout = (min(REQUEST_TIMEOUT[0], remaining), min(REQUEST_TIMEOUT[1], remaining))
        img = fetch_tile(session, box, fetch_px, timeout, seconds=min(REQUEST_SECONDS, remaining))
        last_end = clock()
        positions = find_dots(img)
        if len(positions) > MAX_DOTS_PER_TILE:
            raise ScanFailure(jobs.MAP_ANSWER)
        found = []
        for col, row in positions:
            east, north = _pixel_to_lv95(col, row, box, fetch_px)
            found.append(Dot(east=east, north=north, col=col, row=row))
        if found and reader is not None:
            # The time limit also holds inside a tile: before and after the reading of its labels.
            if clock() > deadline:
                raise ScanFailure(jobs.MAP_TOO_LONG)
            read_labels(img, found, reader)
            if clock() > deadline:
                raise ScanFailure(jobs.MAP_TOO_LONG)
        del img  # not kept while the next tile is requested and decoded
        # A dot belongs to the tile whose core holds it. The core is taken ``SAME_DOT_METRES`` wider, because the same
        # dot is found a fraction of a pixel apart in two tiles and could otherwise fall between two cores; a dot of
        # the overlap whose own cell is not requested at all is kept too (it can be the nearest dot of a building).
        # ``_without_doubles`` removes what was kept twice.
        for dot in found:
            cell = (int((dot.east - origin[0]) // TILE_SIZE), int((dot.north - origin[1]) // TILE_SIZE))
            in_core = (
                x0 - SAME_DOT_METRES <= dot.east < x1 + SAME_DOT_METRES
                and y0 - SAME_DOT_METRES <= dot.north < y1 + SAME_DOT_METRES
            )
            if in_core or cell not in requested:
                dots.append(dot)
            if normalise_trafo(dot.raw_label) is not None:
                spare.append((dot.east, dot.north, dot.raw_label))
        if progress is not None:
            progress.add_buildings(per_cell.get((i, j), {}))
    if clock() > deadline:
        raise ScanFailure(jobs.MAP_TOO_LONG)
    disputed = _borrow_from_neighbours(dots, spare)
    dots = _without_doubles(dots)
    if disputed:
        # A dot kept twice was counted twice; the number is an upper bound.
        logger.info("Transformer scan: %d sightings of dots that two tiles read differently were left without a label.", disputed)
    return dots, len(cells)


def _pixel_to_lv95(col, row, box, px):
    xmin, ymin, xmax, ymax = box
    east = xmin + (col + 0.5) * (xmax - xmin) / px
    north = ymax - (row + 0.5) * (ymax - ymin) / px
    return east, north


def match_stations(buildings, dots):
    """Pair every building with a dot: exact within ``EXACT_RADIUS``, nearest within ``FALLBACK_RADIUS``, else none.

    A building is paired only with the dots of its own municipality (``Dot.municipality``, set by ``settle_names``);
    the dots of another chosen municipality do not exist for it.
    """
    import numpy as np
    from scipy.spatial import cKDTree

    stations = [None] * len(buildings)
    groups = {}
    for index, building in enumerate(buildings):
        groups.setdefault(building.municipality, []).append(index)
    for municipality, members in groups.items():
        pool = [dot for dot in dots if dot.municipality == municipality]
        if not pool:
            for index in members:
                stations[index] = Station(buildings[index].egid, municipality, "", "none")
            continue
        tree = cKDTree(np.array([[d.east, d.north] for d in pool]))
        points = np.array([[buildings[index].east, buildings[index].north] for index in members])
        distances, indices = tree.query(points, distance_upper_bound=FALLBACK_RADIUS)
        for index, distance, nearest in zip(members, distances, indices):
            building = buildings[index]
            if not np.isfinite(distance):
                stations[index] = Station(building.egid, municipality, "", "none")
                continue
            kind = "exact" if float(distance) <= EXACT_RADIUS else "fallback"
            stations[index] = Station(building.egid, municipality, pool[int(nearest)].name, kind)
    return stations


# ---------------------------------------------------------------- run and store


def run_scan(claim_token, *, progress=None, session=None, reader=None, sleep=time.sleep, clock=time.monotonic):
    """Scan the municipalities, match the buildings and store the result (D-118). Returns the ``Result``.

    Nothing is stored unless every tile was read: a failure raises a ``ScanFailure`` and the stored rows stay as they were.
    ``session``, ``reader``, ``sleep`` and ``clock`` are injected by the tests.
    """
    municipalities = service_municipalities()
    if not municipalities:
        raise ScanFailure(jobs.SCAN_NO_MUNICIPALITIES)
    generation = published_generation()
    if generation is None:
        raise ScanFailure(jobs.SCAN_NO_DIRECTORY)
    buildings = load_buildings(municipalities, generation)
    if not buildings:
        raise ScanFailure(jobs.SCAN_NO_BUILDINGS)
    names = [name for name, _canton in municipalities]
    try:
        import numpy  # noqa: F401  (the server package check; the import error is a fixed text)
        import scipy  # noqa: F401
        import PIL  # noqa: F401
        if reader is None:
            import cv2  # noqa: F401  (resizes the label crops in ``LabelReader.read_lines``)
    except ImportError:
        raise ScanFailure(jobs.SCAN_READER_MISSING) from None
    if reader is None:
        try:
            reader = LabelReader()
        except ImportError:
            raise ScanFailure(jobs.SCAN_READER_MISSING) from None
    if progress is not None:
        # The map tiles: the buildings of each tile are counted when it is done (D-122).
        progress.phase("scanning")
        progress.set_buildings_total(Counter(building.municipality for building in buildings))
    session = session or make_session()
    areas = load_areas(municipalities, session=session, sleep=sleep)
    require_buildings_inside(buildings, areas)
    # One time limit for the tiles and the pictures of single dots.
    deadline = clock() + MAX_SCAN_SECONDS
    dots, tiles = scan_tiles(
        buildings, session=session, reader=reader, sleep=sleep, clock=clock, progress=progress, areas=areas,
        deadline=deadline,
    )
    if progress is not None:
        # The second reading of the unclear labels and the matching: no count, the page shows the time of the step.
        progress.phase("matching")
    # The form of each municipality is learned from the normal pass; the dots it left without a label are then asked
    # for again, and only after that the guards judge the result.
    dots = settle_names(dots, areas, buildings)
    read_zoomed(dots, session=session, reader=reader, sleep=sleep, clock=clock, deadline=deadline)
    require_labels_read(buildings, dots)
    stations = match_stations(buildings, dots)
    if progress is not None:
        progress.phase("publishing")
    result = Result(
        municipalities=tuple(names),
        buildings=len(stations),
        with_name=sum(1 for station in stations if station.name),
        tiles=tiles,
        stations=tuple(stations),
    )
    store(result, claim_token, timezone.now())
    return result


def named_before(municipality, egids):
    """How many stored rows name a building of the municipality: its own rows, and the rows of scans by postal code
    (an empty municipality, before 2026-12-02) of these EGIDs. A scan replaces those rows, so they count like the rows
    of the municipality: a first scan without names must not empty them."""
    rows = TransformerStation.objects.using(DIRECTORY_ALIAS).exclude(name="")
    count = rows.filter(municipality=municipality).count()
    egids = list(egids)
    for start in range(0, len(egids), IN_CHUNK):
        count += rows.filter(municipality="", egid__in=egids[start:start + IN_CHUNK]).count()
    return count


def require_labels_read(buildings, dots):
    """Refuse a scan in which a municipality has dots but not one readable label, while stored rows name its buildings.

    ``dots``: the result of ``settle_names``. No label at all is no "no form" case of ``settle_names`` (nothing was
    read), but it is the same sign of a changed map or a failing reader.
    """
    egids = {}
    for building in buildings:
        egids.setdefault(building.municipality, []).append(building.egid)
    for municipality, members in egids.items():
        own = [dot for dot in dots if dot.municipality == municipality]
        if own and not any(dot.name for dot in own) and named_before(municipality, members):
            logger.warning("Transformer scan refused: no label of %s could be read.", municipality)
            raise ScanFailure(jobs.SCAN_NO_LABEL_FORM)


def require_names_kept(result):
    """Refuse a result that names far fewer buildings of a municipality than its stored rows do (``NAMED_SHARE_KEPT``).

    A map that changed, or labels that are no longer read, would otherwise replace the stations by empty rows, and the
    scheduled ``fill_transformer_circuits`` would remove the circuits derived from them. The stored rows are those of
    ``named_before``: the rows of scans by postal code count for the buildings of the result, so the first scan after
    the update is judged like every other. Recovery from a lasting real drop: ``remove_transformer_stations``.
    """
    for municipality in result.municipalities:
        stations = [station for station in result.stations if station.municipality == municipality]
        before = named_before(municipality, [station.egid for station in stations])
        named = sum(1 for station in stations if station.name)
        if named < NAMED_SHARE_KEPT * before:
            logger.warning(
                "Transformer scan refused: %d buildings of %s got a name, the stored rows name %d.",
                named, municipality, before,
            )
            raise ScanFailure(jobs.SCAN_NAMES_DROPPED)


def _earlier_rows(municipality):
    """The querysets of the rows of scans by postal code (an empty municipality, before 2026-12-02) whose EGID is a
    building of the municipality in the published address generation, in chunks."""
    generation = published_generation()
    if generation is None:
        return []
    keys = list(Municipality.objects.filter(generation=generation, name=municipality).values_list("pk", flat=True))
    egids = list(
        Address.objects.filter(municipality_id__in=keys, egid__isnull=False)
        .order_by().values_list("egid", flat=True).distinct()
    ) if keys else []
    rows = TransformerStation.objects.using(DIRECTORY_ALIAS).filter(municipality="")
    return [rows.filter(egid__in=egids[start:start + IN_CHUNK]) for start in range(0, len(egids), IN_CHUNK)]


def count_stations(municipality):
    """The stored rows ``remove_stations`` would delete: (its own rows, rows of earlier scans)."""
    own = TransformerStation.objects.using(DIRECTORY_ALIAS).filter(municipality=municipality).count()
    return own, sum(chunk.count() for chunk in _earlier_rows(municipality))


def remove_stations(municipality):
    """Delete the stored rows of one municipality (command ``remove_transformer_stations``); returns (its own rows,
    rows of earlier scans).

    The rows of earlier scans are those with an empty municipality (scans by postal code, before 2026-12-02) whose EGID
    is a building of that municipality in the published address generation: they count in ``named_before``, so they
    must go the same way. The caller holds the lock of the import claim and has checked that no import or scan is alive.
    """
    own = TransformerStation.objects.using(DIRECTORY_ALIAS).filter(municipality=municipality).delete()[0]
    return own, sum(chunk.delete()[0] for chunk in _earlier_rows(municipality))


def _delete_rows(municipality, egids):
    """Delete the rows of one municipality and the rows of these EGIDs (a building keeps one row), in short statements."""
    TransformerStation.objects.using(DIRECTORY_ALIAS).filter(municipality=municipality).delete()
    for start in range(0, len(egids), IN_CHUNK):
        TransformerStation.objects.using(DIRECTORY_ALIAS).filter(egid__in=egids[start:start + IN_CHUNK]).delete()


def store(result, claim_token, scanned_at):
    """Replace the rows of the scanned municipalities in one transaction, after a complete scan (D-118).

    The claim must still be ours. Rows of other municipalities are not touched, nor the rows of the address generation.
    A row without a municipality (a scan by postal code, before 2026-12-02) is replaced only when its EGID is in the
    result; the others stay until ``remove_transformer_stations`` removes them.
    """
    if not ImportRequest.objects.filter(pk=1, claim_token=claim_token).exists():
        raise ImportFailure("The import lease was lost.")
    require_names_kept(result)
    with transaction.atomic(using=DIRECTORY_ALIAS):
        for municipality in result.municipalities:
            rows = [station for station in result.stations if station.municipality == municipality]
            _delete_rows(municipality, [station.egid for station in rows])
            TransformerStation.objects.using(DIRECTORY_ALIAS).bulk_create(
                [
                    TransformerStation(
                        egid=station.egid, municipality=station.municipality, name=station.name,
                        match=station.match, scanned_at=scanned_at,
                    )
                    for station in rows
                ],
                batch_size=BATCH_SIZE,
            )


def station_of(egid):
    """The transformer station of a building ({"name", "match"}), if the building is in the current address generation.

    Read only, two plain queries (no join across the databases). A row whose EGID left the generation is not shown.
    An import deletes the generation it replaced right after the switch (D-075): when the building is not found, the
    published generation is read once more, so that a generation replaced meanwhile does not count as "no station".
    """
    generation = published_generation()
    if generation is None:
        return None
    if not Address.objects.filter(generation=generation, egid=egid).exists():
        newer = published_generation()
        if newer is None or newer == generation or not Address.objects.filter(generation=newer, egid=egid).exists():
            return None
    return TransformerStation.objects.filter(egid=egid).values("name", "match").first()
