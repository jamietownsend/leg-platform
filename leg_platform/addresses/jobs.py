"""Queue and claim of the address directory import (D-075, D-090).

The one ``ImportRequest`` row is the claim: only the holder of ``claim_token`` runs the import, in
the import worker (``process_import_queue``, ``worker``) or in the scheduled tasks (``schedule``). The web
process never runs an import (D-133): it only queues and shows the status. Several processes share the
claim through the row lock. This module never imports the importer at the top (web requests reach it).
"""

import logging
import threading
import uuid
from datetime import timedelta
from typing import NamedTuple

from django.conf import settings
from django.db import DatabaseError, connections, transaction
from django.db.models import F
from django.utils import timezone

from leg_platform.accounts import security_log
from leg_platform.accounts.models import SecurityEvent

from .models import Directory, HousekeepingStatus, ImportLogEntry, ImportQueueEntry, ImportRequest
from .published import refresh as refresh_published
from .storage import DIRECTORY_ALIAS, reset_marker

logger = logging.getLogger(__name__)
# Set by the import worker while a job runs (D-133): its stop signal interrupts the run only then. ``execute`` clears it
# before the outcome is recorded, so that the bookkeeping is never cut.
interruptible = threading.Event()
AUTOMATIC_INTERVAL = timedelta(days=90)
# While the directory is missing or empty (new instance, restore), the automatic attempt is due after this time.
EMPTY_DIRECTORY_INTERVAL = timedelta(hours=24)
# A RUNNING job older than this is taken over (D-076, hard-killed worker). Keep equal to
# ``importer.IMPORT_LEASE`` (a test checks); this module must not import the importer.
RUNNING_JOB_LEASE = timedelta(hours=6)
# A RUNNING job writes a heartbeat every few seconds (``runner.Heartbeat``); without one for this long its
# process is gone and the job is taken over (D-090).
HEARTBEAT_STALE_AFTER = timedelta(seconds=90)
# The import worker notes every look at the queue (``mark_worker_seen``); without a note for this long the page says that no
# worker runs (D-133). The worker looks every few seconds, so this leaves room for a slow database.
WORKER_STALE_AFTER = timedelta(seconds=60)
# Shown when the importer raised something it did not describe (nothing of the exception is stored).
UNEXPECTED_FAILURE = "The import failed unexpectedly."
# The old text of an interrupted run (D-090): kept for rows that were stored with it.
INTERRUPTED = "The import was interrupted because the application stopped or restarted."
# Why a run was interrupted (D-133), stored in ``last_*_error`` and the import log: the import service was stopped
# (the run is queued again), or the holder gave no sign of life until the heartbeat or lease ran out.
STOPPED = "The import was interrupted because the import service was stopped. It runs again when the service starts."
LEASE_EXPIRED = "The import was interrupted because the import service stopped responding or was restarted. Request it again."
INTERRUPTIONS = frozenset({INTERRUPTED, STOPPED, LEASE_EXPIRED})
# The only failure texts that are stored, logged and shown: the fixed sentences of ``importer.ImportFailure``
# (a test compares them with the importer). Any other text counts as unexpected, so that no upstream data
# can reach the page, the log or the security log through a message.
SAFE_FAILURES = frozenset({
    "Unapproved download URL.", "Official download failed.", "Official file not found.",
    "Unexpected HTTP content encoding.",
    "Download exceeds the size limit.", "Download exceeds its resource limit.", "Incomplete download.",
    "Invalid official catalogue metadata.", "CSV exceeds its resource limit.",
    "Invalid address field length.", "Invalid address field.", "Expected exactly one CSV member.",
    "Unsafe ZIP member.", "Invalid CSV header.", "Missing approved CSV columns.", "Missing EGID column.",
    "Missing entrance column.", "Missing coordinate column.", "Missing municipality column.",
    "Invalid CSV row count or width.", "Invalid postal label.", "Empty directory.",
    "Invalid official archive format.", "Another import is running.", "The import lease was lost.",
    "The free disk space could not be checked.", "Not enough free disk space for an import.",
    "Catalogue data date predates the published directory.",
    "A repair was tried recently and did not succeed.", "Official archive checksum mismatch.",
    "The official directory could not be imported.", "Unexpected HTTP content type.",
})
# The official file lacks a required column: the same file fails again, so the daily run waits a week (``schedule``).
COLUMN_FAILURES = frozenset({
    "Missing EGID column.", "Missing entrance column.", "Missing coordinate column.", "Missing municipality column.",
})
# The fixed texts of the plant register import (``plants``, D-117): stored, logged and shown like SAFE_FAILURES.
PLANT_FAILURES = frozenset({
    "The plant register file has an unexpected format.", "The plant register file is larger than allowed.",
    "The number of plants changed too much. Nothing was changed.", "The plant register contains no plants.",
    "The plant register could not be downloaded or read.",
})


