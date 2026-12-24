"""Mails to the staff about new processes (D-155).

One optional address in the management settings (``ManagementSettings.notification_email``) gets one mail per event:

* an application is submitted for the first time (the same rule as the customer's confirmation, D-107: a submission
  after a change or a withdrawal sends none, so change cycles cannot flood the staff mailbox);
* a customer submits a deregistration (also the one that the deletion of an account starts, D-127);
* an account is deleted while its registration at the grid operator was in progress (the staff notice
  ``ApplicationNotice.Kind.ACCOUNT_DELETED``).

The ``queue_*`` functions are called inside the transaction of the change: the job is a row of that transaction, so a
rolled-back change sends nothing. The job holds the staff address, the kind and one object id (``MailJob.reference``),
nothing else; ``compose`` makes the text when the worker sends it.

Content (contributor decision 2026-12-20, option A): the kind of event, the customer number in its display form
("Account 482 915"), small counts, a date and the link to the staff page (from ``INSTANCE_BASE_URL``; the page stays
behind the login and the second factor). Never a name, a postal address, an email address, an IBAN, a metering point
number or a note.
"""

import logging

from django.conf import settings
from django.urls import reverse
from django.utils import formats, timezone, translation
from django.utils.translation import gettext

from leg_platform.accounts import mail_queue
from leg_platform.accounts.emails import absolute_url
from leg_platform.accounts.models import GraphConfiguration, MailJob
from leg_platform.community import grid_operator
from leg_platform.community.models import (
    Application,
    ApplicationMeteringPoint,
    ApplicationNotice,
    Deregistration,
    ManagementSettings,
)
from leg_platform.environment import is_valid_sender_address

logger = logging.getLogger(__name__)
Kind = MailJob.Kind


def recipient():
    """The staff address of the management settings, or an empty string (no mail). Read only: creates no row.

    Checked again against the strict pattern: the raw table face of the administration (D-091) writes without the model
    validators, and a stored value must never reach a mail header unchecked. The sender of the portal is no address
    either (as in ``settings_service.clean_notification_email``)."""
    address = ManagementSettings.objects.filter(id=1).values_list("notification_email", flat=True).first() or ""
    if address and not is_valid_sender_address(address):
        logger.warning("The email for new processes in the management settings is not a valid address; no mail.")
        return ""
    # The sender may have been set to the same address after it was saved here (D-143: nobody reads the sender mailbox).
    sender = GraphConfiguration.objects.filter(id=1).values_list("sender_address", flat=True).first() or ""
    if address and address.lower() == sender.lower():
        logger.warning("The email for new processes in the management settings is the sender of the portal; no mail.")
        return ""
    return address


def _queue(kind, reference):
    address = recipient()
    if not address:
        return False
    mail_queue.enqueue(kind, address, reference=reference)
    return True


def queue_application_submitted(application):
    """Queue the mail about a submitted application; returns whether it was queued (only with an address)."""
    return _queue(Kind.STAFF_APPLICATION_SUBMITTED, application.pk)


def queue_deregistration_submitted(deregistration):
    """Queue the mail about a submitted deregistration; returns whether it was queued."""
    return _queue(Kind.STAFF_DEREGISTRATION_SUBMITTED, deregistration.pk)


def queue_account_deleted(notice):
    """Queue the mail about an account deleted during a registration at the grid operator (the notice ``notice``)."""
    return _queue(Kind.STAFF_ACCOUNT_DELETED, notice.pk)


def _account(person):
    """The customer number in its display form ("Account 482 915"), or None without a number (D-018: never a name)."""
    if person is None or not person.customer_number_id:
        return None
    return str(person)


def _date(value):
    return formats.date_format(value, "SHORT_DATE_FORMAT")


def _link_lines(text, path):
    return [text, absolute_url(path)]


def footer():
    """The plain-text sentence why the staff address gets the mail, in the instance language. Added below the plain text
    only: the HTML frame has its own sentence (``emails.send_staff_notice``), so the HTML says it once."""
    with translation.override(settings.LANGUAGE_CODE):
        return gettext(
        "You receive this email because this address is entered as the email for new processes in the settings of "
        "the management area."
        )


