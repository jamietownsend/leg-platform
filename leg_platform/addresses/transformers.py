"""Transformer station of each building, from the public BKW high-discount map (D-118).

The weekly run (``schedule.run_transformer_weekly``, Saturdays after the plant register) and the command
``scan_transformer_stations`` read one WMS layer of the public map server of BKW Netz. Only the map tiles that contain a
building of the postal codes of the service area (``ServicePostalCode``) are requested. Coloured dots are found by their
colour, each dot is matched to the nearest address point (``Address.easting``, ``Address.northing``), and the transformer
name is read from the label of the dot. Only the cleaned name is stored, one row per building in ``TransformerStation``
(no raw label, no image, no URL). The map, the dots and the matching follow ``bkw_leg_scanner.py`` of the project owner.

Reading the labels (D-118, method of 2026-12-01): the text lines of a tile are located with plain image morphology
(``label_lines``), each dot takes the nearest line within ``LABEL_TOUCH`` pixels (``assign_lines``; the map server moves
a label that would collide, so it is not always right of the dot), and only the small crop of that line is given to the
text recognition model (``LabelReader``). No text detection runs on the whole tile: that step needed several GiB. A
label that is cut at the tile edge gives no name (``read_labels``); the same dot seen whole in the overlap of the
neighbouring tile lends its reading (``_borrow_from_neighbours``).

Politeness and limits (D-118): one request at a time; at least ``TILE_PAUSE_SECONDS`` between two requests; a total time
limit ``MAX_SCAN_SECONDS`` per run; a hard total time limit ``REQUEST_SECONDS`` per tile request (``http_budget``, as in
the downloads of ``importer``); at most ``MAX_TILES_PER_RUN`` tiles per run (a larger area is refused, never cut); a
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

from . import importer, jobs
from .http_budget import Adapter, Budget
from .importer import ImportFailure
from .models import DIRECTORY_ALIAS, Address, Directory, ImportRequest, ServicePostalCode, TransformerStation

logger = logging.getLogger(__name__)

WMS_URL = importer.TRANSFORMER_WMS_URL
WMS_MAP = "/home/qgisuser/QGIS_Data_base_extern/extern/leg/high_discount.qgz"  # the map on the BKW server
WMS_LAYER = "high_discount"
CRS = "EPSG:2056"  # LV95
USER_AGENT = "LEG-Platform/1.0 (transformer station match of the LEG; read only, one request at a time)"
# Map geometry (the values of bkw_leg_scanner.py): tiles of 200 m, 2048 pixels, about 10 cm per pixel.
TILE_SIZE = 200.0
TILE_PX = 2048
TILE_OVERLAP = 5.0
# Politeness (D-118). The pause is measured from the end of one request to the start of the next.
TILE_PAUSE_SECONDS = 1.0
# At most this many tiles per run. A tile is one request; 300 requests with the pause take about 5 minutes of pauses
# plus the rendering of the server. A municipality of the service area needs well under this; a larger area is refused
# and the owner decides (D-118).
MAX_TILES_PER_RUN = 300
# The whole run, from the first request to the last tile: at most one hour.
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
LABEL_TOUCH = 16  # a dot's label line is at most this far from the dot centre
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
# Where a label without a readable place name looks for dots of the same number (``settle_names``), in metres.
PLACE_REPAIR_RADIUS = 50.0
TRAFO_PATTERN = re.compile(r"([A-Za-zÀ-ſ]*)[_\s]?TRA\s?(\d+)", re.IGNORECASE)
# What is stored: an optional place name, "_TRA" and the number (e.g. "Ittigen_TRA12" or "TRA12"); nothing else.
CLEAN_NAME = re.compile(r"(?:[^\W\d_]{1,40}_)?TRA\d{1,6}")
# Rows per statement that lists primary or EGID values (SQLite < 3.32 allows 999 host parameters, D-075).
IN_CHUNK = 900
BATCH_SIZE = 2000


class ScanFailure(ImportFailure):
    """A fixed, safe reason of a failed scan (``jobs.TRANSFORMER_FAILURES``); never map data or addresses."""


@dataclass(frozen=True)
class Building:
    egid: int
    postal_code: str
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


@dataclass(frozen=True)
class Station:
    egid: int
    postal_code: str
    name: str
    match: str


@dataclass(frozen=True)
class Result:
    """The outcome of a successful scan (the statistic of the last success and the rows to store)."""

    postal_codes: tuple
    buildings: int
    with_name: int
    tiles: int
    stations: tuple


# ---------------------------------------------------------------- buildings


def postal_codes():
    """The postal codes of the service area, sorted (``ServicePostalCode``, entered by staff)."""
    return list(ServicePostalCode.objects.order_by("postal_code").values_list("postal_code", flat=True))


def load_buildings(codes):
    """One building per EGID of the postal codes, from the published address generation (with LV95 coordinates).

    A building with several address rows keeps its first row (the position is the same for its entrances).
    """
    generation = Directory.objects.filter(pk=1).values_list("generation", flat=True).first()
    if generation is None or not codes:
        return []
    rows = (
        Address.objects.filter(
            generation=generation, postal_code__in=codes,
            egid__isnull=False, easting__isnull=False, northing__isnull=False,
        )
        .order_by("egid", "postal_code", "pk")
        .values_list("egid", "postal_code", "easting", "northing")
    )
    seen = {}
    for egid, code, east, north in rows:
        seen.setdefault(egid, Building(egid, code, float(east), float(north)))
    return list(seen.values())


def occupied_cells(buildings, origin):
    """Grid cells (column, row) of ``TILE_SIZE`` that contain at least one building (the tiles to request)."""
    ox, oy = origin
    return sorted({(int((b.east - ox) // TILE_SIZE), int((b.north - oy) // TILE_SIZE)) for b in buildings})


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
    found = list(TRAFO_PATTERN.finditer(text))
    if len(found) <= 1:
        return text
    return (found[0] if side == "left" else found[-1]).group(0)


def read_labels(img, dots, reader):
    """Set ``raw_label`` of the dots of one tile from the label line of each dot (in memory only).

    ``reader.read_lines(crops)`` returns one text per crop (a grey ``uint8`` array of one text line on white). A dot
    gets no text when it has no line, when its line reaches the tile edge (a cut label reads as a plausible but wrong
    name, for example a shorter number) or when the line is too high to be one label.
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
        if bottom - top > MAX_LINE_HEIGHT:
            continue
        crops.append(grey[max(top - margin_y, 0):bottom + margin_y, max(left - margin_x, 0):right + margin_x])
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
        import cv2
        import numpy as np

        texts = [""] * len(crops)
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
            for position, index in enumerate(batch):
                characters, last = [], 0
                for choice in best[position]:
                    # CTC: a repeated choice is one character, index 0 is the blank between characters.
                    if choice != 0 and choice != last:
                        characters.append(self._table[choice])
                    last = choice
                texts[index] = "".join(characters)
        return texts