# The fixed texts of the transformer station scan (``transformers``, D-118), stored, logged and shown like SAFE_FAILURES.
MAP_UNREACHABLE = "The map server could not be reached."
MAP_ANSWER = "The map server did not answer as expected."
MAP_TOO_LONG = "The transformer scan takes too long."
MAP_TOO_MANY_TILES = "Too many map tiles for one run."
MAP_UNREADABLE = "The map could not be read."
SCAN_NO_MUNICIPALITIES = "No municipality is chosen for the transformer scan."
SCAN_NO_DIRECTORY = "The address directory has not been imported yet."
SCAN_NO_BUILDINGS = "No buildings with coordinates for the municipalities."
SCAN_AREA_MISMATCH = "The buildings of a municipality do not lie inside its boundary. Nothing was changed."
SCAN_NO_LABEL_FORM = "The labels of a municipality could not be read for certain. Nothing was changed."
SCAN_NAMES_DROPPED = "The number of buildings with a transformer station dropped too much. Nothing was changed."
SCAN_NO_MUNICIPALITY_DATA = "The address directory holds no municipalities."
SCAN_MUNICIPALITY_UNKNOWN = "A chosen municipality is not in the address directory."
BOUNDARY_UNREACHABLE = "The municipality boundary service could not be reached."
BOUNDARY_ANSWER = "The municipality boundary service did not answer as expected."
BOUNDARY_MISSING = "No current boundary was found for a chosen municipality."
SCAN_READER_MISSING = "The map reader is not installed on this server."
TRANSFORMER_FAILURES = frozenset({
    MAP_UNREACHABLE, MAP_ANSWER, MAP_TOO_LONG, MAP_TOO_MANY_TILES, MAP_UNREADABLE,
    SCAN_NO_MUNICIPALITIES, SCAN_NO_DIRECTORY, SCAN_NO_BUILDINGS, SCAN_NO_MUNICIPALITY_DATA, SCAN_MUNICIPALITY_UNKNOWN,
    SCAN_AREA_MISMATCH, SCAN_NO_LABEL_FORM, SCAN_NAMES_DROPPED,
    BOUNDARY_UNREACHABLE, BOUNDARY_ANSWER, BOUNDARY_MISSING, SCAN_READER_MISSING,
})


def _plant_result(state, finished, error=""):
    """The fields of the last plant run (D-117, ``ImportRequest.last_plant_*``): set when a plant run ends."""
    return {"last_plant_state": state, "last_plant_finished_at": finished, "last_plant_error": error}


def _transformer_result(state, finished, error=""):
    """The fields of the last transformer scan (D-118, ``ImportRequest.last_transformer_*``): set when a scan ends."""
    return {"last_transformer_state": state, "last_transformer_finished_at": finished, "last_transformer_error": error}


def _address_result(state, finished, error=""):
    """The fields of the last address directory run (D-132, ``ImportRequest.last_address_*``)."""
    return {"last_address_state": state, "last_address_finished_at": finished, "last_address_error": error}


def source_result(source, state, finished, error=""):
    """The result fields of ``source`` for one run that ends now (the shared fields hold the job that ran last)."""
    if source == ImportRequest.Source.PLANT:
        return _plant_result(state, finished, error)
    if source == ImportRequest.Source.TRANSFORMER:
        return _transformer_result(state, finished, error)
    return _address_result(state, finished, error)


