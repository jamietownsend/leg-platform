"""Tests of the SMTP delivery (D-143) and of the E-Mail chapter in each EMAIL_MODE.

No test opens a network connection: ``smtplib.SMTP``, ``smtplib.SMTP_SSL`` and the host name lookup of Django's SMTP
backend are replaced by mocks. Addresses use reserved domains only (RFC 2606).
"""

import re
import smtplib
import socket
import ssl
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

import django
from django.contrib.messages import get_messages
from django.contrib.messages.constants import ERROR, SUCCESS
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils.translation import gettext, override

from leg_platform.accounts.models import GraphConfiguration, SecurityEvent
from leg_platform.accounts.tests.helpers import VerifiedClient, create_active_user, instance_mail_addresses
from leg_platform.environment import SmtpDelivery
from leg_platform.mail import EmailDeliveryError
from leg_platform.smtp_mail import SMTP_TIMEOUT_SECONDS, SmtpEmailBackend, SmtpEmailError

SENDER = "noreply@portal.example.org"
RECIPIENT = "tester@example.org"
ADMIN_ADDRESS = "system.admin@example.org"
# Test values only; not secrets of any environment.
SMTP_USERNAME = "portal-sender@example.org"
SMTP_PASSWORD = "test-smtp-password-value"
SERVER_REPLY_SECRET = "server-reply-with-test-smtp-password-value"


def delivery(security="starttls"):
    return SmtpDelivery(
        host="smtp.example.org",
        port=465 if security == "ssl" else 587,
        security=security,
        username=SMTP_USERNAME,
        password=SMTP_PASSWORD,
    )


def configured_backend():
    """The settings of EMAIL_MODE=smtp: MAILERS from Django 6.1 on, EMAIL_BACKEND before (leg_platform/settings.py)."""
    path = "leg_platform.smtp_mail.SmtpEmailBackend"
    if django.VERSION >= (6, 1):
        return override_settings(MAILERS={"default": {"BACKEND": path}})
    return override_settings(EMAIL_BACKEND=path)


def german(message_id):
    """Return the Swiss German text of an English message ID, as the users see it (de-ch)."""
    with override("de-ch"):
        return gettext(message_id)


class SmtpTestCase(TestCase):
    """Replaces the SMTP classes and the host name lookup; nothing leaves the process."""

    def setUp(self):
        patcher = mock.patch("smtplib.SMTP")
        self.smtp = patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch("smtplib.SMTP_SSL")
        self.smtp_ssl = patcher.start()
        self.addCleanup(patcher.stop)
        # Django passes socket.getfqdn() as local_hostname; that lookup can query DNS.
        patcher = mock.patch("django.core.mail.backends.smtp.DNS_NAME")
        self.dns_name = patcher.start()
        self.dns_name.get_fqdn.return_value = "worker.example.org"
        self.addCleanup(patcher.stop)

    @property
    def connection(self):
        return self.smtp.return_value

    @property
    def ssl_connection(self):
        return self.smtp_ssl.return_value


