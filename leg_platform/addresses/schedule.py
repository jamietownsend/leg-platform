"""The daily run of the address directory (KONZEPT 3a points 5 to 7, D-090).

``manage.py run_scheduled_tasks`` (a systemd timer every 15 minutes) calls ``scheduled_address_import``, which calls
``run_daily``. From the configured time of day on (``import_run_time``, default 03:00 in the instance time zone) it
looks, once per day, whether the directory is due for an update. When the import worker is alive (D-133), the run
only puts the import into the durable queue as an automatic entry and the worker runs it (D-153): the scheduled tasks
unit has a start timeout and must not wait hours for a slow disk. Without a live worker the run claims and runs the
import in its own process, as before. Both use the same claim as the button (``jobs.claim``): one import at a time over
the web workers, the worker and this run, so no double download. At most one download per day, except that an archive
which did not match its published checksum is tried again every hour for six hours without the alarm (D-154).

Due is: the update flag is set (a building was found neither locally nor at swisstopo, ``jobs.set_update_flag``);
or the published directory has no building identifiers yet; or the regular refresh is due (90 days, 24 hours while
there is no directory; D-090). A successful import clears the flag (``jobs.record_success``). The administrator's
button starts immediately and does not depend on this run. ``ADDRESS_IMPORT_AUTOMATIC=False`` turns the run off.

The run writes heartbeats like the import worker (``_execute_with_heartbeat``). When the official file lacks a required
column the run waits a week before it downloads again (``COLUMNS_RETRY_INTERVAL``, ``ImportRequest.columns_missing_at``).

Already queued requests (including setup imports) are consumed first, even with automatic refresh off,
before the time, or after today's daily check. Without a queued request the daily run is idempotent.

``run_daily`` then calls ``run_plant_daily`` (D-117) in the same process: the plant register, once per day, after the
address run, with the same claim; it waits while the address import of the queue waits (D-153). It also runs when the address import of the day has failed (owner decision of
2026-10-25); the first failure is raised afterwards.

``run_daily`` then calls ``run_transformer_weekly`` (D-118): the transformer station scan, on Saturdays only, once per
Saturday, after the plant register of that day, with the same claim. Each of the three steps runs even when an earlier
one failed; the first failure is raised after them.
"""

import logging
from calendar import SATURDAY
from datetime import time, timedelta

from django.conf import settings
from django.db import DatabaseError, transaction
from django.utils import timezone
from django.utils.connection import ConnectionDoesNotExist

from . import jobs
from .importer import canton_filter
from .models import DEFAULT_RUN_TIME, Directory, ImportQueueEntry, ImportRequest

logger = logging.getLogger(__name__)

# What ``run_daily`` reports (fixed words, no data).
DISABLED = "disabled"
BEFORE_TIME = "before the run time"
ALREADY_RAN = "already ran today"
NOT_DUE = "nothing due"
BUSY = "an import is running or queued"
IMPORTED = "imported"
QUEUED = "queued for the import service"
NOT_SATURDAY = "not Saturday"
BACKOFF = "waiting after a file without the required columns"
# After an import that failed because the official file lacks BDG_EGID or ADR_EDID, the daily run tries again after
# this long (the file is not going to change by itself every day; 143 MB per attempt).
COLUMNS_RETRY_INTERVAL = timedelta(days=7)


def import_run_time():
    """The time of day (instance time zone) from which the daily run may start the import."""
    value = ImportRequest.objects.filter(pk=1).values_list("run_time", flat=True).first()
    return value or DEFAULT_RUN_TIME


def set_import_run_time(value):
    """Store the time of day of the daily run (whole minutes); the settings page of the management area calls it."""
    if not isinstance(value, time):
        raise ValueError("A time of day is required.")
    ImportRequest.objects.get_or_create(pk=1)
    ImportRequest.objects.filter(pk=1).update(run_time=value.replace(second=0, microsecond=0, tzinfo=None))


def _directory_needs_reload():
    """True when a published directory does not hold what this instance asks for: it was imported without the building
    identifiers, or with another canton filter than ``ADDRESS_DIRECTORY_CANTONS`` now names (D-075 amendment
    2026-12-07, D-149). The import itself loads again for another filter (``importer._is_published``)."""
    try:
        directory = Directory.objects.filter(pk=1).first()
    except (DatabaseError, ConnectionDoesNotExist):
        # An unreadable file is the regular refresh's concern (``jobs.directory_is_empty``).
        return False
    if directory is None or directory.row_count == 0:
        return False
    return not directory.has_egid or directory.cantons != canton_filter()