def directory_is_empty():
    """True when there is no published directory: no row, no addresses, or a file that cannot be read."""
    try:
        return not Directory.objects.filter(pk=1, row_count__gt=0).exists()
    except DatabaseError:
        return True


def _is_running(job, now):
    """A job that runs and is alive: a fresh heartbeat, or (a worker writes none) a lease that has not expired.

    A running job without a start time is expired.
    """
    if job.state != ImportRequest.State.RUNNING or job.started_at is None:
        return False
    if job.heartbeat_at is not None:
        return now < job.heartbeat_at + HEARTBEAT_STALE_AFTER
    return now < job.started_at + RUNNING_JOB_LEASE


def is_alive(job, now=None):
    """Whether ``job`` is running and alive (for the status page)."""
    return _is_running(job, now or timezone.now())


def mark_worker_seen():
    """The import worker notes that it is alive (D-133); a database that does not answer is not a reason to stop."""
    try:
        ImportRequest.objects.get_or_create(pk=1)
        ImportRequest.objects.filter(pk=1).update(worker_seen_at=timezone.now())
    except DatabaseError:
        logger.warning("The import worker could not note that it is running.")


def worker_is_alive(job, now=None):
    """True when the import worker looked at the queue lately (D-133): a job put into the queue now is taken within seconds.
    A worker busy with a long job writes no such sign meanwhile; the caller then finds that job running."""
    now = now or timezone.now()
    return job.worker_seen_at is not None and now < job.worker_seen_at + WORKER_STALE_AFTER


def worker_is_missing(job, now=None):
    """True when imports wait and nobody takes them: no live job, and the worker has not looked at the queue lately.

    The scheduled tasks work the queue off as a fallback (``schedule.run_queue``), so a waiting import still runs at their
    next tick; the page says so."""
    now = now or timezone.now()
    if not queued_sources() or _is_running(job, now):
        return False
    return job.worker_seen_at is None or now >= job.worker_seen_at + WORKER_STALE_AFTER


def set_update_flag():
    """Note that an address was found neither in the directory nor at swisstopo (the update flag, KONZEPT 3a).

    Set at most once: a flag that is set keeps its time, so many failed searches change nothing. The flag holds
    no address. True if this call set it.
    """
    ImportRequest.objects.get_or_create(pk=1)
    newly_set = bool(
        ImportRequest.objects.filter(pk=1, update_flag_set_at__isnull=True).update(update_flag_set_at=timezone.now())
    )
    if newly_set:
        logger.info("An address was not found; the update flag of the address directory is set.")
    return newly_set


def request_import():
    """Coalesce pending/running clicks; completed manual imports may retry."""
    now = timezone.now()
    with transaction.atomic():
        ImportRequest.objects.get_or_create(pk=1)
        job = ImportRequest.objects.select_for_update().get(pk=1)
        if job.state == ImportRequest.State.QUEUED or _is_running(job, now):
            return False
        if job.state == ImportRequest.State.RUNNING:
            # Dead (stale heartbeat or expired lease): the heartbeat stays as the mark for ``claim``, which frees the lease.
            logger.warning("An address directory import job exceeded its lease and was replaced by a new request.")
        job.state = ImportRequest.State.QUEUED
        job.source = ImportRequest.Source.ADDRESS
        job.is_automatic = False
        job.requested_at = now
        job.started_at = None
        job.finished_at = None
        job.last_error = ""
        job.phase = ""
        job.save()
        return True


QUEUE_SOURCES = (ImportRequest.Source.ADDRESS, ImportRequest.Source.PLANT, ImportRequest.Source.TRANSFORMER)


