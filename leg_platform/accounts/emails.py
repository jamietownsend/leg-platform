"""Emails of the account functions (docs/ARCHITECTURE.md, "Email").

Sent through Django's email framework (the configured backend decides about delivery, D-006, D-028),
as plain text with the fixed HTML frame as alternative (D-137, ``mail_frame``), in the instance's default language. Links are built from the canonical base URL of
the instance configuration, never from the request (docs/SECURITY.md, section 4). Neither messages
nor tokens are logged.
"""

import math
from datetime import date, timedelta

from django.conf import settings
from django.core.mail import EmailMessage, EmailMultiAlternatives
from django.urls import reverse
from django.utils import formats, translation
from django.utils.translation import gettext, gettext_lazy

from leg_platform.accounts import code_mail, email_texts, greeting, mail_addresses, mail_frame
from leg_platform.accounts.models import EmailText
from leg_platform.accounts.portal_settings import portal_values

Key = EmailText.Key


def absolute_url(path):
    """Return the link for a path of the application, built from the instance configuration."""
    return f"{settings.INSTANCE_BASE_URL}{path}"


def send_sign_in_changed(address, greeting_name=""):
    _send(address, Key.SIGN_IN_CHANGED, {}, greeting_name)


def send_method_return(address, token, greeting_name=""):
    _send(address, Key.METHOD_RETURN, {
        "reset_url": absolute_url(reverse("accounts:method_return_verify", kwargs={"token": token})),
        "lifetime_hours": "24",
    }, greeting_name)


def send_recovery_guidance(address):
    _send(address, Key.RECOVERY_GUIDANCE, {})


def _values(specific, key=None, greeting_name=""):
    # The portal name is re-checked for control characters when read, so it cannot inject a header (D-073).
    portal = portal_values()
    values = {
        "instance_name": portal.name,
        "contact_url": portal.website_url or "",
        "privacy_url": portal.privacy_url or "",
        "login_url": absolute_url(reverse("accounts:login")),
        **specific,
    }
    # Only emails that offer the greeting placeholder get a value (no name can reach another email,
    # D-068); the deleted-account notice is always neutral, also in preview and test. Run with the email's language active.
    if key is not None and any(
        placeholder.name == email_texts.GREETING.name
        for placeholder in email_texts.DEFINITIONS[key].placeholders
    ):
        if key == Key.ACCOUNT_DELETED:
            greeting_name = ""
        values[email_texts.GREETING.name] = greeting.render(greeting_name)
    return values


def _send(address, key, values, greeting_name=""):
    """Send the email; ``values`` holds this email's specific placeholders, ``greeting_name`` the cleaned stored name (D-068)."""
    with translation.override(settings.LANGUAGE_CODE):
        subject, body = email_texts.render(key, _values(values, key, greeting_name))
    _deliver(address, subject, body)


def _deliver(address, subject, body, html=None, framed=True):
    """Send one email. ``body`` is the plain text; unless ``html`` is given or ``framed`` is False, the text is
    embedded into the HTML frame of the system emails (D-137) and sent as the HTML alternative."""
    _message(address, subject, body, html, framed).send(fail_silently=False)


def _message(address, subject, body, html=None, framed=True, logo=True):
    """The message of ``_deliver``, built (database reads included) but not sent. ``logo=False``: the frame shows the
    name instead of the logo (``mail_frame.build_html``)."""
    if html is None and framed:
        html = mail_frame.build_html(subject, body, logo=logo)
    # An automatic message that answers no email (RFC 3834, section 5.2).
    message_class = EmailMultiAlternatives if html else EmailMessage
    message = message_class(
        subject=subject,
        body=body,
        from_email=mail_addresses.sender(),
        to=[address],
        headers={"Auto-Submitted": "auto-generated"},
    )
    if html:
        message.attach_alternative(html, "text/html")
    return message


# The personal links of a preview and of a test email carry a token that does not exist.
EXAMPLE_TOKEN = "x" * 43
_SAMPLE_LINK_VIEWS = {
    email_texts.VERIFICATION_URL: "accounts:registration_verify",
    email_texts.RESET_URL: "accounts:password_reset_verify",
    email_texts.EMAIL_CHANGE_URL: "accounts:email_change_verify",
    email_texts.STOP_URL: "accounts:email_change_stop_verify",
    email_texts.TWO_FACTOR_RESET_URL: "accounts:two_factor_reset_verify",
}


