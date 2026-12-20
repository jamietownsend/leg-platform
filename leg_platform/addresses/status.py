"""The status of the data imports for the operator page and its polling endpoint (D-090, D-132).

One function builds everything the page shows (texts already translated), so that the page rendered
by the server and the JSON that the script polls say the same. Nothing here writes.
"""

import math
from datetime import datetime, timedelta
from typing import NamedTuple

from django.conf import settings
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.translation import gettext, ngettext
from django.utils.translation import gettext_lazy as _

from . import jobs, published
from .models import ImportRequest

# The fixed texts of ``importer.ImportFailure`` and of the jobs, in words for the page. A text that is
# not listed (it should not happen) is shown as "unexpected".
REASONS = {
    "Unapproved download URL.": _("The download address is not an approved one."),
    "Official download failed.": _("The official server did not deliver the file. Check that this server can reach data.geo.admin.ch."),
    "Official file not found.": _("The official file was not found on the server."),
    "Unexpected HTTP content encoding.": _("The official server answered in an unexpected format."),
    "Download exceeds the size limit.": _("The official file is larger than allowed."),
    "Download exceeds its resource limit.": _("The download was larger or slower than allowed."),
    "Incomplete download.": _("The download was incomplete. Try again later."),
    "Invalid official catalogue metadata.": _("The catalogue of the official server could not be understood."),
    "CSV exceeds its resource limit.": _("The official file is larger than allowed."),
    "Invalid address field length.": _("The official file contains an address that is too long."),
    "Invalid address field.": _("The official file contains an invalid address."),
    "Expected exactly one CSV member.": _("The official file does not have the expected content."),
    "Unsafe ZIP member.": _("The official file does not have the expected content."),
    "Invalid CSV header.": _("The official file does not have the expected content."),
    "Missing approved CSV columns.": _("The official file does not have the expected content."),
    "Missing EGID column.": _("The official file has no building number (EGID) column. Nothing was changed."),
    "Missing entrance column.": _("The official file has no entrance number (ADR_EDID) column. Nothing was changed."),
    "Missing coordinate column.": _("The official file has no coordinate (ADR_EASTING, ADR_NORTHING) columns. Nothing was changed."),
    "Missing municipality column.": _(
        "The official file has no municipality (COM_NAME, COM_CANTON) columns. Nothing was changed."
    ),
    "Invalid CSV row count or width.": _("The official file does not have the expected content."),
    "Invalid postal label.": _("The official file contains an invalid postal code."),
    "Empty directory.": _("The official file contains no addresses."),
    "Invalid official archive format.": _("The official file could not be read."),
    "Another import is running.": _("Another import is running."),
    "The import lease was lost.": _("The import was taken over by another process."),
    "The free disk space could not be checked.": _("The free disk space could not be checked."),
    "Not enough free disk space for an import.": _("There is not enough free disk space for the import (at least 3 GB are needed)."),
    "Catalogue data date predates the published directory.": _("The official file is older than the directory in use. Nothing was changed."),
    "A repair was tried recently and did not succeed.": _("A repair was tried a short time ago and did not succeed. Try again in a few hours."),
    "Official archive checksum mismatch.": _("The downloaded file does not match its checksum and was discarded."),
    "Unexpected HTTP content type.": _("The official server answered in an unexpected format."),
    # The plant register (D-117); the texts are the constants of ``plants``.
    "The plant register file has an unexpected format.": _("The plant register file has an unexpected format."),
    "The plant register file is larger than allowed.": _("The plant register file is larger than allowed."),
    "The number of plants changed too much. Nothing was changed.": _(
        "The number of plants changed too much. Nothing was changed."
    ),
    "The plant register contains no plants.": _("The plant register contains no plants."),
    jobs.MAP_UNREACHABLE: _("The map server could not be reached. Try again later."),
    jobs.MAP_ANSWER: _("The map server did not answer as expected."),
    jobs.MAP_TOO_LONG: _("The scan took longer than allowed."),
    jobs.MAP_TOO_MANY_TILES: _("The municipalities cover too large an area for one scan. Choose fewer municipalities."),
    jobs.MAP_UNREADABLE: _("The map could not be read."),
    jobs.SCAN_NO_MUNICIPALITIES: _(
        "No municipality is chosen for the scan. Choose the municipalities of the service area in the administration."
    ),
    jobs.SCAN_NO_DIRECTORY: _(
        "The address directory has not been imported yet. Import it first, then start the transformer station scan again."
    ),
    jobs.SCAN_NO_BUILDINGS: _("No buildings with a position were found for the municipalities."),
    jobs.SCAN_AREA_MISMATCH: _(
        "The buildings of a chosen municipality do not lie inside its boundary. The scan was not run and nothing was changed."
    ),
    jobs.SCAN_NO_LABEL_FORM: _(
        "The labels of a chosen municipality could not be read for certain. Nothing was changed."
    ),
    jobs.SCAN_NAMES_DROPPED: _(
        "Far fewer buildings than before got a transformer station. Nothing was changed."
    ),
    jobs.SCAN_NO_MUNICIPALITY_DATA: _(
        "The address directory holds no municipalities yet. Import the address directory, then run the scan again."
    ),
    jobs.SCAN_MUNICIPALITY_UNKNOWN: _(
        "A chosen municipality is no longer in the address directory. Check the municipalities of the service area."
    ),
    jobs.BOUNDARY_UNREACHABLE: _("The service for the municipality boundaries could not be reached. Try again later."),
    jobs.BOUNDARY_ANSWER: _("The service for the municipality boundaries did not answer as expected."),
    jobs.BOUNDARY_MISSING: _(
        "No current boundary is available for a chosen municipality. Check the municipalities of the service area."
    ),
    jobs.SCAN_READER_MISSING: _("The map reader is not installed on this server."),
    "The plant register could not be downloaded or read.": _(
        "The plant register could not be downloaded or read. Check the network connection and try again."
    ),
    "The official directory could not be imported.": _("The official directory could not be downloaded or read. Check the network connection and try again."),
    jobs.UNEXPECTED_FAILURE: _("The import failed unexpectedly. Details in the import log."),
    jobs.INTERRUPTED: _("The import was interrupted because the application stopped or restarted. Request it again."),
    jobs.LEASE_EXPIRED: _(
        "The import was interrupted because the import service stopped responding or was restarted. Request it again."
    ),
    jobs.STOPPED: _("The import was interrupted because the import service was stopped. It runs again when the service starts."),
}