def enqueue(sources, *, in_order=False, automatic=False):
    """Put the imports of ``sources`` into the durable queue (D-132); returns the sources that were added.

    ``automatic`` (D-153): the daily run hands its due run to the import worker; the entry is claimed as an automatic
    run. An entry that waits already keeps its kind.

    A source that runs now, or waits already (also as the legacy address request), is skipped: one entry per source at
    most. ``in_order`` (the full sync): waiting entries of these sources are put behind the others again in the order
    of ``sources``. Unknown sources raise ``ValueError``. The row lock is the one of the claim, so no claim runs between
    the check and the insert.
    """
    sources = list(dict.fromkeys(sources))
    if not sources or any(source not in QUEUE_SOURCES for source in sources):
        raise ValueError("Unknown import source.")
    now = timezone.now()
    added = []
    with transaction.atomic():
        ImportRequest.objects.get_or_create(pk=1)
        job = ImportRequest.objects.select_for_update().get(pk=1)
        running = job.source if _is_running(job, now) else None
        for source in sources:
            if source == running:
                continue
            if source == ImportRequest.Source.ADDRESS and job.state == ImportRequest.State.QUEUED:
                continue
            if in_order:
                ImportQueueEntry.objects.filter(source=source).delete()
            _entry, created = ImportQueueEntry.objects.get_or_create(
                source=source, defaults={"is_automatic": automatic},
            )
            if created:
                added.append(source)
    return added


def requeue_first(source, *, automatic=False):
    """Put ``source`` at the front of the queue again (D-133): the run that the stopped import service left behind runs
    first when the service starts, before the entries that waited behind it. Same row lock as the claim. ``automatic``:
    the stopped run was the daily run's (D-153); every entry keeps its kind."""
    with transaction.atomic():
        ImportRequest.objects.get_or_create(pk=1)
        ImportRequest.objects.select_for_update().get(pk=1)
        waiting = [
            entry for entry in ImportQueueEntry.objects.order_by("id").values_list("source", "is_automatic")
            if entry[0] != source
        ]
        ImportQueueEntry.objects.all().delete()
        for entry, is_automatic in [(source, automatic), *waiting]:
            ImportQueueEntry.objects.create(source=entry, is_automatic=is_automatic)


def queued_sources():
    """The sources that wait, in the order they will run (the legacy address request first)."""
    waiting = list(ImportQueueEntry.objects.order_by("id").values_list("source", flat=True))
    job = ImportRequest.objects.filter(pk=1).first()
    if job is not None and job.state == ImportRequest.State.QUEUED:
        waiting = [ImportRequest.Source.ADDRESS] + [s for s in waiting if s != ImportRequest.Source.ADDRESS]
    return waiting


class WorkerStopped(BaseException):
    """The import service was asked to stop while a job ran (D-133). A ``BaseException``, so that no ``except Exception`` of
    an importer turns it into a failure of the file: ``execute`` records the interruption and queues the job again."""


class Claim(NamedTuple):
    """The right to run the import: ``manual`` = also repairs, ``took_over`` = a dead job was found, ``source`` = the
    address directory or the plant register (D-117)."""

    token: uuid.UUID
    manual: bool
    took_over: bool
    source: str = ImportRequest.Source.ADDRESS


