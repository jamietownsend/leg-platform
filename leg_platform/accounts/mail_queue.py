"""Emails sent in the background (outbox; D-037).

The request path does the same work for every address (count against the limits, store one job; no
lookup, nothing sent), so neither response nor timing depends on whether an account exists. A worker
(``manage.py process_mail_queue``) looks up the address, decides and sends; raw tokens are created by
the worker and sent at once, never stored.

Worker steps (no lock is held while sending): 1. claim under a lock (attempt counter raised, next
due time moved forward: a lease and the retry delay); 2. decide: the handler stores what it needs
in one transaction and returns the send function or nothing; 3. send, outside any transaction;
4. delete the job. A crash before 4 repeats the job (at least once). A request job is given up after ``MAX_ATTEMPTS``; a
notification, an invitation and the log notice keep being retried until ``delete_stale_jobs`` removes them (D-138).
"""

import logging
import time
from datetime import timedelta

from django.db import DatabaseError, transaction
from django.utils import timezone

from leg_platform.accounts import (
    emails,
    greeting,
    invitations,
    password_reset,
    rate_limits,
    recovery,
    registration,
    second_factor_reset,
)
from leg_platform.accounts.login_protection import axes_client_ip
from leg_platform.accounts.models import MailJob
from leg_platform.accounts.normalization import normalize_email_address

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 3
# The retry delay is this value times the attempts so far, at most ``MAX_RETRY_DELAY``; it also keeps the job from other
# workers meanwhile.
RETRY_DELAY = timedelta(minutes=2)
MAX_RETRY_DELAY = timedelta(minutes=15)
# Jobs never processed are deleted after this time; they hold addresses.
STALE_AFTER = timedelta(hours=1)
NOTIFICATION_STALE_AFTER = timedelta(hours=24)
# Not given up after ``MAX_ATTEMPTS`` (D-138): an outage of the mail service must not lose them before their stale age.
RETRY_UNTIL_STALE_KINDS = frozenset(
    {
        *MailJob.NOTIFICATION_KINDS, MailJob.Kind.INVITATION, MailJob.Kind.LOG_NOTIFICATION,
        MailJob.Kind.VULNERABILITY_NOTICE, *MailJob.STAFF_NOTICE_KINDS,
    }
)
# Kept as long as the notifications by ``delete_stale_jobs`` (an outage of some hours must not lose them, D-138).
LONG_KEPT_KINDS = (*MailJob.NOTIFICATION_KINDS, *MailJob.STAFF_NOTICE_KINDS)
# Kinds that are no longer queued; a job left from an older version is dropped without a send.
RETIRED_KINDS = frozenset(
    {MailJob.Kind.EMAIL_CHANGE, MailJob.Kind.EMAIL_CHANGE_EXISTING_ACCOUNT, MailJob.Kind.APPLICATION_RETURNED}
)


def _notification(sender, greets=True):
    """A handler for an email that tells an account's owner about a change (gets the stored cleaned name, D-068).

    The notice about a deleted account passes no name on.
    """
    if greets:
        return lambda address, greeting_name="": lambda: sender(address, greeting_name)
    return lambda address, greeting_name="": lambda: sender(address)


def _log_notification(address):
    """The notice of the log menu (D-120): the waiting notices are read now and removed only after the mail was sent
    (security review): a failed send keeps them for the next try."""
    # Imported here: the log menu imports the mail queue.
    from leg_platform import log_menu

    notices = log_menu.peek_pending()
    if not notices:
        return None

    def send():
        emails.send_log_notification(address, notices)
        log_menu.clear_pending(notices)

    return send


def _vulnerability_notice(address):
    """The vulnerability warnings (D-145): read now, removed only after the mail was sent (as the log notice)."""
    from leg_platform.vulnerabilities import watch

    notices = watch.peek_pending()
    if not notices:
        return None

    def send():
        emails.send_vulnerability_notice(address, notices)
        watch.clear_pending(notices)

    return send