@override_settings(SMTP_DELIVERY=delivery())
@instance_mail_addresses(sender_address=SENDER)
class SmtpEmailBackendTests(SmtpTestCase):
    def send(self, *messages, **options):
        return SmtpEmailBackend(**options).send_messages(list(messages))

    def assert_unchained(self, error):
        """No traceback or reporter can reach the original exception (server reply, recipients, AUTH string)."""
        self.assertIsNone(error.__cause__)
        self.assertIsNone(error.__context__)
        self.assertIsInstance(error, EmailDeliveryError)

    def message(self, to=(RECIPIENT,), **kwargs):
        sender = kwargs.pop("from_email", SENDER)
        return mail.EmailMessage("Subject", "Body text with a link", sender, list(to), **kwargs)

    def sent_bytes(self, connection=None):
        connection = connection or self.connection
        args = connection.sendmail.call_args.args
        return args[0], args[1], args[2]

    def test_starttls_connects_encrypts_logs_in_and_sends(self):
        backend = SmtpEmailBackend()
        self.assertEqual(backend.send_messages([self.message()]), 1)

        self.smtp.assert_called_once_with(
            "smtp.example.org", 587, local_hostname="worker.example.org", timeout=SMTP_TIMEOUT_SECONDS
        )
        self.smtp_ssl.assert_not_called()
        self.connection.starttls.assert_called_once_with(context=backend.ssl_context)
        self.connection.login.assert_called_once_with(SMTP_USERNAME, SMTP_PASSWORD)
        calls = [call[0] for call in self.connection.method_calls]
        self.assertLess(calls.index("starttls"), calls.index("login"))
        self.assertLess(calls.index("login"), calls.index("sendmail"))
        sender, recipients, _content = self.sent_bytes()
        self.assertEqual((sender, recipients), (SENDER, [RECIPIENT]))
        self.connection.quit.assert_called_once_with()

    @override_settings(SMTP_DELIVERY=delivery(security="ssl"))
    def test_ssl_uses_implicit_tls_with_the_verifying_context(self):
        backend = SmtpEmailBackend()
        self.assertEqual(backend.send_messages([self.message()]), 1)

        self.smtp.assert_not_called()
        self.smtp_ssl.assert_called_once_with(
            "smtp.example.org",
            465,
            local_hostname="worker.example.org",
            timeout=SMTP_TIMEOUT_SECONDS,
            context=backend.ssl_context,
        )
        self.ssl_connection.starttls.assert_not_called()
        self.ssl_connection.login.assert_called_once_with(SMTP_USERNAME, SMTP_PASSWORD)
        self.ssl_connection.sendmail.assert_called_once()

    def test_the_configured_mailer_sends_through_the_backend(self):
        # The way every email of the portal is sent (EmailMessage.send, accounts/emails.py and the contact form).
        with configured_backend():
            self.assertEqual(self.message().send(), 1)
            with self.assertLogs("leg_platform.smtp_mail", level="WARNING"):
                with self.assertRaises(SmtpEmailError):
                    self.message(from_email="other@example.org").send()
        self.smtp.assert_called_once()
        _sender, recipients, content = self.sent_bytes()
        self.assertEqual(recipients, [RECIPIENT])
        self.assertIn(b"Auto-Submitted: auto-generated", content)

    def test_the_tls_context_verifies_certificate_and_host_name(self):
        context = SmtpEmailBackend().ssl_context
        self.assertIsInstance(context, ssl.SSLContext)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)
        self.assertGreaterEqual(context.minimum_version, ssl.TLSVersion.TLSv1_2)

    def test_the_timeout_is_fixed(self):
        self.assertEqual(SmtpEmailBackend().timeout, 30)

    def test_auto_submitted_header_is_added(self):
        self.send(self.message())
        _sender, _recipients, content = self.sent_bytes()
        self.assertIn(b"\r\nAuto-Submitted: auto-generated\r\n", content)

    def test_an_existing_auto_submitted_header_is_kept_once(self):
        self.send(self.message(headers={"auto-submitted": "auto-replied"}))
        _sender, _recipients, content = self.sent_bytes()
        self.assertEqual(content.lower().count(b"auto-submitted:"), 1)
        self.assertIn(b"auto-replied", content)

    def test_a_sender_differing_from_the_e_mail_chapter_is_refused(self):
        with self.assertLogs("leg_platform.smtp_mail", level="WARNING"):
            with self.assertRaisesMessage(SmtpEmailError, "sender address differs"):
                self.send(self.message(from_email="other@example.org"))
        self.smtp.assert_not_called()

    def test_without_a_sender_nothing_is_sent(self):
        GraphConfiguration.objects.filter(pk=1).update(sender_address="")
        with self.assertLogs("leg_platform.smtp_mail", level="WARNING"):
            with self.assertRaisesMessage(SmtpEmailError, "sender address is not set"):
                self.send(self.message())
        self.smtp.assert_not_called()

    def test_empty_list_sends_nothing(self):
        self.assertEqual(self.send(), 0)
        self.smtp.assert_not_called()

    @override_settings(SMTP_DELIVERY=None)
    def test_without_the_smtp_mode_the_backend_refuses(self):
        with self.assertRaisesMessage(SmtpEmailError, "not configured"):
            SmtpEmailBackend()

    def test_fail_silently_is_not_supported(self):
        self.connection.sendmail.side_effect = smtplib.SMTPDataError(554, b"rejected")
        with self.assertLogs("leg_platform.smtp_mail", level="ERROR"):
            with self.assertRaises(SmtpEmailError):
                self.send(self.message(), fail_silently=True)

    def test_one_refused_message_stops_the_whole_call(self):
        with self.assertLogs("leg_platform.smtp_mail", level="WARNING"):
            with self.assertRaises(SmtpEmailError):
                self.send(self.message(), self.message(from_email="other@example.org"))
        self.smtp.assert_not_called()

    def test_a_server_without_starttls_is_refused_without_login_or_plain_text(self):
        self.connection.starttls.side_effect = smtplib.SMTPNotSupportedError(
            "STARTTLS extension not supported by server."
        )
        with self.assertLogs("leg_platform.smtp_mail", level="ERROR") as logs:
            with self.assertRaisesMessage(SmtpEmailError, "SMTPNotSupportedError") as context:
                self.send(self.message())
        self.assert_unchained(context.exception)
        self.connection.login.assert_not_called()
        self.connection.sendmail.assert_not_called()
        self.assertIn("SMTPNotSupportedError", logs.output[0])

    def test_an_authentication_error_names_class_and_code_only(self):
        self.connection.login.side_effect = smtplib.SMTPAuthenticationError(
            535, f"5.7.8 {SMTP_USERNAME} {SERVER_REPLY_SECRET}".encode()
        )
        with self.assertLogs("leg_platform.smtp_mail", level="ERROR") as logs:
            with self.assertRaises(SmtpEmailError) as context:
                self.send(self.message())
        error = context.exception
        self.assertEqual(
            str(error), "The SMTP delivery failed (SMTPAuthenticationError, reply code 535); the email was not sent."
        )
        self.assert_unchained(error)
        for text in (str(error), *logs.output):
            for secret in (SMTP_PASSWORD, SMTP_USERNAME, SERVER_REPLY_SECRET):
                self.assertNotIn(secret, text)
        self.connection.sendmail.assert_not_called()

    @override_settings(SMTP_DELIVERY=delivery(security="ssl"))
    def test_a_certificate_error_names_the_class_only(self):
        self.smtp_ssl.side_effect = ssl.SSLCertVerificationError(
            1, "[SSL: CERTIFICATE_VERIFY_FAILED] hostname mismatch for smtp.example.org"
        )
        with self.assertLogs("leg_platform.smtp_mail", level="ERROR") as logs:
            with self.assertRaisesMessage(SmtpEmailError, "SSLCertVerificationError") as context:
                self.send(self.message())
        for text in (str(context.exception), *logs.output):
            self.assertNotIn("smtp.example.org", text)
            self.assertNotIn("hostname mismatch", text)

    def test_a_refused_recipient_names_no_address(self):
        self.connection.sendmail.side_effect = smtplib.SMTPRecipientsRefused({RECIPIENT: (550, b"no such user")})
        with self.assertLogs("leg_platform.smtp_mail", level="ERROR") as logs:
            with self.assertRaisesMessage(SmtpEmailError, "SMTPRecipientsRefused") as context:
                self.send(self.message())
        for text in (str(context.exception), *logs.output):
            self.assertNotIn(RECIPIENT, text)

    def test_a_connection_error_is_raised_as_smtp_email_error(self):
        self.smtp.side_effect = ConnectionRefusedError(61, "Connection refused")
        with self.assertLogs("leg_platform.smtp_mail", level="ERROR"):
            with self.assertRaisesMessage(SmtpEmailError, "ConnectionRefusedError") as context:
                self.send(self.message())
        self.assert_unchained(context.exception)

    def test_an_address_django_refuses_raises_without_the_address(self):
        # Django's prep_address raises ValueError (with the address in its text) for a line break in an address.
        injected = f"{RECIPIENT}\nBcc: other@example.org"
        with self.assertLogs("leg_platform.smtp_mail", level="ERROR") as logs:
            with self.assertRaisesMessage(SmtpEmailError, "ValueError") as context:
                self.send(self.message(to=(injected,)))
        self.assert_unchained(context.exception)
        for text in (str(context.exception), *logs.output):
            self.assertNotIn(RECIPIENT, text)
        self.connection.sendmail.assert_not_called()

    def test_a_non_ascii_password_at_login_raises_without_the_auth_string(self):
        # smtplib encodes "\0user\0password" as ASCII; the UnicodeEncodeError holds that string (Lib/smtplib.py).
        auth_string = f"\0{SMTP_USERNAME}\0pässwort-value"
        self.connection.login.side_effect = UnicodeEncodeError("ascii", auth_string, 28, 29, "ordinal not in range")
        with self.assertLogs("leg_platform.smtp_mail", level="ERROR") as logs:
            with self.assertRaisesMessage(SmtpEmailError, "UnicodeEncodeError") as context:
                self.send(self.message())
        self.assert_unchained(context.exception)
        for text in (str(context.exception), *logs.output):
            self.assertNotIn("pässwort", text)
            self.assertNotIn(SMTP_USERNAME, text)
        # The half-open connection is closed, not left for the next send.
        self.connection.close.assert_called_once_with()

    def test_a_failed_quit_after_data_raises_so_the_queue_sends_again(self):
        # At least once (D-038): an error after an accepted DATA still counts as not sent.
        self.connection.quit.side_effect = smtplib.SMTPResponseException(421, SERVER_REPLY_SECRET.encode())
        with self.assertLogs("leg_platform.smtp_mail", level="ERROR") as logs:
            with self.assertRaisesMessage(SmtpEmailError, "SMTPResponseException, reply code 421") as context:
                self.send(self.message())
        self.connection.sendmail.assert_called_once()
        self.assert_unchained(context.exception)
        for text in (str(context.exception), *logs.output):
            self.assertNotIn(SERVER_REPLY_SECRET, text)

    def test_a_failed_quit_during_a_failed_send_keeps_no_context(self):
        # Django closes in a finally block; the error of QUIT must not chain the DATA error and its reply.
        self.connection.sendmail.side_effect = smtplib.SMTPDataError(554, SERVER_REPLY_SECRET.encode())
        self.connection.quit.side_effect = smtplib.SMTPResponseException(421, SERVER_REPLY_SECRET.encode())
        with self.assertLogs("leg_platform.smtp_mail", level="ERROR") as logs:
            with self.assertRaises(SmtpEmailError) as context:
                self.send(self.message())
        self.assert_unchained(context.exception)
        # Both failures are named, by class and reply code only.
        expected = (
            "The SMTP delivery failed (SMTPDataError, reply code 554; then QUIT: SMTPResponseException, reply code "
            "421); the email was not sent."
        )
        self.assertEqual(str(context.exception), expected)
        self.assertIn(expected, logs.output[0])
        for text in (str(context.exception), *logs.output):
            self.assertNotIn(SERVER_REPLY_SECRET, text)

    def test_a_failed_send_of_an_earlier_call_is_not_named_again(self):
        backend = SmtpEmailBackend()
        self.connection.sendmail.side_effect = smtplib.SMTPDataError(554, b"rejected")
        with self.assertLogs("leg_platform.smtp_mail", level="ERROR"), self.assertRaises(SmtpEmailError):
            backend.send_messages([self.message()])
        self.connection.sendmail.side_effect = None
        self.connection.quit.side_effect = smtplib.SMTPResponseException(421, b"closing")
        with self.assertLogs("leg_platform.smtp_mail", level="ERROR"):
            with self.assertRaises(SmtpEmailError) as context:
                backend.send_messages([self.message()])
        self.assertNotIn("SMTPDataError", str(context.exception))

    def test_an_unexpected_error_while_opening_closes_the_connection_and_is_not_changed(self):
        error = RuntimeError("unexpected")
        self.connection.starttls.side_effect = error
        with self.assertRaises(RuntimeError) as context:
            self.send(self.message())
        self.assertIs(context.exception, error)
        self.connection.close.assert_called_once_with()
        self.connection.login.assert_not_called()
        self.connection.sendmail.assert_not_called()

    def test_a_plain_reply_to_is_sent(self):
        self.assertEqual(self.send(self.message(reply_to=["customer@example.net"])), 1)
        _sender, _recipients, content = self.sent_bytes()
        self.assertIn(b"\r\nReply-To: customer@example.net\r\n", content)

    def test_an_invalid_reply_to_or_a_header_that_sets_an_address_is_refused(self):
        cases = {
            "display name": {"reply_to": ["Customer <customer@example.net>"]},
            "line break": {"reply_to": ["customer@example.net\nBcc: other@example.org"]},
            "From header": {"headers": {"From": "other@example.org"}},
            "Sender header": {"headers": {"sender": "other@example.org"}},
            "Reply-To header": {"headers": {"Reply-To": "other@example.org"}},
        }
        for name, options in cases.items():
            with self.subTest(case=name):
                with self.assertLogs("leg_platform.smtp_mail", level="WARNING"):
                    with self.assertRaises(SmtpEmailError) as context:
                        self.send(self.message(**options))
                self.assertNotIn("example.net", str(context.exception))
                self.smtp.assert_not_called()

    def test_without_exactly_one_encryption_the_backend_refuses(self):
        for security in ("none", ""):
            with self.subTest(security=security), override_settings(SMTP_DELIVERY=delivery(security=security)):
                with self.assertRaisesMessage(SmtpEmailError, "no valid encryption setting"):
                    SmtpEmailBackend()
        self.smtp.assert_not_called()

