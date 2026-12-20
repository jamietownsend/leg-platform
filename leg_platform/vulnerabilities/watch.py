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
from datetime import datetime, timedelta

from django.db import transaction
from django.utils import timezone

from leg_platform.accounts import security_log
from leg_platform.accounts.models import LogNotificationSettings, MailJob, SecurityEvent, SecurityWatch
from leg_platform.vulnerabilities import advisories, lock

logger = logging.getLogger(__name__)

CHECK_INTERVAL = timedelta(minutes=55)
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
        accepted = lock.accepted_advisories()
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
            if kind == URGENT and finding.kev and row.lock_when_exploited:
                to_lock.append(finding)
            if address and RANK[kind] > RANK.get(mailed.get(key), 0):
                state["pending"].append({**finding.as_dict(), "category": kind, "kev_known": kev_known})
                current[key] = kind
        # Advisories that are gone (fixed) are forgotten; one that comes back is mailed again.
        state["mailed"] = {key: value for key, value in current.items() if value}
        state["findings"] = snapshot
        row.state = state
        row.save(update_fields=["state"])
        _queue_mail(state)
    if to_lock and not lock.is_locked():
        request_lock(cause=automatic_cause(to_lock[0]), actor=None)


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


def request_lock(cause, actor):
    """Ask for the lock: the mail first (before the services stop, owner decision), then the request flag, then the
    security event. Raises ``lock.LockUnavailable`` when the lock is not set up on this server (nothing is sent).

    A failed mail does not stop the lock (security first); it is logged by class only. Returns True (sent), False
    (failed) or None (no address stored).
    """
    from leg_platform.accounts import emails

    if not lock.can_request():
        raise lock.LockUnavailable
    address = recipient()
    mailed = None
    if address:
        try:
            emails.send_security_lock(address, cause, actor)
            mailed = True
        except Exception as error:  # noqa: BLE001 - whatever stops the mail must not stop the lock
            mailed = False
            logger.error("The lock mail could not be sent (%s).", type(error).__name__)
    lock.request_lock()
    if cause.get("kind") == "automatic":
        detail = f"automatic: {cause['package']} {cause['installed']}, {cause['advisory']}, score {cause['score']}"
    else:
        detail = "kill switch"
    security_log.record(SecurityEvent.Event.SECURITY_LOCK_REQUESTED, actor=actor, detail=detail)
    return mailed