# Shown when imports wait and no import worker looks at the queue (``jobs.worker_is_missing``, D-133).
WORKER_MISSING = _("The import service is not running. Waiting imports start with the next run of the scheduled tasks.")

# The steps of a run in words (``progress.PHASES``, D-132 amendment 2026-12-19); also the column "Step" of the import log.
PHASES = {
    "starting": _("Starting"),
    "catalogue": _("Checking the official catalogue"),
    "downloading": _("Downloading the official file"),
    "checking": _("Checking the downloaded file"),
    "clearing": _("Deleting the data of an interrupted run"),
    "importing": _("Importing the addresses"),
    "lookup": _("Completing the lookup tables"),
    "publishing": _("Publishing the new directory"),
    "pruning": _("Deleting the previous data"),
    "finishing": _("Finishing up"),
    "scanning": _("Reading the map tiles"),
    "matching": _("Matching the buildings to the stations"),
}
# Where a source says a step in its own words (the default above is the one of the address directory).
SOURCE_PHASES = {
    (ImportRequest.Source.PLANT, "importing"): _("Importing the plants"),
    (ImportRequest.Source.PLANT, "publishing"): _("Publishing the new plant register"),
    # The key of the map tiles before 2026-12-19: old rows of the import log still carry it.
    (ImportRequest.Source.TRANSFORMER, "downloading"): _("Reading the map tiles"),
    (ImportRequest.Source.TRANSFORMER, "publishing"): _("Saving the transformer stations"),
}


def phase_label(source, phase):
    """The words for the step ``phase`` of a run of ``source``; "" for an unknown key."""
    label = SOURCE_PHASES.get((source, phase)) or PHASES.get(phase)
    return str(label) if label else ""


def reason_text(message):
    """The words for a stored failure text; "" for none."""
    if not message:
        return ""
    return str(REASONS.get(message, REASONS[jobs.UNEXPECTED_FAILURE]))


def _when(value):
    """A date and time in the numeric form of the design language (DESIGN section 8): 17.10.2026 02:44."""
    return date_format(timezone.localtime(value), "d.m.Y H:i") if value else ""


def _day(value):
    """A date in the numeric form of the design language (DESIGN section 8): 17.10.2026."""
    return date_format(value, "d.m.Y") if value else ""