HANDLERS = {
    MailJob.Kind.LOG_NOTIFICATION: _log_notification,
    MailJob.Kind.VULNERABILITY_NOTICE: _vulnerability_notice,
    MailJob.Kind.RECOVERY_GUIDANCE: recovery.process_recovery_request,
    MailJob.Kind.SIGN_IN_CHANGED: _notification(emails.send_sign_in_changed),
    MailJob.Kind.REGISTRATION: registration.process_registration,
    MailJob.Kind.PASSWORD_RESET: password_reset.process_reset_request,
    MailJob.Kind.PASSWORD_CHANGED: password_reset.process_password_changed,
    MailJob.Kind.EMAIL_CHANGED: _notification(emails.send_email_changed),
    MailJob.Kind.SECONDARY_EMAIL_CHANGED: _notification(emails.send_secondary_email_changed),
    MailJob.Kind.SESSION_ENDED_WRONG_CODES: _notification(emails.send_session_ended_wrong_codes),
    MailJob.Kind.ALL_SESSIONS_ENDED: _notification(emails.send_all_sessions_ended),
    MailJob.Kind.TWO_FACTOR_ENABLED: _notification(emails.send_two_factor_enabled),
    MailJob.Kind.TWO_FACTOR_DISABLED: _notification(emails.send_two_factor_disabled),
    MailJob.Kind.RECOVERY_CODES_RENEWED: _notification(emails.send_recovery_codes_renewed),
    MailJob.Kind.RECOVERY_CODE_USED: _notification(emails.send_recovery_code_used),
    MailJob.Kind.CODE_ATTEMPTS_WARNING: _notification(emails.send_code_attempts_warning),
    MailJob.Kind.TWO_FACTOR_RESET: _notification(emails.send_two_factor_reset),
    MailJob.Kind.ACCOUNT_DELETED: _notification(emails.send_account_deleted, greets=False),
    # Onboarding of customers (D-103).
    MailJob.Kind.APPLICATION_SUBMITTED: _notification(emails.send_application_submitted),
    MailJob.Kind.APPLICATION_ROLLED_BACK: _notification(emails.send_application_rolled_back),
    MailJob.Kind.CONTRACT_REMINDER: _notification(emails.send_contract_reminder),
    MailJob.Kind.CONTRACT_ROLLED_BACK: _notification(emails.send_contract_rolled_back),
    MailJob.Kind.BANK_CONNECTION_MISSING: _notification(emails.send_bank_connection_missing),
    MailJob.Kind.DEREGISTRATION_SUBMITTED: _notification(emails.send_deregistration_submitted),
    MailJob.Kind.DEREGISTRATION_EFFECTIVE: _notification(emails.send_deregistration_effective),
    MailJob.Kind.IBAN_CHANGED: _notification(emails.send_iban_changed),
    MailJob.Kind.OPERATOR_CONFIRMATION_LAPSED: _notification(emails.send_operator_confirmation_lapsed),
    MailJob.Kind.APPLICATION_REJECTED: _notification(emails.send_application_rejected),
    MailJob.Kind.APPLICATION_REJECTED_OPERATOR: _notification(emails.send_application_rejected_operator),
}

def _staff_notice(kind):
    """A handler for a mail to the staff address about a new process (D-155). The job holds only the object id
    (``MailJob.reference``); the text is made now from the object (``community.staff_notifications.compose``). An
    object that is gone meanwhile sends nothing. The mail goes to the address in the settings when it is sent (a change
    redirects waiting mails), never to the one stored in the job; a cleared or invalid
    setting sends nothing."""

    def handler(reference, _queued_address):
        # Imported here: ``community`` imports this package.
        from leg_platform.community import staff_notifications

        current = staff_notifications.recipient()
        if not current:
            return None
        composed = staff_notifications.compose(kind, reference)
        if composed is None:
            return None
        subject, body = composed
        return lambda: emails.send_staff_notice(current, subject, body, staff_notifications.footer())

    return handler


# Handlers of the staff mails get the object id and the address.
STAFF_HANDLERS = {kind: _staff_notice(kind) for kind in MailJob.STAFF_NOTICE_KINDS}


def _application_reminder(account_id, address, greeting_name=""):
    """The reminder "not completed yet" names the day on which the paused application is deleted. The job has no
    payload, so the day is read here, when the mail is made (``applications.next_deletion_date``); without a paused
    draft or a day the text says "after some time"."""
    # Imported here: ``community`` imports this package.
    from leg_platform.community import applications

    deletion_date = applications.next_deletion_date(account_id) if account_id is not None else None
    return lambda: emails.send_application_reminder(address, greeting_name, deletion_date)


# Handlers of jobs about an account get the account key and the address (D-044).
def _method_return(*args):
    from leg_platform.accounts.method_changes import process_return_link

    return process_return_link(*args)


ACCOUNT_HANDLERS = {
    MailJob.Kind.METHOD_RETURN: _method_return,
    MailJob.Kind.TWO_FACTOR_RESET_LINK: second_factor_reset.process_reset_link,
    MailJob.Kind.INVITATION: invitations.process_invitation,
    MailJob.Kind.APPLICATION_REMINDER: _application_reminder,
}