def claim(*, schedule_automatic=False, scheduled=False, web=False, source=ImportRequest.Source.ADDRESS, queued=False):
    """Claim the job for this process; None if nothing is queued or due, or a live import runs.

    ``queued`` (D-132): take the oldest entry of the durable queue (``ImportQueueEntry``); its source decides what runs.
    The claim is a manual one and leaves the schedule fields alone. A legacy address request (state QUEUED) goes first.

    A queued manual request wins. An expired RUNNING job counts as failed and is not repeated.
    ``web``: the caller writes heartbeats (the import thread of the web process, the daily run of ``schedule``): a
    job without a heartbeat for ``HEARTBEAT_STALE_AFTER`` is dead and can be requested again at once. Without it
    (the worker) the job is taken as alive for its six-hour lease.
    ``scheduled``: the daily run (``schedule``) has decided that an import is due; the 90-day interval of
    ``schedule_automatic`` is not asked again. The claim is an automatic one (no repair).
    ``source`` (D-117): the plant register runs only as the daily run (``scheduled``), never while an address request
    is queued, and it does not touch the address schedule. One claim for both sources (D-090).
    """
    took_over = False
    with transaction.atomic():
        ImportRequest.objects.get_or_create(pk=1)
        job = ImportRequest.objects.select_for_update().get(pk=1)
        now = timezone.now()
        # Setup commits the replacement queue before publishing the rebuilt schema. Never
        # consume that request (or start an automatic run) until its marker is removed.
        # Checking under this row lock also closes the race with setup taking the same lock.
        if reset_marker(connections[DIRECTORY_ALIAS].settings_dict["NAME"]).exists():
            return None
        # A housekeeping run holds its lease under the same row lock (D-119): no import starts until it ends.
        if HousekeepingStatus.lease_active(now):
            return None
        if job.state == ImportRequest.State.RUNNING:
            if _is_running(job, now):
                return None
            logger.warning("The %s import was interrupted and its job was taken over: %s", job.source, LEASE_EXPIRED)
            took_over = True
            job.state = ImportRequest.State.FAILED
            job.finished_at = now
            job.last_error = LEASE_EXPIRED
            result = source_result(job.source, ImportRequest.State.FAILED, now, LEASE_EXPIRED)
            for name, value in result.items():
                setattr(job, name, value)
            # The interrupted run is over: its result is kept apart from the shared fields (D-117, D-132).
            job.save(update_fields=["state", "finished_at", "last_error", *result])
            # The interrupted run is a failure of its source too (D-121).
            _log_failure(job.source, LEASE_EXPIRED, job.phase, now)
        # The queue (D-132): the oldest waiting entry decides the source; a legacy address request (state QUEUED) wins.
        from_queue = False
        if queued and job.state != ImportRequest.State.QUEUED:
            entry = ImportQueueEntry.objects.order_by("id").first()
            if entry is not None:
                source = entry.source
                from_automatic = entry.is_automatic
                from_queue = True
            elif not (schedule_automatic or scheduled):
                return None
        # The plant register and the transformer scan both run only as the scheduled run, never while an address request
        # is queued, and neither touches the address schedule (D-117, D-118).
        separate = source in (ImportRequest.Source.PLANT, ImportRequest.Source.TRANSFORMER)
        if from_queue:
            ImportQueueEntry.objects.filter(source=source).delete()
            # The daily run's entry (D-153) stays an automatic run; every other entry is a manual one.
            job.is_automatic = from_automatic
            job.requested_at = now
        elif separate:
            if job.state == ImportRequest.State.QUEUED or not scheduled:
                return None
            job.is_automatic = True
            job.requested_at = now
        elif job.state != ImportRequest.State.QUEUED:
            if not (schedule_automatic or scheduled):
                return None
            if not scheduled:
                interval = EMPTY_DIRECTORY_INTERVAL if directory_is_empty() else AUTOMATIC_INTERVAL
                if (
                    job.last_automatic_attempt_at is not None
                    and now < job.last_automatic_attempt_at + interval
                ):
                    return None
            job.is_automatic = True
            job.requested_at = now
        else:
            job.is_automatic = False
            # The legacy request is the address entry of the queue (D-132): no second entry for it.
            ImportQueueEntry.objects.filter(source=ImportRequest.Source.ADDRESS).delete()
        # A heartbeat that is still there while no import is alive marks a holder that died (a normal end
        # clears it): the new holder frees its lease on the directory.
        took_over = took_over or job.heartbeat_at is not None
        job.state = ImportRequest.State.RUNNING
        job.started_at = now
        job.finished_at = None
        job.claim_token = uuid.uuid4()
        job.source = source
        job.heartbeat_at = now if web else None
        job.phase = "starting"
        job.bytes_done = job.bytes_total = job.rows_done = None
        job.rows_total = job.progress_units = None
        job.pending_data_date = job.pending_rejected = job.pending_skipped = None
        job.last_error = ""
        if job.is_automatic and not separate:
            # Commit before any download; a failure consumes this attempt.
            job.last_automatic_attempt_at = now
        job.save()
        # A manual request also repairs a damaged directory (D-076).
        return Claim(job.claim_token, not job.is_automatic, took_over, source)


def _kind(claimed):
    return "manual" if claimed.manual else "automatic"