def _is_label_character(character):
    """A character a label of the map can hold: a Latin letter, an ASCII digit or the underscore."""
    if character == "_":
        return True
    if len(character) != 1:
        return False
    return (character.isdigit() and character.isascii()) or (character.isalpha() and ord(character) < 0x180)


def normalise_trafo(raw):
    """Split a raw label into (place name, transformer number), or None."""
    match = TRAFO_PATTERN.search(raw)
    if not match:
        return None
    return match.group(1), match.group(2)


def _is_place_name(prefix):
    """A place name as the map writes it: letters only, the first one a capital."""
    return bool(prefix) and prefix[0].isupper() and CLEAN_NAME.fullmatch(f"{prefix}_TRA0") is not None


def settle_names(dots):
    """Build the clean names from the raw labels (D-118). The raw text is not kept in the name.

    A place name that was read is kept exactly as read: dots of the same number can carry different place names (a
    station at a municipal border), so no place name is taken over from the other dots of a run. Only a label whose
    place name is missing or not a place name (lost or garbled letters) is repaired: it takes the place name of the
    dots of the same number within ``PLACE_REPAIR_RADIUS``, and only when all of them carry the same one. Otherwise it
    stays as read. Only names that match ``CLEAN_NAME`` are kept.
    """
    parsed = [normalise_trafo(dot.raw_label) for dot in dots]
    named = {}  # number -> [(east, north, place name)] of the labels with a place name
    for dot, parts in zip(dots, parsed):
        if parts and _is_place_name(parts[0]):
            named.setdefault(parts[1], []).append((dot.east, dot.north, parts[0]))
    for dot, parts in zip(dots, parsed):
        if not parts:
            dot.name = ""
            continue
        prefix, number = parts
        if not _is_place_name(prefix):
            near = {
                place for east, north, place in named.get(number, ())
                if (east - dot.east) ** 2 + (north - dot.north) ** 2 <= PLACE_REPAIR_RADIUS ** 2
            }
            if len(near) == 1:
                prefix = near.pop()
        candidate = f"{prefix}_TRA{number}" if prefix else f"TRA{number}"
        dot.name = candidate if CLEAN_NAME.fullmatch(candidate) and len(candidate) <= 64 else ""