# The hint that a source may be stale (owner decision, D-117): its file has not changed for more than this many days. A hint
# only; it changes no import outcome and writes no security event.
STALE_CONTENT_DAYS = 30


def content_warning(changed_on, today=None):
    """The hint for a source whose file has not changed for more than ``STALE_CONTENT_DAYS`` days, with the day of the last
    change in the Swiss form; "" when there is no hint (never imported, or changed within the limit)."""
    if changed_on is None:
        return ""
    today = today or timezone.localdate()
    if (today - changed_on).days <= STALE_CONTENT_DAYS:
        return ""
    return gettext("The file has not changed since %(date)s. Check whether the source is still updated.") % {
        "date": _day(changed_on),
    }


def count_text(value):
    """A count with the Swiss thousands separator, a typographic apostrophe: 341’981 (DESIGN section 8)."""
    return f"{value:,}".replace(",", "’")


def megabytes_text(size):
    """A size in megabytes, one decimal, the Swiss thousands separator: 1’269.9 (DESIGN section 8)."""
    if size is None:
        return ""
    return f"{size / (1024 * 1024):,.1f}".replace(",", "’")


def effective_state(job, now=None):
    """The state the person should see: a "running" job without a sign of life is "interrupted"."""
    if job is None:
        return "idle"
    now = now or timezone.now()
    if job.state == ImportRequest.State.RUNNING and not jobs.is_alive(job, now):
        return "interrupted"
    return str(job.state)


def next_automatic_text(job):
    """One sentence about the automatic refresh (design review 4): when the next one is due."""
    if not settings.ADDRESS_IMPORT_AUTOMATIC:
        return gettext(
            "The automatic refresh is turned off on this server. The directory is only updated when you "
            "request it here or when the operator starts the import on the server."
        )
    if job is not None and job.update_flag_set_at is not None:
        return gettext("An address could not be found: the directory is updated at the next daily run.")
    interval = jobs.EMPTY_DIRECTORY_INTERVAL if jobs.directory_is_empty() else jobs.AUTOMATIC_INTERVAL
    last = job.last_automatic_attempt_at if job else None
    if last is None:
        return gettext("The first refresh is due now.")
    due = last + interval
    if due <= timezone.now():
        return gettext("The next refresh is due now.")
    return gettext("The next refresh is due after %(date)s.") % {"date": _when(due)}


# A measured step (bytes, rows, places, buildings) whose count has not moved for this long is shown as stalled (D-121).
# Every step has a longer time-out (download and scan), so the warning comes before the time-out.
STALL_AFTER = timedelta(minutes=10)
# A step that counts nothing (checking the file, the switch, the statistics of the file, the matching of the scan) is
# alive while the heartbeat is fresh (``jobs.is_alive``; a dead job is "Interrupted" after 90 s). Only after this long in
# one such step does the page warn (D-132 amendment 2026-12-19).
UNMEASURED_STALL_AFTER = timedelta(minutes=60)
# The remaining time of a step is only estimated after this much of the step and this share of its count.
ETA_MIN_SECONDS = 30
ETA_MIN_FRACTION = 0.05


class Measure(NamedTuple):
    """The count of the current step: ``done`` of ``total`` (``total`` None: unknown) and its words."""

    done: int
    total: int | None
    text: str


# The steps that count something (bytes, rows, places, buildings), per source. Such a step falls under ``STALL_AFTER``
# also before its first count (a download whose first bytes do not come, a deletion whose first batch does not end).
COUNTING_PHASES = {
    ImportRequest.Source.ADDRESS: frozenset({"downloading", "clearing", "importing", "lookup", "pruning"}),
    ImportRequest.Source.PLANT: frozenset({"downloading", "clearing", "importing", "pruning"}),
    # "downloading": the key of the map tiles before 2026-12-19.
    ImportRequest.Source.TRANSFORMER: frozenset({"scanning", "downloading"}),
}

# The words of the count of a step: with a known total and without one.
STEP_TEXTS = {
    "importing": (_("%(done)s of %(total)s rows read"), _("%(done)s rows read")),
    "clearing": (_("%(done)s of %(total)s rows deleted"), _("%(done)s rows deleted")),
    "pruning": (_("%(done)s of %(total)s rows deleted"), _("%(done)s rows deleted")),
    "lookup": (_("%(done)s of %(total)s places"), _("%(done)s places")),
}


