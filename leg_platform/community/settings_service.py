"""Changing the management settings, with history for sender address, country and identifier (D-077) and for the
email for new processes (D-155)."""

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils.translation import gettext_lazy as _

from leg_platform.accounts import security_log
from leg_platform.accounts.models import GraphConfiguration, SecurityEvent, validate_sender_address
from leg_platform.community import history
from leg_platform.community.application_common import staff_actor
from leg_platform.community.history import HistoryEvent
from leg_platform.community.models import ManagementSettings

SENDER_FIELDS = (
    "sender_street",
    "sender_house_number",
    "sender_address_addition",
    "sender_postal_code",
    "sender_town",
)
EDITABLE_FIELDS = ("country_code", "identifier", "warning_threshold_percent", *SENDER_FIELDS)


def update(values, actor):
    """Save ``values`` (exactly ``EDITABLE_FIELDS``) and write the history; returns the recorded events."""
    if set(values) != set(EDITABLE_FIELDS):
        raise ValueError("The settings need exactly the editable fields.")
    events = []
    with transaction.atomic():
        ManagementSettings.objects.get_or_create(id=1)
        row = ManagementSettings.objects.select_for_update().get(id=1)
        before = {name: getattr(row, name) for name in EDITABLE_FIELDS}
        for name in EDITABLE_FIELDS:
            setattr(row, name, values[name])
        row.full_clean()
        row.save()
        if any(before[name] != values[name] for name in SENDER_FIELDS):
            history.record(
                row, HistoryEvent.SENDER_ADDRESS_CHANGED, actor,
                {"old": {n: before[n] for n in SENDER_FIELDS}, "new": {n: values[n] for n in SENDER_FIELDS}},
            )
            events.append(HistoryEvent.SENDER_ADDRESS_CHANGED)
        for name, event in (
            ("country_code", HistoryEvent.COUNTRY_CHANGED),
            ("identifier", HistoryEvent.IDENTIFIER_CHANGED),
        ):
            if before[name] != values[name]:
                history.record(row, event, actor, {"old": before[name], "new": values[name]})
                events.append(event)
    return events


def accept_sender_suggestion(suggestion, actor):
    """Record the acceptance only; the fields are saved with "Save", which writes ``SENDER_ADDRESS_CHANGED``."""
    with transaction.atomic():
        ManagementSettings.objects.get_or_create(id=1)
        row = ManagementSettings.objects.select_for_update().get(id=1)
        history.record(
            row, HistoryEvent.SENDER_SUGGESTION_ACCEPTED, actor, {"suggested": list(suggestion.as_tuple())}
        )


def dismiss_sender_suggestion(signature, actor=None):
    """Remember the dismissal for the sender address as it is, and record it."""
    with transaction.atomic():
        ManagementSettings.objects.get_or_create(id=1)
        row = ManagementSettings.objects.select_for_update().get(id=1)
        row.sender_suggestion_dismissed_for = signature
        row.save(update_fields=["sender_suggestion_dismissed_for", "updated_at"])
        history.record(row, HistoryEvent.SENDER_SUGGESTION_DISMISSED, actor)


SAME_AS_SENDER = _(
    "Enter an address other than the sender of the portal. Nobody reads the sender mailbox."
)


def clean_notification_email(value):
    """The cleaned email for new processes (stripped; empty allowed) or ``ValidationError``: one plain address in the
    strict sender pattern (the model validators; no display name, no list, no line break) and never the sender of the
    portal (D-143: nobody reads the sender mailbox)."""
    value = (value or "").strip()
    # The project's message first, so that one wrong entry shows one message (Django's validator would add its own).
    validate_sender_address(value)
    value = ManagementSettings._meta.get_field("notification_email").clean(value, None)
    sender = GraphConfiguration.objects.filter(id=1).values_list("sender_address", flat=True).first() or ""
    if value and value.lower() == sender.lower():
        raise ValidationError(SAME_AS_SENDER, code="same_as_sender")
    return value


def set_notification_email(value, actor):
    """Store the email for new processes (D-155; empty: no mail) for an active staff account; returns whether it changed.

    Checked again here (``clean_notification_email``). History ``notification_email_changed`` without the address (the
    history holds no email address, ``history.PROTECTED_DETAIL_KEYS``); only whether one is set now. Also the security
    event ``staff_notification_email_changed`` (actor only, no address): the change redirects the mails about every new
    process, like the log notification (``log_notification_changed``, D-120)."""
    staff = staff_actor(actor)
    value = clean_notification_email(value)
    with transaction.atomic():
        ManagementSettings.objects.get_or_create(id=1)
        row = ManagementSettings.objects.select_for_update().get(id=1)
        if row.notification_email == value:
            return False
        row.notification_email = value
        row.save(update_fields=["notification_email", "updated_at"])
        history.record(row, HistoryEvent.NOTIFICATION_EMAIL_CHANGED, staff, {"set": bool(value)})
        security_log.record(SecurityEvent.Event.STAFF_NOTIFICATION_EMAIL_CHANGED, actor=staff)
    return True