def refresh_is_due(job, now):
    """Whether an import is due: flag set, a directory that needs loading again (no identifiers, another canton
    filter), or the regular refresh (D-090)."""
    if job.update_flag_set_at is not None or _directory_needs_reload():
        return True
    interval = jobs.EMPTY_DIRECTORY_INTERVAL if jobs.directory_is_empty() else jobs.AUTOMATIC_INTERVAL
    last = job.last_automatic_attempt_at
    return last is None or now >= last + interval


def _worker_is_alive(now=None):
    job = ImportRequest.objects.filter(pk=1).first()
    return job is not None and jobs.worker_is_alive(job, now)


def _address_waits():
    """True while an address import waits in the queue: the plant register and the transformer scan run after it."""
    return ImportQueueEntry.objects.filter(source=ImportRequest.Source.ADDRESS).exists()


def run_queue():
    """Work off the durable queue of the data imports page (D-132), one job after the other, in this process.

    The import worker drains the queue (``worker``, D-133); this is the fallback when that service is not running, and
    runs first in every call of the scheduled tasks. While the worker is alive it does nothing, so that a long import
    never runs here (D-153). A failed job does not stop the rest; it is recorded by ``jobs.execute``. Returns the number
    of jobs that ran."""
    ran = 0
    while ImportQueueEntry.objects.exists():
        if _worker_is_alive():
            return ran
        # A legacy address request (state QUEUED) is the daily run's own business (``_run_address``): leave it.
        if ImportRequest.objects.filter(pk=1, state=ImportRequest.State.QUEUED).exists():
            return ran
        claimed = jobs.claim(web=True, queued=True)
        if claimed is None:
            return ran
        ran += 1
        try:
            _execute_with_heartbeat(claimed)
        except Exception:  # noqa: BLE001 - recorded by jobs.execute; the next entry still runs
            logger.warning("A queued import failed; the next one runs.")
    return ran


def run_daily(now=None):
    """The daily run (D-117, D-118): the address directory, the plant register, then the transformer scan (Saturdays).

    The queue of the page runs first and again at the end (``run_queue``). Each step runs even when an earlier one failed
    (owner decision 2026-10-25; a failure stops nothing else). The address
    part returns one of the words above. The first failure is raised afterwards (it is recorded in the job row and the
    logs by ``jobs.execute``), so the caller reports it.
    """
    now = timezone.localtime(now or timezone.now())
    run_queue()
    outcome = None
    failure = None
    try:
        outcome = _run_address(now)
    except Exception as exc:  # noqa: BLE001 - recorded by jobs.execute; re-raised below
        failure = exc
    for step in (lambda: run_plant_daily(now), lambda: run_transformer_weekly(now), run_queue):
        try:
            step()
        except Exception as exc:  # noqa: BLE001 - recorded by jobs.execute; re-raised below
            failure = failure or exc
    if failure is not None:
        raise failure
    return outcome


def _run_address(now):
    """The address part of the daily run: consume a queued request, otherwise check the daily policy."""
    # Explicit durable requests (including setup after a schema rebuild) must not be stranded
    # when the optional worker is absent. They are independent of automatic refresh policy.
    with transaction.atomic():
        if ImportRequest.objects.filter(pk=1, state=ImportRequest.State.QUEUED).exists():
            claimed = jobs.claim(web=True)
        else:
            claimed = None
        if claimed is not None:
            # Retain the task's existing once-per-day accounting when consuming a queue.
            ImportRequest.objects.filter(pk=1).update(last_scheduled_run_on=now.date())
    if claimed is not None:
        _execute_with_heartbeat(claimed)
        return IMPORTED
    if not settings.ADDRESS_IMPORT_AUTOMATIC:
        return DISABLED
    today = now.date()
    with transaction.atomic():
        ImportRequest.objects.get_or_create(pk=1)
        job = ImportRequest.objects.select_for_update().get(pk=1)
        # A checksum mismatch within its quiet hours is tried again every hour, at any time of day (D-154).
        retry = jobs.checksum_retry_due(job, now)
        if not retry and now.time() < import_run_time():
            return BEFORE_TIME
        if not retry and job.last_scheduled_run_on == today:
            return ALREADY_RAN
        # The column backoff is about the content of a file that was read; a checksum retry never got that far (D-154).
        if not retry and job.columns_missing_at is not None and now < job.columns_missing_at + COLUMNS_RETRY_INTERVAL:
            # The official file itself lacks a required column (jobs.COLUMN_FAILURES): the same download would
            # fail again. Wait a week; the button is not held back.
            ImportRequest.objects.filter(pk=1).update(last_scheduled_run_on=today)
            return BACKOFF
        if not retry and not refresh_is_due(job, now):
            ImportRequest.objects.filter(pk=1).update(last_scheduled_run_on=today)
            return NOT_DUE
        if jobs.worker_is_alive(job):
            # The worker runs it (D-153); the tasks unit does not wait for the download and the load.
            if not jobs.enqueue([ImportRequest.Source.ADDRESS], automatic=True):
                # It runs or waits already: the day is not used up, the next call looks again.
                return BUSY
            # Committed with the entry, before the download: a failed import is not repeated today.
            ImportRequest.objects.filter(pk=1).update(last_scheduled_run_on=today)
            return QUEUED
        claimed = jobs.claim(scheduled=True, web=True)
        if claimed is None:
            # Another import runs or is queued: the day is not used up, the next call tries again.
            return BUSY
        # Committed with the claim, before the download: a failed import is not repeated today.
        ImportRequest.objects.filter(pk=1).update(last_scheduled_run_on=today)
    _execute_with_heartbeat(claimed)
    return IMPORTED