def _building_totals(job):
    units = job.progress_units or {}
    done = sum(int(value) for value in (units.get("done") or {}).values())
    total = sum(int(value) for value in (units.get("total") or {}).values())
    return done, total


def _count_text(texts, done, total, number=count_text):
    with_total, alone = texts
    if total:
        return str(with_total) % {"done": number(done), "total": number(total)}
    return str(alone) % {"done": number(done)}


def measure_of(job):
    """The count of the step that ``job`` is in, or None when the step counts nothing (or nothing yet)."""
    phase = job.phase
    if job.source == ImportRequest.Source.TRANSFORMER and phase in ("scanning", "downloading"):
        done, total = _building_totals(job)
        if not total:
            return None
        return Measure(done, total, gettext("%(done)s of %(total)s buildings") % {
            "done": count_text(done), "total": count_text(total),
        })
    if phase == "downloading":
        if job.bytes_done is None:
            return None
        texts = (_("%(done)s of %(total)s MB"), _("%(done)s MB"))
        return Measure(job.bytes_done, job.bytes_total, _count_text(
            texts, job.bytes_done, job.bytes_total, megabytes_text,
        ))
    step = (job.progress_units or {}).get("step")
    if phase not in STEP_TEXTS or not isinstance(step, list) or len(step) != 2 or step[0] is None:
        return None
    done, total = int(step[0]), None if step[1] is None else int(step[1])
    return Measure(done, total, _count_text(STEP_TEXTS[phase], done, total))


def percent_of(measure):
    """The percent of the step, 0 to 100, or None when its total is unknown. It covers the step, not the whole run: the
    steps differ too much in length from server to server to be weighted honestly (2026-12-01)."""
    if measure is None or not measure.total:
        return None
    return max(0, min(100, int(100 * measure.done / measure.total)))


def phase_started(job):
    """When the current step began (``progress.Progress.units``); the last progress or the start of the run for a row
    without it."""
    value = (job.progress_units or {}).get("phase_at")
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            pass
    return job.progress_at or job.started_at


def remaining_seconds(measure, started, measured_at, now):
    """The seconds left in the current step, or None while they cannot be told.

    Linear in the count of the step, as of the time of the last count (``measured_at``): the time since that count is
    subtracted, so the estimate does not grow between two counts. None without a total, before ``ETA_MIN_SECONDS`` of
    the step or ``ETA_MIN_FRACTION`` of its count, and at the end of the count."""
    if measure is None or not measure.total or started is None or measured_at is None:
        return None
    if measure.done <= 0 or measure.done >= measure.total or measure.done / measure.total < ETA_MIN_FRACTION:
        return None
    spent = (measured_at - started).total_seconds()
    if spent < ETA_MIN_SECONDS:
        return None
    left = spent * (measure.total - measure.done) / measure.done - (now - measured_at).total_seconds()
    return max(0, int(left))


def remaining_text(seconds):
    """The remaining time of a step in whole minutes (rounded up); "" when unknown."""
    if seconds is None:
        return ""
    if seconds < 60:
        return gettext("Less than a minute left in this step.")
    minutes = math.ceil(seconds / 60)
    return ngettext(
        "About %(minutes)s minute left in this step.", "About %(minutes)s minutes left in this step.", minutes,
    ) % {"minutes": minutes}