def _log_failure(source, reason, step, now):
    """One row of the import error log (D-121): the source, the step and the fixed reason text only."""
    ImportLogEntry.objects.create(
        source=source, step=step if step.isidentifier() and len(step) <= 20 else "",
        reason=reason[:255], occurred_at=now,
    )


def _clear_failures(source, now, keep_kinds=()):
    """A successful run of the source clears the open rows of that source only (D-121). ``keep_kinds``: rows that
    stay open (the stale event stays until the file changes, D-122)."""
    ImportLogEntry.objects.filter(source=source, cleared_at__isnull=True).exclude(kind__in=keep_kinds).update(
        cleared_at=now,
    )


# The information event of an unchanged file (D-122): level notice, not an error.
UNCHANGED_TEXT = "The downloaded file is unchanged since the last run."

# A checksum mismatch of the address archive (D-154): while a CDN still serves the previous file the published checksum
# is already the new one. Such a failure is retried every hour without the alarm; one that still occurs this long after
# the first is recorded as a failure with its import log entry and security event (the file is refused either way).
CHECKSUM_MISMATCH = "Official archive checksum mismatch."
CHECKSUM_RETRY_INTERVAL = timedelta(hours=1)
CHECKSUM_ALARM_AFTER = timedelta(hours=6)


def checksum_retry_due(job, now):
    """True when the last address run failed on the checksum within the quiet hours and an hour has passed (D-154)."""
    since, last = job.checksum_mismatch_since, job.checksum_mismatch_at
    if since is None or last is None or last - since >= CHECKSUM_ALARM_AFTER:
        return False
    # Only while the last address run itself ended on the checksum: after another failure the daily rule applies again,
    # never a download on every tick (re-check of #66).
    if job.last_address_state != ImportRequest.State.FAILED or job.last_address_error != CHECKSUM_MISMATCH:
        return False
    return now >= last + CHECKSUM_RETRY_INTERVAL


def record_success(claimed, count, *, downloaded=None, transformer=None):
    """Store and log a completed import (the claim must still be ours). ``transformer``: the result of a scan (D-118)."""
    count = count if isinstance(count, int) else None
    plant = claimed.source == ImportRequest.Source.PLANT
    scan = claimed.source == ImportRequest.Source.TRANSFORMER
    fields = {
        "state": ImportRequest.State.SUCCEEDED, "finished_at": timezone.now(), "heartbeat_at": None,
        "phase": "unchanged" if downloaded is False else "", "last_error": "", "rows_done": count,
    }
    fields.update(source_result(claimed.source, ImportRequest.State.SUCCEEDED, fields["finished_at"]))
    if scan:
        fields.update({
            "last_transformer_municipalities": ", ".join(transformer.municipalities)[:255],
            "last_transformer_buildings": transformer.buildings,
            "last_transformer_with_name": transformer.with_name,
        })
    elif not plant:
        fields["columns_missing_at"] = None
    unchanged = downloaded is False and claimed.source == ImportRequest.Source.ADDRESS
    if claimed.source == ImportRequest.Source.ADDRESS:
        # A matching download ends a run of checksum mismatches (D-154).
        fields["checksum_mismatch_since"] = fields["checksum_mismatch_at"] = None
        # Consecutive runs that found the file unchanged (D-122); a changed download starts again at zero.
        previous = ImportRequest.objects.filter(pk=1).values_list("unchanged_runs", flat=True).first() or 0
        fields["unchanged_runs"] = previous + 1 if unchanged else 0
    finished = ImportRequest.objects.filter(pk=1, claim_token=claimed.token).update(**fields)
    if not finished:
        logger.warning("An import finished, but its job was taken over meanwhile.")
        return
    # The stale event stays open until the file changes again (D-122): an unchanged run does not clear it.
    _clear_failures(claimed.source, fields["finished_at"], keep_kinds=("stale",) if unchanged else ())
    if not scan:
        refresh_published(claimed.source)
    if unchanged:
        ImportLogEntry.objects.create(
            source=claimed.source, kind="unchanged", step="", reason=UNCHANGED_TEXT, count=fields["unchanged_runs"],
            occurred_at=fields["finished_at"],
        )
    if scan:
        logger.info("Transformer station scan completed (%s): %s buildings.", _kind(claimed), transformer.buildings)
        with transaction.atomic():
            security_log.record(
                SecurityEvent.Event.TRANSFORMER_SCAN_SUCCEEDED,
                detail=f"{_kind(claimed)}, {transformer.buildings} buildings",
            )
        return
    if plant:
        logger.info("Plant register import completed (%s): %s plants.", _kind(claimed), count)
        with transaction.atomic():
            security_log.record(
                SecurityEvent.Event.PV_IMPORT_SUCCEEDED, detail=f"{_kind(claimed)}, {count} plants"
            )
        return
    logger.info(
        "Address directory import completed (%s): %s addresses%s.", _kind(claimed), count,
        "" if downloaded is not False else ", the directory was already up to date",
    )
    # The update flag (KONZEPT 3a): an import that started after it was set has answered it. A flag set while this
    # import ran stays for the next daily run.
    ImportRequest.objects.filter(
        pk=1, claim_token=claimed.token, update_flag_set_at__lte=F("started_at"),
    ).update(update_flag_set_at=None)
    with transaction.atomic():
        security_log.record(
            SecurityEvent.Event.ADDRESS_IMPORT_SUCCEEDED, detail=f"{_kind(claimed)}, {count} addresses"
        )