DONE = "done"
FAILED = "failed"

_REJECTION_LOG_INTERVAL = 60.0
_last_rejection_log = float("-inf")


def _log_rejection():
    """Log that requests are refused, at most once a minute (a flood must not flood the log)."""
    global _last_rejection_log
    now = time.monotonic()
    if now - _last_rejection_log >= _REJECTION_LOG_INTERVAL:
        _last_rejection_log = now
        logger.warning("Requests that send email are refused: the client or instance limit is used up.")


def requests_refused(request, kind):
    """Whether the client IP or the instance has used up its limit for this kind of request.

    Read only, before anything is stored. Only these two limits are shown (HTTP 429): they do not
    depend on an account, so no answer tells whether an address has one; the address limit stays silent (D-038).
    """
    client_ip = axes_client_ip(request)
    refused = rate_limits.exhausted(
        [
            (rate_limits.SCOPE_MAIL_IP, rate_limits.ip_key(client_ip), rate_limits.MAIL_IP_LIMITS),
            (rate_limits.SCOPE_MAIL_GLOBAL, str(kind), rate_limits.MAIL_GLOBAL_LIMITS),
        ]
    )
    if refused:
        _log_rejection()
    return refused


def submit_mail_request(request, kind, email, *, account=None):
    """Count a request for an email and store the job; the same work for every address.

    Returns False without storing anything if the client IP or instance limit is used up (the caller
    shows the refusal). Otherwise the request is counted at address, IP and instance only if all
    three have room (a refused client cannot use up someone else's address budget). Above the
    address limit the job is stored suppressed, without the address, so answer and timing stay the same (D-038).
    """
    if requests_refused(request, kind):
        return False
    address = normalize_email_address(email)
    client_ip = axes_client_ip(request)
    if not client_ip:
        logger.warning("The client IP address could not be determined; requests share one limit.")
    results = rate_limits.consume_all(
        [
            (rate_limits.SCOPE_MAIL_ADDRESS, address, rate_limits.MAIL_ADDRESS_LIMITS),
            (rate_limits.SCOPE_MAIL_IP, rate_limits.ip_key(client_ip), rate_limits.MAIL_IP_LIMITS),
            # One budget per kind.
            (rate_limits.SCOPE_MAIL_GLOBAL, str(kind), rate_limits.MAIL_GLOBAL_LIMITS),
        ]
    )
    if not results[2]:
        logger.warning("The instance-wide limit of requests that send email was reached.")
    suppressed = not all(results)
    MailJob.objects.create(
        kind=kind,
        address="" if suppressed else address,
        account=None if suppressed else account,
        suppressed=suppressed,
        next_attempt_at=timezone.now(),
    )
    return True


def enqueue(kind, address, account=None, greeting_name="", reference=None):
    """Queue an email that no request limit applies to (e.g. a notification).

    ``greeting_name`` is the cleaned name for a notification (D-068); empty means the neutral
    greeting. A name for any other kind, or for the deleted-account notice, is dropped here.
    ``reference`` is the object id of a staff mail (``MailJob.STAFF_NOTICE_KINDS``, D-155) and is dropped for any other kind.
    """
    if kind not in MailJob.NOTIFICATION_KINDS or kind == MailJob.Kind.ACCOUNT_DELETED:
        greeting_name = ""
    if kind not in MailJob.STAFF_NOTICE_KINDS:
        reference = None
    MailJob.objects.create(
        kind=kind,
        address=address,
        account=account,
        greeting_name=greeting_name,
        reference=reference,
        next_attempt_at=timezone.now(),
    )


# The jobs that keep the account key, because the worker makes a personal link for them.
ACCOUNT_KEY_KINDS = (
    MailJob.Kind.METHOD_RETURN,
    MailJob.Kind.EMAIL_CHANGE_NOTICE,
    MailJob.Kind.TWO_FACTOR_RESET_LINK,
    # The reminder names the deletion day, which the worker reads from the account's paused drafts.
    MailJob.Kind.APPLICATION_REMINDER,
)


def enqueue_for_account(kind, user, addresses=None):
    """Queue the same notification for every address of the account (D-059), one job per address.

    Default: the login address and the confirmed second address, or the addresses the caller names
    (e.g. those before a change). The email-change notice and the 2FA reset link keep the account
    key (the worker makes a personal link).

    The single place that captures the greeting name (D-068): the account's cleaned name now, only
    for an address that belongs to the account now; the deleted-account notice never gets one.
    """
    with_account = user if kind in ACCOUNT_KEY_KINDS else None
    name = ""
    current = set()
    if kind in MailJob.NOTIFICATION_KINDS and kind != MailJob.Kind.ACCOUNT_DELETED:
        name = greeting.name_for(user)
        current = {normalize_email_address(address) for address in user.notification_addresses()}
    for address in addresses if addresses is not None else user.notification_addresses():
        belongs = normalize_email_address(address) in current
        enqueue(
            kind,
            address,
            account=with_account,
            greeting_name=name if belongs else "",
        )