def _borrow_from_neighbours(dots, spare):
    """Give a dot without a readable label the reading of the same dot in the overlap of a neighbouring tile.

    ``spare`` holds (east, north, raw label) of the dots outside the core of their tile whose label was readable. The
    map server places the labels anew for every tile, so a label cut at one tile edge is often whole in the next tile.
    Still the label of the dot itself (the same dot within ``SAME_DOT_METRES``), never the label of another dot.
    """
    import numpy as np
    from scipy.spatial import cKDTree

    missing = [dot for dot in dots if normalise_trafo(dot.raw_label) is None]
    if not missing or not spare:
        return
    tree = cKDTree(np.array([[east, north] for east, north, _raw in spare]))
    distances, indices = tree.query(np.array([[dot.east, dot.north] for dot in missing]))
    for dot, distance, index in zip(missing, distances, indices):
        if distance <= SAME_DOT_METRES:
            dot.raw_label = spare[int(index)][2]


def scan_tiles(buildings, *, session, reader, sleep, clock, progress=None):
    """Request the tiles that contain the buildings, one at a time, and return (dots, tile count).

    Refused before the first request when the buildings need more than ``MAX_TILES_PER_RUN`` tiles. The pause and the
    time limit are checked here, around every request.
    """
    origin = (min(b.east for b in buildings), min(b.north for b in buildings))
    cells = occupied_cells(buildings, origin)
    if len(cells) > MAX_TILES_PER_RUN:
        raise ScanFailure(jobs.MAP_TOO_MANY_TILES)
    deadline = clock() + MAX_SCAN_SECONDS
    fetch_px = TILE_PX + int(round(2 * TILE_OVERLAP / (TILE_SIZE / TILE_PX)))
    # The buildings of each tile core, per postal code: the progress counts them when their tile is done (D-122).
    per_cell = {}
    for building in buildings:
        cell = (int((building.east - origin[0]) // TILE_SIZE), int((building.north - origin[1]) // TILE_SIZE))
        per_cell.setdefault(cell, Counter())[building.postal_code] += 1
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
        found = []
        for col, row in find_dots(img):
            east, north = _pixel_to_lv95(col, row, box, fetch_px)
            found.append(Dot(east=east, north=north, col=col, row=row))
        if found and reader is not None:
            read_labels(img, found, reader)
        del img  # not kept while the next tile is requested and decoded
        # The dots of this tile's core only: the overlap of the tiles must not count a dot twice.
        for dot in found:
            if x0 <= dot.east < x1 and y0 <= dot.north < y1:
                dots.append(dot)
            elif normalise_trafo(dot.raw_label) is not None:
                spare.append((dot.east, dot.north, dot.raw_label))
        if progress is not None:
            progress.add_buildings(per_cell.get((i, j), {}))
    if clock() > deadline:
        raise ScanFailure(jobs.MAP_TOO_LONG)
    _borrow_from_neighbours(dots, spare)
    settle_names(dots)
    return dots, len(cells)


def _pixel_to_lv95(col, row, box, px):
    xmin, ymin, xmax, ymax = box
    east = xmin + (col + 0.5) * (xmax - xmin) / px
    north = ymax - (row + 0.5) * (ymax - ymin) / px
    return east, north


def match_stations(buildings, dots):
    """Pair every building with a dot: exact within ``EXACT_RADIUS``, nearest within ``FALLBACK_RADIUS``, else none."""
    import numpy as np
    from scipy.spatial import cKDTree

    if not buildings:
        return []
    if not dots:
        return [Station(b.egid, b.postal_code, "", "none") for b in buildings]
    tree = cKDTree(np.array([[d.east, d.north] for d in dots]))
    points = np.array([[b.east, b.north] for b in buildings])
    distances, indices = tree.query(points, distance_upper_bound=FALLBACK_RADIUS)
    stations = []
    for building, distance, index in zip(buildings, distances, indices):
        if not np.isfinite(distance):
            stations.append(Station(building.egid, building.postal_code, "", "none"))
            continue
        dot = dots[int(index)]
        kind = "exact" if float(distance) <= EXACT_RADIUS else "fallback"
        stations.append(Station(building.egid, building.postal_code, dot.name, kind))
    return stations


# ---------------------------------------------------------------- run and store


def run_scan(claim_token, *, progress=None, session=None, reader=None, sleep=time.sleep, clock=time.monotonic):
    """Scan the postal codes, match the buildings and store the result (D-118). Returns the ``Result``.

    Nothing is stored unless every tile was read: a failure raises a ``ScanFailure`` and the stored rows stay as they were.
    ``session``, ``reader``, ``sleep`` and ``clock`` are injected by the tests.
    """
    codes = postal_codes()
    if not codes:
        raise ScanFailure(jobs.SCAN_NO_POSTAL_CODES)
    buildings = load_buildings(codes)
    if not buildings:
        raise ScanFailure(jobs.SCAN_NO_BUILDINGS)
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
        progress.phase("downloading")
        progress.set_buildings_total(Counter(building.postal_code for building in buildings))
    dots, tiles = scan_tiles(
        buildings, session=session or make_session(), reader=reader, sleep=sleep, clock=clock, progress=progress,
    )
    stations = match_stations(buildings, dots)
    if progress is not None:
        progress.phase("publishing")
    result = Result(
        postal_codes=tuple(codes),
        buildings=len(stations),
        with_name=sum(1 for station in stations if station.name),
        tiles=tiles,
        stations=tuple(stations),
    )
    store(result, claim_token, timezone.now())
    return result


def _delete_rows(postal_code, egids):
    """Delete the rows of one postal code and the rows of these EGIDs (a building keeps one row), in short statements."""
    TransformerStation.objects.using(DIRECTORY_ALIAS).filter(postal_code=postal_code).delete()
    for start in range(0, len(egids), IN_CHUNK):
        TransformerStation.objects.using(DIRECTORY_ALIAS).filter(egid__in=egids[start:start + IN_CHUNK]).delete()


def store(result, claim_token, scanned_at):
    """Replace the rows of the scanned postal codes in one transaction, after a complete scan (D-118).

    The claim must still be ours. Rows of other postal codes are not touched, nor the rows of the address generation.
    """
    if not ImportRequest.objects.filter(pk=1, claim_token=claim_token).exists():
        raise ImportFailure("The import lease was lost.")
    with transaction.atomic(using=DIRECTORY_ALIAS):
        for code in result.postal_codes:
            rows = [station for station in result.stations if station.postal_code == code]
            _delete_rows(code, [station.egid for station in rows])
            TransformerStation.objects.using(DIRECTORY_ALIAS).bulk_create(
                [
                    TransformerStation(
                        egid=station.egid, postal_code=station.postal_code, name=station.name,
                        match=station.match, scanned_at=scanned_at,
                    )
                    for station in rows
                ],
                batch_size=BATCH_SIZE,
            )


def station_of(egid):
    """The transformer station of a building ({"name", "match"}), if the building is in the current address generation.

    Read only, two plain queries (no join across the databases). A row whose EGID left the generation is not shown.
    """
    generation = Directory.objects.filter(pk=1).values_list("generation", flat=True).first()
    if generation is None or not Address.objects.filter(generation=generation, egid=egid).exists():
        return None
    return TransformerStation.objects.filter(egid=egid).values("name", "match").first()