@override_settings(EMAIL_MODE="smtp", SMTP_DELIVERY=delivery())
@instance_mail_addresses(sender_address=SENDER)
class SmtpTestSendAdminTests(SmtpTestCase):
    """The test send of the E-Mail chapter (D-048) in SMTP mode: superuser, own address, logged (D-143)."""

    def setUp(self):
        super().setUp()
        # No Microsoft Graph certificate: the SMTP delivery does not need one.
        self.assertFalse(GraphConfiguration.load().is_configured)
        self.superuser = create_active_user(ADMIN_ADDRESS)
        self.superuser.set_privileges(is_staff=True, is_superuser=True)
        self.client = VerifiedClient()
        self.client.force_login(self.superuser)
        self.url = reverse("admin:accounts_graphconfiguration_send_test")

    def stored_messages(self, response):
        return [(message.level, str(message)) for message in get_messages(response.wsgi_request)]

    def test_the_page_offers_the_smtp_test_without_a_graph_certificate(self):
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context["refusal"])
        self.assertContains(response, german("The test email is sent by SMTP to your own address:"))
        self.smtp.assert_not_called()

    def test_the_test_email_is_sent_by_smtp_to_the_own_address_and_logged(self):
        before = SecurityEvent.objects.filter(event=SecurityEvent.Event.GRAPH_TEST_EMAIL_REQUESTED).count()

        response = self.client.post(self.url)

        self.assertRedirects(
            response, reverse("admin:accounts_graphconfiguration_change", args=(1,)), fetch_redirect_response=False
        )
        sender, recipients, content = self.connection.sendmail.call_args.args
        self.assertEqual((sender, recipients), (SENDER, [ADMIN_ADDRESS]))
        self.assertIn(b"Auto-Submitted: auto-generated", content)
        self.assertEqual(
            SecurityEvent.objects.filter(event=SecurityEvent.Event.GRAPH_TEST_EMAIL_REQUESTED).count(), before + 1
        )
        self.assertEqual(
            self.stored_messages(response),
            [(SUCCESS, german("A test email was sent to %(address)s.") % {"address": ADMIN_ADDRESS})],
        )

    def test_without_a_sender_the_test_is_refused(self):
        GraphConfiguration.objects.filter(pk=1).update(sender_address="")
        refusal = german("The sender address is not set. Save it first.")
        self.assertEqual(self.client.get(self.url).context["refusal"], refusal)

        response = self.client.post(self.url)

        self.smtp.assert_not_called()
        self.assertEqual(self.stored_messages(response), [(ERROR, refusal)])

    def test_a_failed_send_shows_the_generic_error_and_logs_no_secret(self):
        self.connection.login.side_effect = smtplib.SMTPAuthenticationError(535, SERVER_REPLY_SECRET.encode())

        with self.assertLogs("leg_platform", level="ERROR") as logs:
            response = self.client.post(self.url)

        self.assertEqual(
            self.stored_messages(response),
            [(ERROR, german("The test email could not be sent. The reason is in the server log."))],
        )
        for text in logs.output:
            self.assertNotIn(SERVER_REPLY_SECRET, text)
            self.assertNotIn(SMTP_PASSWORD, text)
        self.assertTrue(any("SMTPAuthenticationError" in text for text in logs.output))

    def test_a_staff_user_without_superuser_gets_403(self):
        staff = create_active_user("staff.user@example.org")
        staff.set_privileges(is_staff=True, is_superuser=False)
        client = VerifiedClient()
        client.force_login(staff)

        with self.assertLogs("django.request", level="WARNING"):
            self.assertEqual(client.post(self.url).status_code, 403)
        self.smtp.assert_not_called()

    @override_settings(EMAIL_MODE="console", SMTP_DELIVERY=None)
    def test_console_mode_still_refuses_the_test(self):
        response = self.client.post(self.url)

        self.smtp.assert_not_called()
        self.assertEqual(len(self.stored_messages(response)), 1)
        self.assertEqual(self.stored_messages(response)[0][0], ERROR)