def _known_failures(source):
    """The fixed sentences a failure of this source may carry."""
    if source == ImportRequest.Source.PLANT:
        return SAFE_FAILURES | PLANT_FAILURES
    if source == ImportRequest.Source.TRANSFORMER:
        return SAFE_FAILURES | TRANSFORMER_FAILURES
    return SAFE_FAILURES


def is_expected_failure(source, exc):
    """True when ``exc`` is an ``ImportFailure`` (or a subclass) whose text is one of the fixed sentences of ``source``:
    it is stored and logged with that sentence and without a traceback. Anything else is unexpected: stored as
    ``UNEXPECTED_FAILURE`` and logged with its traceback (``runner.execute_with_heartbeat``, D-090)."""
    from .importer import ImportFailure  # imported here: request-reachable modules must not load the importer

    return isinstance(exc, ImportFailure) and str(exc) in _known_failures(source)


def record_failure(claimed, exc):
    """Store and log a failed import: only the fixed text of an ``ImportFailure``, never upstream data."""
    plant = claimed.source == ImportRequest.Source.PLANT
    scan = claimed.source == ImportRequest.Source.TRANSFORMER
    reason = str(exc) if is_expected_failure(claimed.source, exc) else UNEXPECTED_FAILURE
    now = timezone.now()
    row = ImportRequest.objects.filter(pk=1).values("phase", "checksum_mismatch_since").first() or {}
    step = row.get("phase") or ""
    address = not plant and not scan
    mismatch = {}
    quiet = False
    if address and reason == CHECKSUM_MISMATCH:
        # A run of mismatches (D-154): quiet while it is younger than ``CHECKSUM_ALARM_AFTER`` and only when the daily
        # run will try again (it is off with ``ADDRESS_IMPORT_AUTOMATIC=False``: then the alarm comes at once). Only a
        # matching download ends the run (``record_success``); another failure in between does not start it again.
        since = row.get("checksum_mismatch_since") or now
        mismatch = {"checksum_mismatch_since": since, "checksum_mismatch_at": now}
        quiet = settings.ADDRESS_IMPORT_AUTOMATIC and now - since < CHECKSUM_ALARM_AFTER
    finished = ImportRequest.objects.filter(pk=1, claim_token=claimed.token).update(
        state=ImportRequest.State.FAILED, finished_at=now, heartbeat_at=None,
        phase="", last_error=reason[:255],
        # The file itself lacks a required column: the daily run waits (``schedule.COLUMNS_RETRY_INTERVAL``).
        **({"columns_missing_at": now} if address and reason in COLUMN_FAILURES else {}),
        **mismatch,
        **source_result(claimed.source, ImportRequest.State.FAILED, now, reason[:255]),
    )
    if not finished:
        # Taken over meanwhile: the new holder owns the row.
        logger.warning("An import failed, but its job was taken over meanwhile.")
        return
    if quiet:
        # Refused and kept out of the import log and the security log for now; the daily run tries again in an hour.
        logger.warning("Address directory import (%s): %s It is tried again in an hour.", _kind(claimed), reason)
        return
    _log_failure(claimed.source, reason, step, now)
    what = "Plant register import" if plant else "Transformer station scan" if scan else "Address directory import"
    logger.error(
        "%s failed (%s): %s%s", what, _kind(claimed), reason,
        f" ({type(exc).__name__})" if reason == UNEXPECTED_FAILURE else "",
    )
    with transaction.atomic():
        security_log.record(
            SecurityEvent.Event.PV_IMPORT_FAILED if plant
        else SecurityEvent.Event.TRANSFORMER_SCAN_FAILED if scan else SecurityEvent.Event.ADDRESS_IMPORT_FAILED,
            detail=f"{_kind(claimed)}, {reason}",
        )


