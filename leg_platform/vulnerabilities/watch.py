"""The hourly check of the installed packages against OSV.dev and the response (D-145, owner decisions 2026-12-20).

Runs in ``run_scheduled_tasks`` (every 15 minutes; at most once per ``CHECK_INTERVAL``) as the service user:

* below severe (also no CVSS yet): one information mail per advisory, nothing else;
* severe with a fix in the same release line: one mail per advisory; the root updater installs it (D-145, stage 1);
* severe without such a fix: one urgent mail per advisory; with the option of the administration on, and only when the
  advisory is in the CISA KEV catalogue, the lock is asked for (mail first, then the request flag);
* the check fails: the portal stays online; one warning mail after 24 hours without a successful check.

A category that rises (information -> severe) is mailed again. The mail goes to the address of the log notice
(``LogNotificationSettings.email``, D-120), also while that notice is switched off.
"""

import logging
import threading
from datetime import datetime, timedelta

from django.db import connections, transaction
from django.utils import timezone

from leg_platform.accounts import security_log
from leg_platform.accounts.models import LogNotificationSettings, MailJob, SecurityEvent, SecurityWatch
from leg_platform.vulnerabilities import advisories, lock

logger = logging.getLogger(__name__)

CHECK_INTERVAL = timedelta(minutes=55)
# The lock mail is sent in a helper thread that is waited for this long at most: well below the 30 s worker timeout of
# Gunicorn (docs/DEPLOYMENT.md 8.1), so the request flag is always written (security review M-1).
LOCK_MAIL_DEADLINE_SECONDS = 12
UNEXPECTED_FAILURE = "The check failed unexpectedly."
FAILURE_WARNING_AFTER = timedelta(hours=24)
INFO, PATCH, URGENT, ACCEPTED, CHECK_FAILED = "info", "patch", "urgent", "accepted", "check_failed"
RANK = {INFO: 1, PATCH: 2, URGENT: 3}


def recipient():
    """The administrator address of the log notice (D-120), or ''."""
    row = LogNotificationSettings.objects.filter(pk=1).only("email").first()
    return (row.email or "") if row else ""


def _state(row):
    state = row.state if isinstance(row.state, dict) else {}
    for key, default in (("mailed", {}), ("findings", []), ("pending", [])):
        if not isinstance(state.get(key), type(default)):
            state[key] = default
    return state


def category(finding, accepted):
    if finding.advisory in accepted or set(finding.aliases) & accepted:
        return ACCEPTED
    if not finding.severe:
        return INFO
    return PATCH if finding.line_fix else URGENT


def run(now=None, force=False, packages=None, finder=None, kev=None):
    """One check. Returns "skipped", "failed" or "checked"."""
    now = now or timezone.now()
    finder = finder or advisories.find
    kev = kev or advisories.kev_ids
    with transaction.atomic():
        SecurityWatch.objects.get_or_create(pk=1)
        row = SecurityWatch.objects.select_for_update().get(pk=1)
        state = _state(row)
        last = state.get("last_attempt")
        if not force and last and now - datetime.fromisoformat(last) < CHECK_INTERVAL:
            return "skipped"
        state["last_attempt"] = now.isoformat()
        row.state = state
        row.save(update_fields=["state"])
    # Outside any transaction: no row lock is held during the network requests.
    kev_known = True
    try:
        installed = packages if packages is not None else advisories.installed_packages()
        findings = finder(installed)
        accepted = lock.instance_accepted_advisories()
        kev_set = frozenset()
        if any(category(f, accepted) in (PATCH, URGENT) for f in findings):
            try:
                kev_set = kev()
            except advisories.CheckError:
                kev_known = False
        findings = [f.with_kev(kev_set) for f in findings]
    except advisories.CheckError as error:
        _failed(now, str(error))
        return "failed"
    except Exception as error:  # noqa: BLE001 - any other error is a failed check too (security review L-1)
        logger.error("The check for published vulnerabilities failed unexpectedly (%s).", type(error).__name__)
        _failed(now, UNEXPECTED_FAILURE)
        return "failed"
    _succeeded(now, findings, accepted, kev_known)
    return "checked"


def _failed(now, reason):
    logger.warning("The check for published vulnerabilities failed: %s", reason)
    with transaction.atomic():
        row = SecurityWatch.objects.select_for_update().get(pk=1)
        state = _state(row)
        if not state.get("failing_since"):
            state["failing_since"] = now.isoformat()
            security_log.record(SecurityEvent.Event.VULNERABILITY_CHECK_FAILED, detail=reason)
        baseline = state.get("last_success") or state["failing_since"]
        if not state.get("failure_warned") and now - datetime.fromisoformat(baseline) >= FAILURE_WARNING_AFTER:
            state["failure_warned"] = True
            state["pending"].append({"category": CHECK_FAILED, "time": now.isoformat()})
        row.state = state
        row.save(update_fields=["state"])
        _queue_mail(state)