def write_certificate(directory, host_names):
    """A self-signed certificate (also its own CA) for the host names; returns (certificate path, key path)."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host_names[0])])
    now = datetime.now(timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(host) for host in host_names]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True, content_commitment=False, key_encipherment=True, data_encipherment=False,
                key_agreement=False, key_cert_sign=True, crl_sign=True, encipher_only=False, decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(key.public_key()), critical=False)
        .sign(key, hashes.SHA256())
    )
    certificate_path = Path(directory) / f"{host_names[0]}.crt"
    key_path = Path(directory) / f"{host_names[0]}.key"
    certificate_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    return certificate_path, key_path


class FakeSmtpServer(threading.Thread):
    """A one-connection SMTP server on 127.0.0.1 that records the command verbs it receives (never their arguments
    beyond the verb). Implicit TLS or STARTTLS with the given server context; STARTTLS can be left out of EHLO."""

    def __init__(self, context, *, implicit_tls, offer_starttls=True):
        super().__init__(daemon=True)
        self.context = context
        self.implicit_tls = implicit_tls
        self.offer_starttls = offer_starttls
        self.commands = []
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.listener.settimeout(10)
        self.port = self.listener.getsockname()[1]

    def run(self):
        connection = None
        try:
            connection, _ = self.listener.accept()
            connection.settimeout(10)
            if self.implicit_tls:
                connection = self.context.wrap_socket(connection, server_side=True)
            self.serve(connection)
        except OSError:
            # A refused handshake (the client does not trust the certificate) or a closed connection.
            pass
        finally:
            if connection is not None:
                connection.close()
            self.listener.close()

    def serve(self, connection):
        tls_active = self.implicit_tls
        reader = connection.makefile("rb")

        def send(text):
            connection.sendall(text.encode("ascii") + b"\r\n")

        send("220 localhost ESMTP test")
        while line := reader.readline():
            command = line.decode("ascii", "replace").strip()
            verb = command.split(" ")[0].upper()
            self.commands.append(verb)
            if verb == "EHLO":
                extensions = ["AUTH PLAIN"] + (["STARTTLS"] if self.offer_starttls and not tls_active else [])
                lines = ["localhost", *extensions]
                for index, text in enumerate(lines):
                    send(f"250{'-' if index < len(lines) - 1 else ' '}{text}")
            elif verb == "STARTTLS" and self.offer_starttls and not tls_active:
                send("220 go ahead")
                connection = self.context.wrap_socket(connection, server_side=True)
                reader = connection.makefile("rb")
                tls_active = True
            elif verb == "AUTH":
                send("235 accepted")
            elif verb in ("MAIL", "RCPT"):
                send("250 ok")
            elif verb == "DATA":
                send("354 go ahead")
                while (data := reader.readline()) and data != b".\r\n":
                    pass
                send("250 queued")
            elif verb == "QUIT":
                send("221 bye")
                break
            else:
                send("502 not implemented")


@instance_mail_addresses(sender_address=SENDER)
class SmtpRealSocketTests(TestCase):
    """The TLS checks against a real TLS stack on 127.0.0.1 (no other network): standard library and cryptography."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.directory.cleanup)
        cls.localhost = write_certificate(cls.directory.name, ["localhost"])
        cls.other_host = write_certificate(cls.directory.name, ["mail.example.org"])

    def setUp(self):
        patcher = mock.patch("django.core.mail.backends.smtp.DNS_NAME")
        patcher.start().get_fqdn.return_value = "worker.example.org"
        self.addCleanup(patcher.stop)

    def server(self, certificate, *, implicit_tls, offer_starttls=True):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(*certificate)
        server = FakeSmtpServer(context, implicit_tls=implicit_tls, offer_starttls=offer_starttls)
        server.start()
        self.addCleanup(server.join, 10)
        return server

    def trusting(self, certificate):
        """The backend's own context, with the test certificate added to its trust store."""
        create = ssl.create_default_context
        return mock.patch(
            "leg_platform.smtp_mail.ssl.create_default_context", lambda: create(cafile=str(certificate[0]))
        )

    def send(self, server, security):
        settings = SmtpDelivery(
            host="localhost", port=server.port, security=security, username=SMTP_USERNAME, password=SMTP_PASSWORD
        )
        message = mail.EmailMessage("Subject", "Body", SENDER, [RECIPIENT])
        with override_settings(SMTP_DELIVERY=settings):
            try:
                return SmtpEmailBackend().send_messages([message])
            finally:
                server.join(10)

    def test_a_trusted_certificate_for_the_host_delivers_with_both_securities(self):
        for security, implicit_tls in (("ssl", True), ("starttls", False)):
            with self.subTest(security=security):
                server = self.server(self.localhost, implicit_tls=implicit_tls)
                with self.trusting(self.localhost):
                    self.assertEqual(self.send(server, security), 1)
                expected = ["EHLO", "AUTH", "MAIL", "RCPT", "DATA", "QUIT"]
                if not implicit_tls:
                    expected = ["EHLO", "STARTTLS", *expected]
                self.assertEqual(server.commands, expected)

    def test_an_untrusted_certificate_is_refused_before_any_command(self):
        for security, implicit_tls in (("ssl", True), ("starttls", False)):
            with self.subTest(security=security):
                server = self.server(self.localhost, implicit_tls=implicit_tls)
                with self.assertLogs("leg_platform.smtp_mail", level="ERROR"):
                    with self.assertRaisesMessage(SmtpEmailError, "SSLCertVerificationError"):
                        self.send(server, security)
                self.assertNotIn("AUTH", server.commands)
                self.assertNotIn("MAIL", server.commands)

    def test_a_trusted_certificate_for_another_host_is_refused(self):
        for security, implicit_tls in (("ssl", True), ("starttls", False)):
            with self.subTest(security=security):
                server = self.server(self.other_host, implicit_tls=implicit_tls)
                with self.trusting(self.other_host), self.assertLogs("leg_platform.smtp_mail", level="ERROR"):
                    with self.assertRaisesMessage(SmtpEmailError, "SSLCertVerificationError"):
                        self.send(server, security)
                self.assertNotIn("AUTH", server.commands)

    def test_a_server_without_starttls_never_receives_auth(self):
        server = self.server(self.localhost, implicit_tls=False, offer_starttls=False)
        with self.trusting(self.localhost), self.assertLogs("leg_platform.smtp_mail", level="ERROR"):
            with self.assertRaisesMessage(SmtpEmailError, "SMTPNotSupportedError"):
                self.send(server, "starttls")
        self.assertEqual(server.commands, ["EHLO"])



