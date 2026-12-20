"""Progress of a running import (D-090): plain counters that the importer sets and the heartbeat of
the runner copies into the ``ImportRequest`` row for the status page. No database access here."""

import zipfile

from django.utils import timezone

# The steps of a run in their order (D-132 amendment 2026-12-19). Address directory and plant register: starting,
# catalogue (address only), downloading (bytes), checking (the rows of the file are counted), clearing (what an interrupted
# run left, rows deleted), importing (rows read), lookup (address only: the centres of the places), publishing (the switch),
# pruning (the generation published before, rows deleted), finishing (statistics and checkpoint of the file). Transformer
# scan: starting, scanning (buildings of the map tiles done), matching, publishing. A key has at most 16 characters
# (``ImportRequest.phase``).
PHASES = (
    "starting", "catalogue", "downloading", "checking", "clearing", "importing", "lookup", "publishing", "pruning",
    "finishing", "scanning", "matching",
)


class Progress:
    """Written by the import thread, read by the heartbeat thread (integers and strings: no lock needed).

    ``check`` (optional, set by the runner) is called at every change of the phase: it raises when the job was taken
    over meanwhile, so an old thread stops before the next expensive step (L-1 of the review of 2026-10-17)."""

    def __init__(self, check=None):
        self.current_phase = "starting"
        self.bytes_done = None
        self.bytes_total = None
        self.rows_done = None
        # Whether a download happened; without it a successful import means "already up to date".
        self.downloaded = False
        self.check = check
        # The time of the last change of any value above: the status shows "last progress N minutes ago" (D-121).
        self.changed_at = None
        # The data rows of the CSV that the run reads, once counted after the download; None when unknown (D-122).
        self.rows_total = None
        # Buildings per municipality: the total (the EGIDs with coordinates) and the done ones (transformer scan, D-122).
        self.buildings_total = {}
        self.buildings_done = {}
        # In-progress figures of the run (D-132): the data date of the file and the rejected and skipped rows so far.
        self.data_date = None
        self.rejected = None
        self.skipped = None
        # The start of the current phase, and the measure of the phases that count something other than bytes or buildings
        # (rows read, rows deleted, places): ``step_done`` of ``step_total`` (None while unknown). Reset with every phase.
        self.phase_started_at = None
        self.step_done = None
        self.step_total = None

    def set_figures(self, *, data_date=None, rejected=None, skipped=None):
        """The in-progress figures the page shows next to the published ones; ``None`` leaves a value as it was."""
        if data_date is not None:
            self.data_date = data_date
        if rejected is not None:
            self.rejected = rejected
        if skipped is not None:
            self.skipped = skipped
        self.changed_at = timezone.now()

    def phase(self, name):
        if self.check is not None:
            self.check()
        self.current_phase = name
        self.step_done = self.step_total = None
        self.phase_started_at = self.changed_at = timezone.now()

    def step(self, done, total=None):
        """The measure of the current phase: ``done`` of ``total`` (``total`` None: unknown). Called per chunk or batch,
        never per row; the heartbeat copies it every few seconds."""
        self.step_done = int(done)
        self.step_total = None if total is None else int(total)
        self.changed_at = timezone.now()

    def download(self, done, total):
        self.bytes_done = done
        self.bytes_total = total
        self.changed_at = timezone.now()

    def rows(self, count):
        self.rows_done = count
        self.changed_at = timezone.now()

    def set_rows_total(self, total):
        """The rows of the CSV, counted once after the download; None when the count is not available."""
        self.rows_total = total
        self.changed_at = timezone.now()

    def set_buildings_total(self, totals):
        self.buildings_total = {str(code): int(count) for code, count in dict(totals).items()}
        self.changed_at = timezone.now()

    def add_buildings(self, counts):
        """Buildings of the tile that is done, per municipality."""
        for code, count in dict(counts).items():
            key = str(code)
            self.buildings_done[key] = self.buildings_done.get(key, 0) + int(count)
        self.changed_at = timezone.now()

    def units(self):
        """What the heartbeat stores in ``ImportRequest.progress_units`` (JSON, read by ``status``): the building counts of
        the transformer scan (``done``, ``total``, per municipality), the start of the phase (``phase_at``, ISO 8601) and
        the measure of the phase (``step``: ``[done, total]``). None when there is nothing to store."""
        units = {}
        if self.buildings_total:
            units["done"] = dict(self.buildings_done)
            units["total"] = dict(self.buildings_total)
        if self.phase_started_at is not None:
            units["phase_at"] = self.phase_started_at.isoformat()
        if self.step_done is not None:
            units["step"] = [self.step_done, self.step_total]
        return units or None


def count_rows(archive, name, limit):
    """The data rows of the member ``name`` of the archive: one bounded pass over its bytes (D-122).

    The header line is not counted. None when the member is missing or unreadable, or has more than ``limit`` rows:
    the caller then shows the rows read without a total."""
    try:
        with zipfile.ZipFile(archive) as zipped, zipped.open(name) as stream:
            lines = 0
            last = b""
            while chunk := stream.read(1024 * 1024):
                lines += chunk.count(b"\n")
                last = chunk[-1:]
                if lines > limit + 2:
                    return None
    except (KeyError, OSError, zipfile.BadZipFile, RuntimeError):
        return None
    if last and last != b"\n":
        lines += 1
    rows = max(lines - 1, 0)
    return rows if rows <= limit else None
