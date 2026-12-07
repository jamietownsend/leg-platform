"""SMTP email backend of LEG-Platform (D-143).

``SmtpEmailBackend`` is the backend of ``EMAIL_MODE=smtp`` (stage and production, ``leg_platform.environment``). It
builds on Django's own SMTP backend (``django.core.mail.backends.smtp.EmailBackend``) and adds:

* the connection settings from the environment (``settings.SMTP_DELIVERY``), passed explicitly, so
  that Django's ``EMAIL_*`` settings are never read (Django 6.1 refuses them with ``MAILERS``);
* an encrypted connection only: implicit TLS or STARTTLS, a verifying TLS context (certificate and
  host name, TLS 1.2 or newer), no plain-text fallback, a fixed timeout;
* fail closed before the connection is opened: the sender must be the sender of the E-Mail chapter
  (``GraphConfiguration.sender_address``, D-116), as with Microsoft Graph; no extra header may set From, Sender or
  Reply-To, and Reply-To addresses must be plain addresses (as ``leg_platform.mail``); otherwise no message of the call
  is sent;
* the header ``Auto-Submitted: auto-generated`` (RFC 3834, section 5.2);
* errors without the server's reply: ``SmtpEmailError`` names the exception class and the SMTP
  reply code only, because a reply can repeat the user name, an address or other details. ``_raise_clean``
  raises it with neither ``__cause__`` nor ``__context__`` (also inside Django's ``finally`` blocks), so no traceback
  or reporter reaches the original exception, whose text or attributes can hold the server reply, the recipients or,
  for ``UnicodeEncodeError``, the AUTH string with the password.

``fail_silently`` is deliberately not supported, so that a failed delivery never goes unnoticed.
Messages are never logged; log entries name no address, password, link or token.
"""

import logging
import ssl
from email.utils import parseaddr

from django.conf import settings
from django.core.mail.backends.smtp import EmailBackend
from django.utils.functional import cached_property

from leg_platform.accounts.models import GraphConfiguration
from leg_platform.mail import EmailDeliveryError

logger = logging.getLogger(__name__)

# Applies to the connection and to every SMTP command (smtplib's socket timeout).
SMTP_TIMEOUT_SECONDS = 30
AUTO_SUBMITTED_HEADER = "Auto-Submitted"
AUTO_SUBMITTED_VALUE = "auto-generated"
# Headers that only the backend sets from the message itself (sender check, plain Reply-To).
FORBIDDEN_EXTRA_HEADERS = ("from", "sender", "reply-to")
# OSError: smtplib.SMTPException, ssl.SSLError and socket errors. ValueError: Django's address check and
# UnicodeEncodeError (smtplib encodes the AUTH exchange as ASCII).
DELIVERY_FAILURES = (OSError, ValueError)


class SmtpEmailError(EmailDeliveryError):
    """An email could not be sent by SMTP. The text contains no secret, address or server reply."""


def _detail(error):
    """The exception class and the SMTP reply code of a failure, never the reply or any other text of it."""
    code = getattr(error, "smtp_code", None)
    detail = type(error).__name__
    if isinstance(code, int):
        detail = f"{detail}, reply code {code}"
    return detail


def _failure(detail):
    return f"The SMTP delivery failed ({detail}); the email was not sent."


def _raise_clean(failure):
    """Raise ``failure`` without a chained exception: Python sets ``__context__`` at the raise when another exception is
    being handled or propagating (an ``except`` or ``finally`` block, also of a caller), so it is cleared on the way
    out."""
    try:
        raise failure
    finally:
        failure.__context__ = None
        failure.__cause__ = None


def _plain_address(address):
    """True for one plain address: no display name, no line break (no header can be injected); as leg_platform.mail."""
    if not isinstance(address, str):
        return False
    _, parsed = parseaddr(address)
    return bool(parsed) and parsed == address and "\n" not in address and "\r" not in address