def _sample_values(key, greeting_name=""):
    specific = {}
    for placeholder in email_texts.DEFINITIONS[key].placeholders:
        if placeholder is email_texts.LIFETIME_HOURS:
            specific[placeholder.name] = "24"
        elif placeholder is email_texts.LIFETIME_DAYS:
            specific[placeholder.name] = "7"
        elif placeholder is email_texts.CODE:
            specific[placeholder.name] = "123456"
        elif placeholder is email_texts.LIFETIME_MINUTES:
            specific[placeholder.name] = "15"
        elif placeholder is email_texts.DELETION_DATE:
            with translation.override(settings.LANGUAGE_CODE):
                specific[placeholder.name] = formats.date_format(date(2026, 12, 31), "SHORT_DATE_FORMAT")
        elif placeholder in _SAMPLE_LINK_VIEWS:
            specific[placeholder.name] = absolute_url(
                reverse(_SAMPLE_LINK_VIEWS[placeholder], kwargs={"token": EXAMPLE_TOKEN})
            )
    return _values(specific, key, greeting_name)


def preview(key, subject, body):
    """Return the subject and body as they would be sent, with example links and the example greeting name (D-039, D-068)."""
    with translation.override(settings.LANGUAGE_CODE):
        return email_texts.compose(key, subject, body, _sample_values(key, greeting.EXAMPLE_NAME))


def send_test(address, key, subject, body, greeting_name=""):
    """Send the given text with example links to the administrator's address (D-039).

    ``greeting_name`` is the administrator's own cleaned name (D-068): the real greeting rule applies.
    """
    with translation.override(settings.LANGUAGE_CODE):
        subject, body = email_texts.compose(
            key, subject, body, _sample_values(key, greeting_name)
        )
        notice = gettext("This is a test email. The personal link in it does not work.")
        subject = f"[{gettext('Test')}] {subject}"
    _deliver(address, subject, f"{notice}\n\n{body}")


def send_log_notification(address, notices):
    """The notice of the log menu (D-120): time, severity and source label, and one fixed sentence. No log line, no
    text of an event, no dump, no file name and no personal data."""
    from datetime import datetime

    from django.utils import timezone

    from leg_platform import log_menu

    severities = {notice["severity"] for notice in notices}
    high = bool(severities & {"error", "critical"})
    with translation.override(settings.LANGUAGE_CODE):
        subject = gettext("Log notice")
        lines = [log_menu.HIGH_SEVERITY_SENTENCE if high else log_menu.NOTICE_SENTENCE, ""]
        for notice in notices:
            when = timezone.localtime(datetime.fromisoformat(notice["time"])).strftime("%d.%m.%Y %H:%M")
            label = log_menu.source_label(notice["source"])
            lines.append(f"{when} | {notice['severity']} | {label}")
    _deliver(address, subject, "\n".join(lines))


def send_staff_notice(address, subject, body, footer=""):
    """A mail to the staff address about a new process (D-155). Subject and body are made by
    ``community.staff_notifications.compose`` in the instance language: the kind, the customer number, small counts, a
    date and the link to the staff page; never a name, an address, an email address, an IBAN, a metering point number or
    a note. Fixed texts (not editable, D-039 is for the mails to customers). The HTML footer says why the staff address
    gets it, not "your account"; ``footer`` (the same reason as plain text) goes below the plain text only, so the HTML
    says it once."""
    reason = gettext_lazy(
        "You are receiving this email because this address is entered as the email for new processes at %(name)s."
    )
    html = mail_frame.build_html(subject, body, reason=reason)
    _deliver(address, subject, f"{body}\n\n{footer}" if footer else body, html=html)


def _finding_block(notice):
    """One advisory as a labelled block (DESIGN section 8: the link alone on its line). No personal data (D-145)."""
    names = [notice["advisory"], *[a for a in notice.get("aliases", []) if a.startswith("CVE-")]]
    score = notice.get("score")
    if score is not None:
        score_line = gettext("Severity score: %(score)s of 10") % {"score": score}
    else:
        score_line = gettext("Severity score: none yet")
    if notice.get("line_fix"):
        update_line = gettext("Update: %(version)s") % {"version": notice["line_fix"]}
    else:
        update_line = gettext("Update: none that can be installed automatically")
    if not notice.get("kev_known", True):
        kev_line = gettext("Known to be exploited: unknown")
    elif notice.get("kev"):
        kev_line = gettext("Known to be exploited: yes")
    else:
        kev_line = gettext("Known to be exploited: no")
    lines = [
        gettext("Package: %(package)s %(installed)s") % {"package": notice["package"], "installed": notice["installed"]},
        gettext("Advisory: %(advisory)s") % {"advisory": ", ".join(names)},
        score_line,
        update_line,
        kev_line,
        gettext("Details:"),
        f"https://osv.dev/vulnerability/{notice['advisory']}",
    ]
    if notice.get("lock_failed"):
        lines.append(gettext(
            "The automatic lock is switched on but not set up on this server: the portal was not locked."
        ))
    return "\n".join(lines)