def _succeeded(now, findings, accepted, kev_known):
    to_lock = []
    # The automatic lock needs the request folder (docs/DEPLOYMENT.md 12.6); without it the urgent mail says so.
    lock_possible = lock.instance_can_request()
    with transaction.atomic():
        row = SecurityWatch.objects.select_for_update().get(pk=1)
        state = _state(row)
        state["last_success"] = now.isoformat()
        state["failing_since"] = None
        state["failure_warned"] = False
        mailed = state["mailed"]
        address = recipient()
        current = {}
        snapshot = []
        for finding in findings:
            kind = category(finding, accepted)
            key = f"{finding.package}:{finding.advisory}"
            current[key] = mailed.get(key)
            snapshot.append({**finding.as_dict(), "category": kind, "kev_known": kev_known})
            if kind == ACCEPTED:
                continue
            lock_failed = False
            if kind == URGENT and finding.kev and row.lock_when_exploited:
                to_lock.append(finding)
                lock_failed = not lock_possible
                snapshot[-1]["lock_failed"] = lock_failed
            if address and RANK[kind] > RANK.get(mailed.get(key), 0):
                state["pending"].append(
                    {**finding.as_dict(), "category": kind, "kev_known": kev_known, "lock_failed": lock_failed}
                )
                current[key] = kind
        # Advisories that are gone (fixed) are forgotten; one that comes back is mailed again.
        state["mailed"] = {key: value for key, value in current.items() if value}
        state["findings"] = snapshot
        state["lock_unavailable"] = bool(to_lock) and not lock_possible
        row.state = state
        row.save(update_fields=["state"])
        _queue_mail(state)
    if to_lock and lock_possible and not lock.instance_is_locked():
        try:
            request_lock(cause=automatic_cause(to_lock[0]), actor=None)
        except lock.LockUnavailable:
            # Not set up on this server (security review L-6): logged, shown on the page; the task does not fail.
            logger.warning("The automatic lock is switched on but not set up on this server.")


def _queue_mail(state):
    from leg_platform.accounts import mail_queue

    address = recipient()
    if not address:
        # Nothing can be sent; the findings stay on the page. Notices wait until an address exists.
        return
    if state["pending"] and not MailJob.objects.filter(kind=MailJob.Kind.VULNERABILITY_NOTICE).exists():
        mail_queue.enqueue(MailJob.Kind.VULNERABILITY_NOTICE, address)


def peek_pending():
    row = SecurityWatch.objects.filter(pk=1).first()
    return [dict(notice) for notice in _state(row)["pending"]] if row else []


def clear_pending(sent):
    """Remove the notices the mail carried; only after a successful send (as the log notice, D-120)."""
    with transaction.atomic():
        row = SecurityWatch.objects.select_for_update().get(pk=1)
        state = _state(row)
        state["pending"] = [notice for notice in state["pending"] if notice not in sent]
        row.state = state
        row.save(update_fields=["state"])


def automatic_cause(finding):
    return {
        "kind": "automatic", "package": finding.package, "installed": finding.installed,
        "advisory": finding.advisory, "aliases": list(finding.aliases), "score": finding.score, "kev": finding.kev,
    }


def _send_with_deadline(message):
    """Send ``message`` in a helper thread, waiting at most ``LOCK_MAIL_DEADLINE_SECONDS``. True sent, False failed or
    still running (the thread may still deliver it later; nothing waits for it)."""
    outcome = {}

    def send():
        try:
            message.send(fail_silently=False)
            outcome["sent"] = True
        except Exception as error:  # noqa: BLE001 - reported by class only
            outcome["error"] = type(error).__name__
        finally:
            # The thread's own database connections (a backend may read its configuration).
            connections.close_all()

    worker = threading.Thread(target=send, name="lock-mail", daemon=True)
    worker.start()
    worker.join(LOCK_MAIL_DEADLINE_SECONDS)
    if worker.is_alive():
        logger.error("The lock mail did not finish within %d seconds; the lock goes on.", LOCK_MAIL_DEADLINE_SECONDS)
        return False
    if "error" in outcome:
        logger.error("The lock mail could not be sent (%s).", outcome["error"])
        return False
    return True


def request_lock(cause, actor):
    """Ask for the lock (owner order: the mail first, before the services stop):

    1. the lock mail, with a hard deadline well below the worker timeout (security review M-1);
    2. the security event, committed on its own (security review L-4: the scheduled tasks get SIGTERM from the lock);
    3. the request flag.

    Raises ``lock.LockUnavailable`` when the lock is not set up on this server (nothing is sent or recorded). A failed
    or late mail does not stop the lock. Returns True (sent), False (failed or late) or None (no address stored).
    """
    from leg_platform.accounts import emails

    if not lock.instance_can_request():
        raise lock.LockUnavailable
    address = recipient()
    mailed = None
    if address:
        try:
            message = emails.security_lock_message(address, cause, actor)
        except Exception as error:  # noqa: BLE001 - whatever stops the mail must not stop the lock
            logger.error("The lock mail could not be built (%s).", type(error).__name__)
            mailed = False
        else:
            mailed = _send_with_deadline(message)
    if cause.get("kind") == "automatic":
        detail = f"automatic: {cause['package']} {cause['installed']}, {cause['advisory']}, score {cause['score']}"
    else:
        detail = "kill switch"
    with transaction.atomic():
        security_log.record(SecurityEvent.Event.SECURITY_LOCK_REQUESTED, actor=actor, detail=detail)
    lock.instance_request_lock()
    return mailed