class SmtpEmailBackend(EmailBackend):
    """Django's SMTP backend with the settings of ``SMTP_DELIVERY`` and the checks of D-143."""

    def __init__(self, fail_silently=False, **kwargs):
        delivery = getattr(settings, "SMTP_DELIVERY", None)
        if delivery is None:
            _raise_clean(SmtpEmailError("The SMTP delivery is not configured; no email was sent."))
        if delivery.use_ssl == delivery.use_tls:
            # Exactly one of implicit TLS and STARTTLS; never a plain-text connection (fail closed).
            _raise_clean(SmtpEmailError("The SMTP delivery has no valid encryption setting; no email was sent."))
        # alias=None: no deprecation warning of Django 6.1 for a direct construction (the test send of the
        # administration); every value is given, so no EMAIL_* setting is read. Django 6.0 ignores the argument.
        kwargs.setdefault("alias", None)
        super().__init__(
            host=delivery.host,
            port=delivery.port,
            username=delivery.username,
            password=delivery.password,
            use_tls=delivery.use_tls,
            use_ssl=delivery.use_ssl,
            # fail_silently is not supported: a failure always raises.
            fail_silently=False,
            timeout=SMTP_TIMEOUT_SECONDS,
            # Empty, not None: None would read EMAIL_SSL_KEYFILE / EMAIL_SSL_CERTFILE. No client certificate.
            ssl_keyfile="",
            ssl_certfile="",
            **kwargs,
        )
        # Class and reply code of the last failed send of this call (never the exception or its text), for close().
        self._send_failure = None

    @cached_property
    def ssl_context(self):
        """A verifying context: system trust store, certificate and host name checked, TLS 1.2 or newer.

        The same as Django's context without a client certificate (``ssl.create_default_context()``), stated here so
        that it cannot change unnoticed; never an unverified context.
        """
        context = ssl.create_default_context()
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        return context

    def open(self):
        try:
            return super().open()
        except BaseException as error:
            # Whatever failed, a half-open connection is closed. An unexpected exception is re-raised unchanged.
            self._discard_partial_connection()
            if not isinstance(error, DELIVERY_FAILURES):
                raise
            # With STARTTLS, a server that does not offer it raises SMTPNotSupportedError here, before any AUTH; there
            # is no fallback to plain text.
            failure = self._error(_detail(error))
        _raise_clean(failure)

    def _discard_partial_connection(self):
        """Close a connection that failed while it was opened (best effort; a failure here is not reported)."""
        connection, self._partial_connection = self._partial_connection, None
        if connection is not None:
            try:
                connection.close()
            except Exception:  # noqa: BLE001 - only the socket is closed; nothing to report
                pass

    def close(self):
        failure = None
        try:
            super().close()
        except DELIVERY_FAILURES as error:
            # A failed QUIT after an accepted DATA still raises: the queue sends the job again (at least once, D-038).
            # Django closes in a finally block, so a failed send before it would be lost: both are named.
            detail = _detail(error)
            if self._send_failure is not None:
                detail = f"{self._send_failure}; then QUIT: {detail}"
            failure = self._error(detail)
        if failure is not None:
            _raise_clean(failure)

    def _send(self, email_message):
        try:
            return super()._send(email_message)
        except DELIVERY_FAILURES as error:
            # Only the class and the reply code are kept (for close()); the exception itself goes on unchanged and
            # is cleaned in send_messages.
            self._send_failure = _detail(error)
            raise

    def send_messages(self, email_messages):
        if not email_messages:
            return 0
        self._send_failure = None
        # All messages are checked before the connection is opened.
        sender = GraphConfiguration.load().sender_address
        if not sender:
            _raise_clean(self._refusal("the sender address is not set in the E-Mail chapter of the administration"))
        for message in email_messages:
            if parseaddr(message.from_email)[1].lower() != sender.lower():
                _raise_clean(self._refusal("the sender address differs from the configured sender"))
            if any(name.lower() in FORBIDDEN_EXTRA_HEADERS for name in message.extra_headers):
                _raise_clean(self._refusal("an extra header sets From, Sender or Reply-To"))
            if not all(_plain_address(address) for address in message.reply_to):
                _raise_clean(self._refusal("a Reply-To address is not valid"))
        for message in email_messages:
            if not any(name.lower() == AUTO_SUBMITTED_HEADER.lower() for name in message.extra_headers):
                # An automatic message that answers no email (RFC 3834, section 5.2).
                message.extra_headers[AUTO_SUBMITTED_HEADER] = AUTO_SUBMITTED_VALUE
        failure = None
        try:
            return super().send_messages(email_messages)
        except DELIVERY_FAILURES as error:
            # ValueError: Django refuses an address it cannot encode; its text names the address.
            failure = self._error(_detail(error))
        _raise_clean(failure)

    @staticmethod
    def _refusal(reason):
        text = f"The email was refused: {reason} (D-143); no email was sent."
        logger.warning(text)
        return SmtpEmailError(text)

    @staticmethod
    def _error(detail):
        text = _failure(detail)
        logger.error(text)
        return SmtpEmailError(text)