CHAPTER_URL = reverse("admin:accounts_graphconfiguration_change", args=(1,))
# Values that the E-Mail chapter must never show in SMTP mode (D-143); not secrets of any environment.
SMTP_HOST = "smtp-host.example.org"


def panel_entry(page, label):
    """``(state class, status)`` of the item of the box "Erste Schritte" with this label, or None."""
    match = re.search(
        r'<a href="[^"]*">'
        + re.escape(label)
        + r'</a>\s*<span class="portal-state"><span class="status-dot (status-\w+)" aria-hidden="true"></span>([^<]*)</span>',
        page,
    )
    return match.groups() if match else None


@override_settings(EMAIL_MODE="smtp", SMTP_DELIVERY=SmtpDelivery(
    host=SMTP_HOST, port=465, security="ssl", username=SMTP_USERNAME, password=SMTP_PASSWORD,
))
@instance_mail_addresses(sender_address=SENDER)
class EmailChapterModeTests(TestCase):
    """The E-Mail chapter and its item on the start page follow EMAIL_MODE (D-143): with smtp no Microsoft Graph
    field, certificate or readiness flag is shown or accepted, and the SMTP access is never shown."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.directory.cleanup)
        certificate_path, key_path = write_certificate(cls.directory.name, ["graph.example.org"])
        cls.certificate_pem = certificate_path.read_bytes()
        cls.private_pem = key_path.read_bytes()

    def setUp(self):
        self.superuser = create_active_user(ADMIN_ADDRESS)
        self.superuser.set_privileges(is_staff=True, is_superuser=True)
        self.client = VerifiedClient()
        self.client.force_login(self.superuser)

    def index(self):
        return self.client.get(reverse("admin:index")).content.decode()

    def store_graph_values(self, *, expired=False):
        row = GraphConfiguration.load()
        row.tenant_id = "11111111-1111-1111-1111-111111111111"
        row.client_id = "22222222-2222-2222-2222-222222222222"
        row.certificate_pem = "-----BEGIN CERTIFICATE-----\nX\n-----END CERTIFICATE-----"
        row.encrypted_private_key = "ENCRYPTED"
        row.certificate_expires_on = datetime.now(timezone.utc) + timedelta(days=-1 if expired else 200)
        row.save()
        return row

    def test_a_staff_user_without_superuser_gets_403_on_the_chapter_in_smtp_mode(self):
        # The mode changes what the chapter shows, never who may open it (D-048, D-143).
        staff = create_active_user("staff.user@example.org")
        staff.set_privileges(is_staff=True, is_superuser=False)
        client = VerifiedClient()
        client.force_login(staff)
        send_test_url = reverse("admin:accounts_graphconfiguration_send_test")
        before = GraphConfiguration.load().sender_address

        with self.assertLogs("django.request", level="WARNING"):
            self.assertEqual(client.get(CHAPTER_URL).status_code, 403)
            self.assertEqual(
                client.post(CHAPTER_URL, {"sender_address": "other@example.org"}).status_code, 403
            )
            self.assertEqual(client.get(send_test_url).status_code, 403)
            self.assertEqual(client.post(send_test_url).status_code, 403)
        self.assertEqual(GraphConfiguration.load().sender_address, before)

    def upload(self, **values):
        return self.client.post(
            CHAPTER_URL,
            {
                "tenant_id": "33333333-3333-3333-3333-333333333333",
                "client_id": "44444444-4444-4444-4444-444444444444",
                "sender_address": SENDER,
                "contact_address": "leg@example.org",
                "certificate_file": SimpleUploadedFile("certificate.pem", self.certificate_pem),
                "private_key_file": SimpleUploadedFile("key.pem", self.private_pem),
                "_save": "Save",
                **values,
            },
        )

    # Start page

    def test_with_smtp_the_start_page_item_needs_only_the_sender(self):
        page = self.index()

        self.assertEqual(panel_entry(page, german("Sending of emails (SMTP)")), ("status-ok", german("ready")))
        self.assertIsNone(panel_entry(page, german("Sending of emails (Microsoft Graph)")))
        self.assertNotIn("Microsoft Graph", page)
        self.assertFalse(GraphConfiguration.load().is_configured)

    def test_with_smtp_the_start_page_item_is_not_ready_without_the_sender(self):
        GraphConfiguration.objects.filter(pk=1).update(sender_address="")

        page = self.index()

        self.assertEqual(panel_entry(page, german("Sending of emails (SMTP)")), ("status-warn", german("not ready")))

    def test_with_smtp_an_expired_graph_certificate_does_not_matter(self):
        self.store_graph_values(expired=True)

        page = self.index()

        self.assertEqual(panel_entry(page, german("Sending of emails (SMTP)")), ("status-ok", german("ready")))
        self.assertNotIn(german("certificate expired"), page)

    def test_with_smtp_the_start_page_shows_no_smtp_access(self):
        page = self.index()

        for value in (SMTP_HOST, SMTP_USERNAME, SMTP_PASSWORD):
            self.assertNotIn(value, page)

    @override_settings(EMAIL_MODE="console", SMTP_DELIVERY=None)
    def test_in_console_mode_the_start_page_item_says_that_nothing_is_delivered(self):
        self.store_graph_values()

        page = self.index()

        self.assertEqual(
            panel_entry(page, german("Sending of emails (console, local only)")),
            ("status-muted", german("no delivery")),
        )
        self.assertNotIn("Microsoft Graph", page)

    @override_settings(EMAIL_MODE="graph", SMTP_DELIVERY=None)
    def test_with_graph_the_start_page_item_is_unchanged(self):
        self.assertEqual(
            panel_entry(self.index(), german("Sending of emails (Microsoft Graph)")),
            ("status-warn", german("not ready")),
        )
        self.store_graph_values()
        self.assertEqual(
            panel_entry(self.index(), german("Sending of emails (Microsoft Graph)")),
            ("status-ok", german("ready")),
        )
        self.store_graph_values(expired=True)
        self.assertEqual(
            panel_entry(self.index(), german("Sending of emails (Microsoft Graph)")),
            ("status-warn", german("certificate expired")),
        )

    # Change page

    def test_with_smtp_the_change_page_has_no_graph_field_certificate_or_readiness_flag(self):
        self.store_graph_values()

        response = self.client.get(CHAPTER_URL)
        page = response.content.decode()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(sorted(response.context["adminform"].form.fields), ["contact_address", "sender_address"])
        for name in ("tenant_id", "client_id", "certificate_file", "private_key_file"):
            self.assertNotIn(f'name="{name}"', page)
        # The help text of the sender names Microsoft Graph for that mode; the Graph fieldsets are gone.
        for text in (">Microsoft Graph</h2>", german("The application that sends the emails through Microsoft Graph."),
                     f">{german('Certificate')}</h2>", "field-is_ready", "field-certificate_",
                     "11111111-1111", "22222222-2222"):
            self.assertNotIn(text, page)
        self.assertNotIn('enctype="multipart/form-data"', page)
        self.assertIn('name="sender_address"', page)
        self.assertIn('name="contact_address"', page)
        self.assertIn(reverse("admin:accounts_emailtext_changelist"), page)

    def test_with_smtp_the_change_page_points_to_the_server_configuration_and_shows_no_access(self):
        page = self.client.get(CHAPTER_URL).content.decode()

        self.assertIn(german("Sending of emails (SMTP)"), page)
        self.assertIn(
            german(
                "The emails are sent through an SMTP server. Its access (server, security, user name and password) "
                "is set in the environment file of the server (docs/DEPLOYMENT.md, section 5), not here."
            ),
            page,
        )
        for value in (SMTP_HOST, SMTP_USERNAME, SMTP_PASSWORD):
            self.assertNotIn(value, page)
        self.assertNotIn("It is the mailbox of the Microsoft Graph application", page)

    def test_with_smtp_graph_values_and_a_certificate_upload_are_not_processed(self):
        self.store_graph_values()
        stored = GraphConfiguration.load()
        before = (stored.tenant_id, stored.client_id, stored.certificate_pem, stored.encrypted_private_key)

        with mock.patch.object(GraphConfiguration, "check_certificate") as check:
            response = self.upload()

        self.assertEqual(response.status_code, 302)
        check.assert_not_called()
        row = GraphConfiguration.load()
        self.assertEqual((row.tenant_id, row.client_id, row.certificate_pem, row.encrypted_private_key), before)
        self.assertEqual((row.sender_address, row.contact_address), (SENDER, "leg@example.org"))
        events = SecurityEvent.objects.values_list("event", flat=True)
        self.assertNotIn(SecurityEvent.Event.GRAPH_CERTIFICATE_UPLOADED, events)
        self.assertIn(SecurityEvent.Event.GRAPH_CONFIGURATION_CHANGED, events)

    def test_with_smtp_an_unpaired_upload_is_ignored_and_not_an_error(self):
        response = self.upload(private_key_file="")

        self.assertEqual(response.status_code, 302)
        self.assertEqual(GraphConfiguration.load().certificate_pem, "")

    def test_with_smtp_an_unchanged_save_records_no_change(self):
        self.client.post(CHAPTER_URL, {"sender_address": SENDER, "contact_address": "", "_save": "Save"})

        self.assertFalse(SecurityEvent.objects.filter(event=SecurityEvent.Event.GRAPH_CONFIGURATION_CHANGED).exists())

    @override_settings(EMAIL_MODE="graph", SMTP_DELIVERY=None)
    def test_with_graph_the_change_page_and_the_upload_are_unchanged(self):
        page = self.client.get(CHAPTER_URL).content.decode()
        for name in ("tenant_id", "client_id", "certificate_file", "private_key_file", "sender_address"):
            self.assertIn(f'name="{name}"', page)
        for text in (">Microsoft Graph</h2>", f">{german('Certificate')}</h2>", "field-is_ready"):
            self.assertIn(text, page)
        self.assertNotIn(german("Sending of emails (SMTP)"), page)

        response = self.upload()

        self.assertEqual(response.status_code, 302)
        row = GraphConfiguration.load()
        self.assertEqual(str(row.tenant_id), "33333333-3333-3333-3333-333333333333")
        self.assertEqual(row.certificate_pem.encode(), self.certificate_pem)
        self.assertTrue(row.is_configured)
        self.assertTrue(
            SecurityEvent.objects.filter(event=SecurityEvent.Event.GRAPH_CERTIFICATE_UPLOADED).exists()
        )

    @override_settings(EMAIL_MODE="console", SMTP_DELIVERY=None)
    def test_in_console_mode_the_change_page_keeps_the_graph_fields(self):
        page = self.client.get(CHAPTER_URL).content.decode()

        for name in ("tenant_id", "client_id", "certificate_file", "private_key_file"):
            self.assertIn(f'name="{name}"', page)
        self.assertNotIn(german("Sending of emails (SMTP)"), page)