def send_vulnerability_notice(address, notices):
    """The warnings about vulnerabilities of the installed packages (D-145): one paragraph per kind, then one labelled
    block per advisory. Package names, versions, advisory IDs and scores only."""
    from leg_platform.accounts.models import SecurityWatch
    from leg_platform.vulnerabilities import watch

    lock_on = SecurityWatch.load().lock_when_exploited
    order = (watch.URGENT, watch.PATCH, watch.INFO, watch.CHECK_FAILED)
    kinds = {notice["category"] for notice in notices}
    with translation.override(settings.LANGUAGE_CODE):
        sentences = {
            watch.URGENT: " ".join([
                gettext(
                    "Urgent: a severe vulnerability affects installed software and there is no update that can be "
                    "installed automatically. Install an update by hand as soon as one appears (operating guide "
                    "docs/DEPLOYMENT.md, section 12.3)."
                ),
                gettext("The automatic lock is on: if the vulnerability is known to be exploited, the portal is locked.")
                if lock_on else gettext("The automatic lock is off: the portal stays online."),
            ]),
            watch.PATCH: gettext(
                "A severe vulnerability affects installed software. An update is available. If the automatic update "
                "is set up, it is installed within an hour and you receive an email with the result. If no such "
                "email arrives, install it by hand (operating guide docs/DEPLOYMENT.md, section 12.3)."
            ),
            watch.INFO: gettext(
                "A vulnerability below the severe threshold affects installed software. You need to do nothing; the "
                "update comes with the next regular update."
            ),
            watch.CHECK_FAILED: gettext(
                "The check for published vulnerabilities has not succeeded for 24 hours. The portal stays online. "
                "Usually the internet connection of the server to OSV.dev is missing; the check runs again every "
                "hour. If it keeps failing, check the application log on the server."
            ),
        }
        if watch.URGENT in kinds:
            subject = gettext("Urgent: severe vulnerability without an update")
        elif watch.PATCH in kinds:
            subject = gettext("Severe vulnerability: update available")
        elif watch.INFO in kinds:
            subject = gettext("Vulnerability notice")
        else:
            subject = gettext("Check for vulnerabilities failed")
        paragraphs = []
        for kind in order:
            chosen = [notice for notice in notices if notice["category"] == kind]
            if not chosen:
                continue
            paragraphs.append(sentences[kind])
            if kind != watch.CHECK_FAILED:
                paragraphs += [_finding_block(notice) for notice in chosen]
    _deliver(address, subject, "\n\n".join(paragraphs))


def send_security_lock(address, cause, actor=None):
    """The lock mail (D-145): sent before the services stop. The cause and the way back."""
    security_lock_message(address, cause, actor).send(fail_silently=False)


def security_lock_message(address, cause, actor=None):
    """The lock mail, built but not sent: ``watch.request_lock`` sends it with a hard deadline (security review M-1)."""
    with translation.override(settings.LANGUAGE_CODE):
        subject = gettext("Urgent: the portal is being locked")
        if cause.get("kind") == "automatic":
            reason = gettext(
                "Cause: %(package)s %(installed)s, %(advisory)s, severity score %(score)s of 10, known to be "
                "exploited (CISA). No update could be installed automatically."
            ) % {
                "package": cause["package"], "installed": cause["installed"],
                "advisory": ", ".join([cause["advisory"], *[a for a in cause.get("aliases", []) if a.startswith("CVE-")]]),
                "score": cause["score"],
            }
        else:
            reason = gettext(
                "%(user)s locked the portal by hand (emergency lock on the page «Security updates»)."
            ) % {"user": getattr(actor, "email", "") or "-"}
        steps = "\n".join([
            gettext("How to unlock the portal:"),
            gettext("1. Sign in to the server over SSH."),
            gettext("2. If a vulnerability is the cause: install the update (operating guide docs/DEPLOYMENT.md, "
                    "section 12.6)."),
            gettext("3. Run: sudo leg-unlock"),
            gettext("A false alarm: sudo leg-unlock --accept-advisory <ID>"),
            gettext("The unlock refuses while an installed package still has a severe vulnerability."),
        ])
        body = "\n\n".join([
            gettext("Nobody can sign in or use the portal now. The portal sends no emails and runs no imports. All "
                    "data is kept."),
            reason,
            steps,
        ])
    # The portal is locked right after this mail: its logo address would answer 503 when the mail is opened (D-148).
    return _message(address, subject, body, logo=False)