def run_plant_daily(now=None):
    """The plant register (BFE, D-117): once per day from ``import_run_time``, called by ``run_daily`` after the address run.

    It takes the same claim as the address import (D-090): it waits while an address request is queued or an import
    runs, and the address schedule is not touched. Returns one of the words above; raises what the import raised.
    """
    if not settings.ADDRESS_IMPORT_AUTOMATIC:
        return DISABLED
    now = timezone.localtime(now or timezone.now())
    if now.time() < import_run_time():
        return BEFORE_TIME
    today = now.date()
    with transaction.atomic():
        ImportRequest.objects.get_or_create(pk=1)
        job = ImportRequest.objects.select_for_update().get(pk=1)
        if job.last_plant_scheduled_run_on == today:
            return ALREADY_RAN
        if _address_waits():
            # The address import of the queue first (D-117, D-153): the day is not used up.
            return BUSY
        claimed = jobs.claim(scheduled=True, web=True, source=ImportRequest.Source.PLANT)
        if claimed is None:
            # Busy: the day is not used up, the next call tries again.
            return BUSY
        # Committed with the claim, before the download: a failed import is not repeated today.
        ImportRequest.objects.filter(pk=1).update(last_plant_scheduled_run_on=today)
    _execute_with_heartbeat(claimed)
    return IMPORTED


def run_transformer_weekly(now=None):
    """The transformer station scan (D-118): once a week, on Saturday, after the plant register of that day.

    Same claim as the other imports (``jobs.claim``, scheduled): it waits while an address request is queued or an
    import runs. Once per Saturday (``last_transformer_scheduled_run_on``); a failed scan is not repeated that day.
    Returns one of the words above; raises what the scan raised.
    """
    if not settings.ADDRESS_IMPORT_AUTOMATIC:
        return DISABLED
    now = timezone.localtime(now or timezone.now())
    if now.weekday() != SATURDAY:
        return NOT_SATURDAY
    if now.time() < import_run_time():
        return BEFORE_TIME
    today = now.date()
    with transaction.atomic():
        ImportRequest.objects.get_or_create(pk=1)
        job = ImportRequest.objects.select_for_update().get(pk=1)
        if job.last_transformer_scheduled_run_on == today:
            return ALREADY_RAN
        if _address_waits():
            return BUSY
        claimed = jobs.claim(scheduled=True, web=True, source=ImportRequest.Source.TRANSFORMER)
        if claimed is None:
            return BUSY
        # Committed with the claim, before the scan: a failed scan is not repeated today.
        ImportRequest.objects.filter(pk=1).update(last_transformer_scheduled_run_on=today)
    _execute_with_heartbeat(claimed)
    return IMPORTED


def run_transformer_now():
    """The transformer station scan now (the command ``scan_transformer_stations``; no weekday check). Same claim."""
    claimed = jobs.claim(scheduled=True, web=True, source=ImportRequest.Source.TRANSFORMER)
    if claimed is None:
        return BUSY
    _execute_with_heartbeat(claimed)
    return IMPORTED


def _execute_with_heartbeat(claimed):
    """Run the claimed import with a heartbeat, so that a killed run is seen as dead after about 90 seconds
    (``jobs.HEARTBEAT_STALE_AFTER``) and the button is not blocked for the six hours of the lease."""
    from . import runner

    runner.execute_with_heartbeat(claimed)