def record_interruption(claimed, reason, *, requeue=False):
    """Store and log an interrupted run (D-133): the fixed reason and the time in the result of its source and in the
    import log, a WARNING with the source. ``requeue``: the source runs again first (the service was stopped)."""
    now = timezone.now()
    step = ImportRequest.objects.filter(pk=1).values_list("phase", flat=True).first() or ""
    finished = ImportRequest.objects.filter(
        pk=1, claim_token=claimed.token, state=ImportRequest.State.RUNNING
    ).update(
        state=ImportRequest.State.FAILED, finished_at=now, heartbeat_at=None, phase="", last_error=reason,
        **source_result(claimed.source, ImportRequest.State.FAILED, now, reason),
    )
    if not finished:
        logger.warning("The %s import was interrupted, but its job was taken over meanwhile.", claimed.source)
        return
    _log_failure(claimed.source, reason, step, now)
    logger.warning(
        "The %s import was interrupted (%s): %s%s", claimed.source, _kind(claimed), reason,
        " It is queued again." if requeue else "",
    )
    if requeue:
        requeue_first(claimed.source, automatic=not claimed.manual)


def execute(claimed, progress=None):
    """Run the claimed import and record the outcome; re-raises a failure (after recording it)."""
    # Imported locally so web requests never load the downloader.
    from .importer import clear_stale_lease, import_directory

    options = {} if progress is None else {"progress": progress}
    transformer = None
    try:
        try:
            if claimed.took_over:
                # The process that held the job is gone (its heartbeat or lease ran out, D-090). If it was an address
                # import, it may still hold the lease on the directory: free it whatever source runs now, so that a
                # killed address import followed by a plant or transformer job does not block the next address import
                # for the six hours of ``importer.IMPORT_LEASE`` (D-133). The previous holder gave no sign of life (stale
                # heartbeat or expired job lease); a writer that is still alive loses the lease at its next chunk and
                # cannot publish (the chunk insert, the switch and the release are guarded by its token).
                clear_stale_lease()
            if claimed.source == ImportRequest.Source.TRANSFORMER:
                from .transformers import run_scan

                transformer = run_scan(claimed.token, progress=progress)
                count = transformer.buildings
            elif claimed.source == ImportRequest.Source.PLANT:
                from .plants import import_plants

                count = import_plants(claim_token=claimed.token, **options)
            else:
                if claimed.manual:
                    count = import_directory(repair=True, **options)
                else:
                    count = import_directory(**options)
        finally:
            interruptible.clear()
    except WorkerStopped:
        # The service is stopping: the run is queued again and starts first with the service (D-133).
        record_interruption(claimed, STOPPED, requeue=True)
        raise
    except Exception as exc:
        record_failure(claimed, exc)
        # Only a generic failure is stored; the exception goes to the caller (the command or the worker's log).
        raise
    record_success(
        claimed, count, downloaded=None if progress is None else progress.downloaded, transformer=transformer,
    )
    return True