def send_security_update(address, result, step, package, installed, target, advisories):
    """The result of the automatic patch update (D-145): what, why, result. Package, versions and advisory IDs only."""
    with translation.override(settings.LANGUAGE_CODE):
        steps = {
            "disk": gettext("not enough free disk space"),
            "copy": gettext("copying the software"),
            "install": gettext("downloading and installing the update"),
            "pip-check": gettext("checking the installed packages"),
            "version": gettext("checking the installed version"),
            "check-deploy": gettext("checking the configuration"),
            "migrate-check": gettext("checking the database"),
            "switch": gettext("switching to the new software"),
            "login-page": gettext("the login page did not answer"),
            "interrupted": gettext("the update was interrupted"),
        }
        step_text = steps.get(step, "-")
        manual = gettext(
            "The update is not tried again. Install it by hand (operating guide docs/DEPLOYMENT.md, section 12.7); "
            "the vulnerability is open until then."
        )
        results = {
            "succeeded": gettext("The update was installed; the portal runs with it."),
            "installed-locked": gettext(
                "The update was installed; the portal stays locked until you run sudo leg-unlock on the server."
            ),
            "failed": gettext("The update failed (%(step)s). Nothing was changed; the old version runs.")
            % {"step": step_text} + " " + manual,
            "rolled-back": gettext(
                "The new version did not work (%(step)s). The old version was restored and runs."
            ) % {"step": step_text} + " " + manual,
            "rollback-failed": gettext(
                "The new version did not work (%(step)s) and the old version could not be started again. Sign in to "
                "the server now (operating guide docs/DEPLOYMENT.md, section 12.7)."
            ) % {"step": step_text},
        }
        if result in ("succeeded", "installed-locked"):
            subject = gettext("Security update installed: %(package)s") % {"package": package}
        else:
            subject = gettext("Security update failed: %(package)s") % {"package": package}
        body = "\n\n".join([
            gettext("What: %(package)s %(installed)s to %(target)s (small security update).") % {
                "package": package, "installed": installed, "target": target},
            gettext("Reason: severe vulnerability %(advisories)s.") % {"advisories": ", ".join(advisories)},
            gettext("Result: %(result)s") % {"result": results[result]},
        ])
    _deliver(address, subject, body)


def graph_test_message(address, sender_address):
    """The test email of the Microsoft Graph configuration (D-006), without a secret; sent by the administration with GraphEmailBackend."""
    with translation.override(settings.LANGUAGE_CODE):
        subject = gettext("Test email of the Microsoft Graph configuration")
        body = gettext(
            "This is a test email of the Microsoft Graph email delivery. No action is needed."
        )
    return EmailMessage(subject=subject, body=body, from_email=sender_address, to=[address])


def smtp_test_message(address, sender_address):
    """The test email of the SMTP delivery (D-143), without a secret; sent by the administration with
    SmtpEmailBackend."""
    with translation.override(settings.LANGUAGE_CODE):
        subject = gettext("Test email of the SMTP delivery")
        body = gettext("This is a test email of the SMTP email delivery. No action is needed.")
    return EmailMessage(subject=subject, body=body, from_email=sender_address, to=[address])