def _minutes(delta):
    return max(0, int(delta.total_seconds() // 60))


def progress_lines(job, source, now):
    """The progress of a running job of ``source`` (D-121, D-122, D-132 amendment 2026-12-19): the step in words, its
    count and percent, the remaining time of the step, how long a step without a count has run, and the stall warning.

    The caller passes a job that is alive (``jobs.is_alive``); a job without a heartbeat is "Interrupted" instead. A
    step that counts (``COUNTING_PHASES``) warns after ``STALL_AFTER`` without a change of its count, also before its
    first count (then from the start of the step); a step that never counts only after ``UNMEASURED_STALL_AFTER`` in the
    step, because the heartbeat shows that it works."""
    result = {
        "phase": "", "percent": None, "measure": "", "remaining_seconds": None, "remaining": "", "activity": "",
        "stall": "",
    }
    if job is None or job.state != ImportRequest.State.RUNNING or job.source != source:
        return result
    measure = measure_of(job)
    started = phase_started(job)
    seconds = remaining_seconds(measure, started, job.progress_at, now)
    result.update({
        "phase": phase_label(source, job.phase),
        "percent": percent_of(measure),
        "measure": measure.text if measure else "",
        "remaining_seconds": seconds,
        "remaining": remaining_text(seconds),
    })
    counting = measure is not None or job.phase in COUNTING_PHASES.get(source, ())
    if counting:
        # The last change of the count; before the first count ``progress_at`` is the start of the step (``phase``).
        last = job.progress_at or started
        if last is not None and now - last > STALL_AFTER:
            result["stall"] = gettext("No movement for %(minutes)s minutes.") % {"minutes": _minutes(now - last)}
            return result
        if measure is not None:
            return result
    if started is None:
        return result
    minutes = _minutes(now - started)
    if not counting and now - started > UNMEASURED_STALL_AFTER:
        result["stall"] = gettext(
            "This step has been running for %(minutes)s minutes. If it does not end, check the import service."
        ) % {"minutes": minutes}
    elif minutes >= 1:
        result["activity"] = ngettext(
            "This step has been running for %(minutes)s minute.",
            "This step has been running for %(minutes)s minutes.", minutes,
        ) % {"minutes": minutes}
    return result


def _current_job():
    return ImportRequest.objects.filter(pk=1).first()


SOURCE_ORDER = (ImportRequest.Source.ADDRESS, ImportRequest.Source.PLANT, ImportRequest.Source.TRANSFORMER)

# The names of the sources on the page (D-132): plain, no provider names.
SOURCE_NAMES = {
    ImportRequest.Source.ADDRESS: _("Address directory"),
    ImportRequest.Source.PLANT: _("PV plants"),
    ImportRequest.Source.TRANSFORMER: _("Transformer stations"),
}
STATE_LABELS = {
    "idle": _("Not run yet"),
    "queued": _("Waiting"),
    "running": _("Running"),
    "succeeded": _("Up to date"),
    "failed": _("Failed"),
    "interrupted": _("Interrupted"),
}
# A status is a dot plus a word (DESIGN section 3.5).
STATE_TONES = {
    "idle": "muted", "queued": "muted", "running": "warn", "succeeded": "ok", "failed": "bad", "interrupted": "bad",
}


def _result_of(job, source):
    """The last finished run of ``source``: ``(state, finished_at, error)``; the state is "" when it never ran."""
    if source == ImportRequest.Source.PLANT:
        return job.last_plant_state, job.last_plant_finished_at, job.last_plant_error
    if source == ImportRequest.Source.TRANSFORMER:
        return job.last_transformer_state, job.last_transformer_finished_at, job.last_transformer_error
    return job.last_address_state, job.last_address_finished_at, job.last_address_error


def _figure(key, label, published, pending=None):
    """One line of the detail table. ``published`` is never empty (a dash when nothing was ever published)."""
    return {"key": key, "label": str(label), "published": published or "–", "pending": pending}


def _published_figures(source, job, running, now):
    """The figures of the published data of ``source`` and, while it runs, the in-progress ones (D-132).

    ``running``: the job of this source is running now (the in-progress column is shown). Returns
    ``(figures, key text, content warning)``."""
    pending_rows = count_text(job.rows_done) if running and job.rows_done is not None else "–"
    pending_date = _day(job.pending_data_date) if running and job.pending_data_date else "–"
    if source == ImportRequest.Source.TRANSFORMER:
        has_stats = job is not None and job.last_transformer_buildings is not None
        buildings = job.last_transformer_buildings if has_stats else 0
        done, _total = _building_totals(job) if running else (0, 0)
        codes_pending = ", ".join(sorted((job.progress_units or {}).get("total") or {})) if running else ""
        figures = [
            _figure("finished_at", _("Last scan"), _when(job.last_transformer_finished_at) if has_stats else ""),
            _figure("municipalities", _("Municipalities"), job.last_transformer_municipalities if has_stats else "",
                    (codes_pending or "–") if running else None),
            _figure("rows", _("Buildings"), count_text(buildings) if has_stats else "",
                    count_text(done) if running and done else ("–" if running else None)),
            # Only known after the stations are matched at the end of the scan.
            _figure("with_name", _("With a transformer station"),
                    count_text(job.last_transformer_with_name or 0) if has_stats else "", "–" if running else None),
        ]
        return figures, count_text(buildings) + " " + gettext("buildings") if has_stats else "", ""
    snapshot = published.get(source)
    plant = source == ImportRequest.Source.PLANT
    data_date = _day(snapshot.data_date) if snapshot and snapshot.data_date else ""
    stored = bool(snapshot and snapshot.imported_at)
    figures = [
        _figure("data_date", _("Data date"), data_date, pending_date if running else None),
        _figure("imported_at", _("Imported at"), _when(snapshot.imported_at) if stored else "", "–" if running else None),
        _figure("rows", _("Plants") if plant else _("Addresses"), count_text(snapshot.rows) if stored else "",
                pending_rows if running else None),
    ]
    if plant:
        figures.append(_figure(
            "rejected", _("Rejected rows"),
            count_text(snapshot.rejected) if stored and snapshot.rejected is not None else "",
            count_text(job.pending_rejected) if running and job.pending_rejected is not None else ("–" if running else None),
        ))
        figures.append(_figure(
            "skipped", _("Rows without a building"),
            count_text(snapshot.skipped) if stored and snapshot.skipped is not None else "",
            count_text(job.pending_skipped) if running and job.pending_skipped is not None else ("–" if running else None),
        ))
    warning = ""
    if stored:
        warning = content_warning(snapshot.content_changed_at)
        if not warning and not plant and snapshot.data_date and snapshot.data_date < timezone.localdate() - timedelta(days=92):
            warning = gettext("The address directory is more than 92 days old.")
    key_text = ""
    if stored:
        key_text = count_text(snapshot.rows) + " " + (gettext("plants") if plant else gettext("addresses"))
    return figures, key_text, warning


def _source_status(source, job, now, waiting):
    """One row of the page: state, progress, last run and the figures of one source."""
    held = job.source == source and job.state == ImportRequest.State.RUNNING
    state = effective_state(job, now) if held else ""
    if state not in ("running", "interrupted"):
        state = ""
    position = None
    last_state, finished, error_text = _result_of(job, source)
    if not state and source in waiting:
        state, position = "queued", waiting.index(source) + 1
    if not state:
        state = {"succeeded": "succeeded", "failed": "failed"}.get(last_state, "idle")
    running = state == "running"
    lines = progress_lines(job, source, now) if running else progress_lines(None, source, now)
    if state == "interrupted":
        error = reason_text(jobs.LEASE_EXPIRED)
        finished = job.finished_at or job.heartbeat_at
    elif state == "failed":
        error = reason_text(error_text) or reason_text(jobs.UNEXPECTED_FAILURE)
    elif state == "queued" and last_state == "failed" and error_text in jobs.INTERRUPTIONS:
        # A run that the stopped import service left behind waits at the front of the queue: say why it runs again (D-133).
        error = reason_text(error_text)
    else:
        error = ""
    figures, key_text, warning = _published_figures(source, job, running, now)
    return {
        "key": str(source),
        "name": str(SOURCE_NAMES[source]),
        "state": state,
        "state_label": str(STATE_LABELS[state]),
        "tone": STATE_TONES[state],
        "position": position,
        "started_at": job.started_at.isoformat() if running and job.started_at else "",
        **lines,
        "error": error,
        "last_run": _when(finished) if finished else "",
        "key_figures": key_text,
        "warning": warning,
        "figures": figures,
        "pending": running,
        "busy": state in ("queued", "running"),
    }


def build():
    """Everything the page and the polling endpoint show, as plain values (texts translated): one entry per source, the
    queue and the state of the whole page (D-132). Nothing here writes."""
    job = ImportRequest.objects.filter(pk=1).first() or ImportRequest(pk=1)
    now = timezone.now()
    waiting = jobs.queued_sources()
    sources = [_source_status(source, job, now, waiting) for source in SOURCE_ORDER]
    running = [row for row in sources if row["state"] == "running"]
    queued = [row for row in sources if row["state"] == "queued"]
    summary = ""
    if running or queued:
        summary = gettext("%(running)s running, %(waiting)s waiting") % {
            "running": len(running), "waiting": len(queued),
        }
    return {
        "active": bool(running or queued),
        "all_busy": all(row["busy"] for row in sources),
        "worker_notice": str(WORKER_MISSING) if jobs.worker_is_missing(job, now) else "",
        "summary": summary,
        "sources": sources,
        "automatic_text": next_automatic_text(job),
        "server_time": _when(now),
    }