def process_pending(limit=50):
    """Process due jobs; return the numbers of done and failed ones."""
    done = failed = 0
    for _index in range(limit):
        try:
            outcome = _process_next()
        except DatabaseError as error:
            # E.g. a deadlock or a lost connection; the job stays and is repeated.
            logger.error("The mail queue could not be processed (%s).", type(error).__name__)
            failed += 1
            break
        if outcome is None:
            break
        if outcome == DONE:
            done += 1
        else:
            failed += 1
    return done, failed


def _claim():
    """Take the next due job: (id, kind, address, account id, greeting name, reference), or DONE/FAILED if one was
    discarded. The name is personal data and is never logged."""
    now = timezone.now()
    with transaction.atomic():
        job = (
            MailJob.objects.select_for_update(skip_locked=True)
            .filter(next_attempt_at__lte=now)
            .order_by("pk")
            .first()
        )
        if job is None:
            return None
        if job.suppressed or job.kind in RETIRED_KINDS:
            job.delete()
            return DONE
        if job.kind == MailJob.Kind.REGISTRATION and job.created_at < now - registration.JOB_MAX_AGE:
            # A code that arrives nearly expired helps nobody; the person asks for a new one (D-136).
            logger.warning("A registration request waited too long in the queue and was dropped.")
            job.delete()
            return DONE
        if job.attempts >= MAX_ATTEMPTS and job.kind not in RETRY_UNTIL_STALE_KINDS:
            logger.error("A mail job (%s) was given up after %d attempts.", job.kind, job.attempts)
            job.delete()
            return FAILED
        job.attempts += 1
        job.next_attempt_at = now + min(RETRY_DELAY * job.attempts, MAX_RETRY_DELAY)
        job.save(update_fields=["attempts", "next_attempt_at"])
        return job.pk, job.kind, job.address, job.account_id, job.greeting_name, job.reference


def _process_next():
    claimed = _claim()
    if claimed is None or isinstance(claimed, str):
        return claimed
    job_id, kind, address, account_id, greeting_name, reference = claimed
    # Imported here to avoid a module cycle: email_change enqueues notifications through this module.
    from leg_platform.accounts import email_change

    try:
        with transaction.atomic():
            if kind == MailJob.Kind.EMAIL_CHANGE_REQUEST:
                send = email_change.process_request(account_id, address)
            elif kind == MailJob.Kind.SECONDARY_EMAIL_REQUEST:
                send = email_change.process_secondary_request(account_id, address)
            elif kind == MailJob.Kind.EMAIL_CHANGE_NOTICE:
                send = email_change.process_notice(account_id, address, greeting_name)
            elif kind in STAFF_HANDLERS:
                send = STAFF_HANDLERS[kind](reference, address)
            elif kind in ACCOUNT_HANDLERS:
                send = ACCOUNT_HANDLERS[kind](account_id, address, greeting_name)
            elif kind in MailJob.NOTIFICATION_KINDS:
                send = HANDLERS[kind](address, greeting_name)
            else:
                # Requests of persons without an account never get a name (D-068).
                send = HANDLERS[kind](address)
        if send is not None:
            send()
    except Exception as error:
        # Only the class is logged: the message could contain the address or a link. The job
        # was already marked at the claim, so nothing more is written here.
        logger.error("A mail job (%s) failed (%s).", kind, type(error).__name__)
        return FAILED
    MailJob.objects.filter(pk=job_id).delete()
    return DONE


def delete_stale_jobs(now=None):
    """Delete jobs that were never processed; requests hold addresses of persons without accounts.

    A notification belongs to a known account and is kept longer, so that a worker that was
    down for some hours does not lose a security notification; so is a staff mail about a new process (D-155).
    """
    now = now or timezone.now()
    count, _ = (
        MailJob.objects.exclude(kind__in=LONG_KEPT_KINDS)
        .filter(created_at__lt=now - STALE_AFTER)
        .delete()
    )
    notifications, _ = MailJob.objects.filter(
        kind__in=LONG_KEPT_KINDS, created_at__lt=now - NOTIFICATION_STALE_AFTER
    ).delete()
    return count + notifications