def send_registration_code(address, code, lifetime: timedelta):
    """Send the confirmation code of a registration (D-136): HTML with a plain text variant, the code also in the subject.

    The code reaches this function only from the worker's memory; it is stored and logged nowhere.
    """
    key = Key.REGISTRATION_VERIFICATION
    with translation.override(settings.LANGUAGE_CODE):
        values = _values({"code": code, "lifetime_minutes": str(int(lifetime.total_seconds() // 60))}, key)
        subject, body = email_texts.render(key, values)
        privacy_label = gettext("Privacy notice:")
        contact_label = gettext("Questions or problems:")
        html = code_mail.build_html(
            language=settings.LANGUAGE_CODE,
            instance_name=values["instance_name"],
            code=code,
            body=body,
            privacy_url=values["privacy_url"],
            contact_url=values["contact_url"],
            privacy_label=privacy_label,
            contact_label=contact_label,
        )
        footer = code_mail.footer_lines(values["privacy_url"], values["contact_url"], privacy_label, contact_label)
    text = body.rstrip() + ("\n\n" + "\n".join(footer) if footer else "") + "\n"
    _deliver(address, subject, text, html=html)


def send_invitation(address, raw_token, lifetime: timedelta):
    """Send the registration link to a person invited by staff (D-087); the text has no name or account data."""
    _send(
        address,
        Key.INVITATION,
        {
            "verification_url": absolute_url(
                reverse("accounts:registration_verify", kwargs={"token": raw_token})
            ),
            "lifetime_days": str(math.ceil(lifetime.total_seconds() / 86400)),
        },
    )


def send_registration_existing_account(address):
    """Tell the owner of an address that someone tried to register it; no link, no reply requested (third parties can trigger it)."""
    _send(address, Key.REGISTRATION_EXISTING_ACCOUNT, {})


def send_password_reset(address, raw_token, lifetime: timedelta):
    """Send the link with which the owner of an account chooses a new password."""
    _send(
        address,
        Key.PASSWORD_RESET,
        {
            "reset_url": absolute_url(
                reverse("accounts:password_reset_verify", kwargs={"token": raw_token})
            ),
            "lifetime_hours": str(math.ceil(lifetime.total_seconds() / 3600)),
        },
    )


def send_password_changed(address, greeting_name=""):
    """Tell the owner that the password was changed; contains no link (docs/SECURITY.md)."""
    _send(address, Key.PASSWORD_CHANGED, {}, greeting_name)


def send_email_change_verification(address, raw_token, lifetime: timedelta):
    """Send the single-use link that verifies the proposed address."""
    _send(
        address,
        Key.EMAIL_CHANGE_VERIFICATION,
        {
            "email_change_url": absolute_url(
                reverse("accounts:email_change_verify", kwargs={"token": raw_token})
            ),
            "lifetime_hours": str(math.ceil(lifetime.total_seconds() / 3600)),
        },
    )


def send_email_change_existing_account(address):
    """Notify the target address that an email change was attempted; no reply is requested."""
    _send(address, Key.EMAIL_CHANGE_EXISTING_ACCOUNT, {})


def send_email_changed(address, greeting_name=""):
    """Notify the former address that the account email changed; contains no link."""
    _send(address, Key.EMAIL_CHANGED, {}, greeting_name)


def send_secondary_email_changed(address, greeting_name=""):
    """Tell every address that the second address was added or removed; no link."""
    _send(address, Key.SECONDARY_EMAIL_CHANGED, {}, greeting_name)


def send_session_ended_wrong_codes(address, greeting_name=""):
    """Tell every address that a session was ended after wrong codes; contains no link."""
    _send(address, Key.SESSION_ENDED_WRONG_CODES, {}, greeting_name)


def send_all_sessions_ended(address, greeting_name=""):
    """Tell every address that all sessions were ended after wrong entries; contains no link."""
    _send(address, Key.ALL_SESSIONS_ENDED, {}, greeting_name)


def send_two_factor_enabled(address, greeting_name=""):
    """Tell the owner that two-factor authentication was set up; contains no link."""
    _send(address, Key.TWO_FACTOR_ENABLED, {}, greeting_name)


def send_two_factor_disabled(address, greeting_name=""):
    """Tell the owner that two-factor authentication was removed; contains no link."""
    _send(address, Key.TWO_FACTOR_DISABLED, {}, greeting_name)


def send_recovery_codes_renewed(address, greeting_name=""):
    """Tell the owner that new recovery codes were created; contains no link."""
    _send(address, Key.RECOVERY_CODES_RENEWED, {}, greeting_name)


def send_recovery_code_used(address, greeting_name=""):
    """Tell the owner that a recovery code was used to log in; contains no link."""
    _send(address, Key.RECOVERY_CODE_USED, {}, greeting_name)


def send_code_attempts_warning(address, greeting_name=""):
    """Tell the owner that many wrong codes were entered after the correct password."""
    _send(address, Key.CODE_ATTEMPTS_WARNING, {}, greeting_name)


def send_two_factor_reset_link(address, raw_token, lifetime: timedelta, greeting_name=""):
    """Send the link with which the owner confirms the removal of the second factor (D-004)."""
    _send(
        address,
        Key.TWO_FACTOR_RESET_LINK,
        {
            "two_factor_reset_url": absolute_url(
                reverse("accounts:two_factor_reset_verify", kwargs={"token": raw_token})
            ),
            "lifetime_hours": str(math.ceil(lifetime.total_seconds() / 3600)),
        },
        greeting_name,
    )


def send_two_factor_reset(address, greeting_name=""):
    """Tell the owner that the second factor was reset; contains no link."""
    _send(address, Key.TWO_FACTOR_RESET, {}, greeting_name)


def send_secondary_email_verification(address, raw_token, lifetime: timedelta):
    """Send the single-use link that confirms a requested second address (D-059)."""
    _send(
        address,
        Key.SECONDARY_EMAIL_VERIFICATION,
        {
            "email_change_url": absolute_url(
                reverse("accounts:email_change_verify", kwargs={"token": raw_token})
            ),
            "lifetime_hours": str(math.ceil(lifetime.total_seconds() / 3600)),
        },
    )


def send_email_change_notice(address, raw_token, lifetime: timedelta, greeting_name=""):
    """Tell an address of the account that a change was requested, with the link that stops it
    without a login (D-059)."""
    _send(
        address,
        Key.EMAIL_CHANGE_NOTICE,
        {
            "stop_url": absolute_url(
                reverse("accounts:email_change_stop_verify", kwargs={"token": raw_token})
            ),
            "lifetime_hours": str(math.ceil(lifetime.total_seconds() / 3600)),
        },
        greeting_name,
    )


def send_account_deleted(address):
    """Tell an address of the account that the account was deleted; contains no link (D-059).

    Always the neutral greeting: no name of a deleted account is stored or used (D-068).
    """
    _send(address, Key.ACCOUNT_DELETED, {})


# Onboarding of customers (D-103): the text carries no address, IBAN or metering point number, only the greeting and
# the link to the login page (``{login_url}``, built from the instance configuration).


def send_application_submitted(address, greeting_name=""):
    """Confirm the submission of an application."""
    _send(address, Key.APPLICATION_SUBMITTED, {}, greeting_name)


def send_application_reminder(address, greeting_name="", deletion_date=None):
    """Remind the customer that an application is not completed. ``deletion_date`` (a date or None) is the day the
    paused application is deleted if nothing changes; without it the text says "after some time"."""
    values = {}
    if deletion_date is not None:
        with translation.override(settings.LANGUAGE_CODE):
            values["deletion_date"] = formats.date_format(deletion_date, "SHORT_DATE_FORMAT")
    else:
        values["deletion_date"] = ""
    _send(address, Key.APPLICATION_REMINDER, values, greeting_name)


def send_application_rolled_back(address, greeting_name=""):
    """Tell the customer that an application was rolled back and its details deleted."""
    _send(address, Key.APPLICATION_ROLLED_BACK, {}, greeting_name)


def send_contract_reminder(address, greeting_name=""):
    """Remind the customer to approve the contract."""
    _send(address, Key.CONTRACT_REMINDER, {}, greeting_name)


def send_contract_rolled_back(address, greeting_name=""):
    """Tell the customer that an application was rolled back because the contract was not approved in time."""
    _send(address, Key.CONTRACT_ROLLED_BACK, {}, greeting_name)


def send_bank_connection_missing(address, greeting_name=""):
    """Ask for the bank or postal account that a feed-in needs."""
    _send(address, Key.BANK_CONNECTION_MISSING, {}, greeting_name)


def send_deregistration_submitted(address, greeting_name=""):
    """Confirm a deregistration request."""
    _send(address, Key.DEREGISTRATION_SUBMITTED, {}, greeting_name)


def send_deregistration_effective(address, greeting_name=""):
    """Tell the customer that a deregistration has taken effect."""
    _send(address, Key.DEREGISTRATION_EFFECTIVE, {}, greeting_name)


def send_iban_changed(address, greeting_name=""):
    """Tell every address of the account that the IBAN was changed; the IBAN itself is never in the text."""
    _send(address, Key.IBAN_CHANGED, {}, greeting_name)


def send_operator_confirmation_lapsed(address, greeting_name=""):
    """Tell a staff account that an application was rolled back because the grid operator's confirmation is missing."""
    _send(address, Key.OPERATOR_CONFIRMATION_LAPSED, {}, greeting_name)


def send_application_rejected(address, greeting_name=""):
    """Tell the customer that the LEG did not accept the application (the details were deleted, the account stays)."""
    _send(address, Key.APPLICATION_REJECTED, {}, greeting_name)


def send_application_rejected_operator(address, greeting_name=""):
    """Tell the customer that the grid operator did not accept the application."""
    _send(address, Key.APPLICATION_REJECTED_OPERATOR, {}, greeting_name)