def _application(reference):
    application = Application.objects.select_related("person").filter(pk=reference).first()
    if application is None:
        return None
    account = _account(application.person)
    buildings = application.buildings.count()
    points = ApplicationMeteringPoint.objects.filter(building__application=application).count()
    subject = gettext("New application: %(account)s") % {"account": account} if account else gettext(
        "New application"
    )
    lines = [
        gettext("%(account)s submitted an application.") % {"account": account} if account else gettext(
            "An account submitted an application."
        ),
        "",
        gettext("Buildings: %(count)d") % {"count": buildings},
        gettext("Metering points: %(count)d") % {"count": points},
    ]
    if application.submitted_at is not None:
        lines.append(gettext("Submitted on: %(date)s") % {"date": _date(timezone.localdate(application.submitted_at))})
    lines += [
        "",
        *_link_lines(
            gettext("Open the application in the staff area (after you log in):"),
            reverse("management:processes_application", args=(application.pk,)),
        ),
    ]
    return subject, lines


def _deregistration(reference):
    deregistration = Deregistration.objects.select_related("person").filter(pk=reference).first()
    if deregistration is None:
        return None
    account = _account(deregistration.person)
    subject = gettext("New deregistration: %(account)s") % {"account": account} if account else gettext(
        "New deregistration"
    )
    lines = [
        gettext("%(account)s requested a deregistration.") % {"account": account} if account else gettext(
            "An account requested a deregistration."
        ),
        "",
        gettext("Metering points: %(count)d") % {"count": deregistration.items.count()},
        gettext("Desired date: %(date)s") % {"date": _date(deregistration.desired_date)},
        "",
        *_link_lines(
            gettext("Open the deregistration in the staff area (after you log in):"),
            reverse("management:processes_deregistration", args=(deregistration.pk,)),
        ),
    ]
    return subject, lines


def _account_deleted(reference):
    """Also without the notice (gone with its account): the staff still has to withdraw a registration, so the mail says
    "an account" and leads to the notices."""
    notice = ApplicationNotice.objects.select_related("person").filter(
        pk=reference, kind=ApplicationNotice.Kind.ACCOUNT_DELETED
    ).first()
    account = _account(notice.person) if notice is not None else None
    operator = grid_operator.name()
    # The notice is written in the transaction of the deletion; without it the day of the mail is the best one known.
    deleted_at = notice.created_at if notice is not None else timezone.now()
    subject = gettext("Withdraw a registration: %(account)s") % {"account": account} if account else gettext(
        "Withdraw a registration"
    )
    if account:
        first = gettext(
            "%(account)s was deleted while its registration at the %(operator)s was in progress."
        ) % {"account": account, "operator": operator}
    else:
        first = gettext("An account was deleted while its registration at the %(operator)s was in progress.") % {
            "operator": operator
        }
    lines = [first, gettext("Withdraw the registration at the %(operator)s.") % {"operator": operator}, ""]
    if notice is not None and notice.numbers:
        lines.append(gettext("Metering points: %(count)d") % {"count": len(notice.numbers)})
    lines += [
        gettext("Deleted on: %(date)s") % {"date": _date(timezone.localdate(deleted_at))},
        "",
        *_link_lines(
            gettext("Open the notices in the staff area (after you log in):"), reverse("management:processes_notices")
        ),
    ]
    return subject, lines


_BUILDERS = {
    Kind.STAFF_APPLICATION_SUBMITTED: _application,
    Kind.STAFF_DEREGISTRATION_SUBMITTED: _deregistration,
    Kind.STAFF_ACCOUNT_DELETED: _account_deleted,
}


def compose(kind, reference):
    """``(subject, body)`` of the staff mail in the instance language (without the footer sentence, ``footer``), or None when there is nothing to tell (the
    application or the deregistration is gone meanwhile). Read when the mail is sent: the job holds only ``reference``."""
    with translation.override(settings.LANGUAGE_CODE):
        built = _BUILDERS[kind](reference)
        if built is None:
            return None
        subject, lines = built
        body = "\n".join(lines)
    return subject, body
