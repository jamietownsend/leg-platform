"""The mails to the staff address about new processes (D-155): one job per event with the address set and none without,
none for a draft, a resubmission or a rolled-back change; the job holds the kind, the address and one object id; the
mail holds the customer number and the link and none of the customer's personal data."""

from datetime import timedelta
from unittest.mock import patch

from django.conf import settings
from django.core import mail as django_mail
from django.db import transaction
from django.test import SimpleTestCase, TestCase, tag
from django.urls import reverse
from django.utils import timezone, translation

from leg_platform.accounts import emails, mail_queue
from leg_platform.accounts.models import GraphConfiguration, MailJob
from leg_platform.community import (
    account_deletion,
    application_notices,
    application_staff,
    applications,
    deregistrations,
    own_iban,
    staff_notifications,
)
from leg_platform.community.application_common import MAX_UNRESOLVED_NOTICES_PER_PERSON
from leg_platform.community.models import (
    ApplicationMeteringPoint,
    ApplicationNotice,
    Direction,
    ManagementSettings,
)
from leg_platform.community.tests.helpers import make_location, staff_user
from leg_platform.community.tests.onboarding import GOOD_IBAN, TODAY, customer, full_number, ready_draft
from leg_platform.community.tests.test_deregistrations import active_point

Kind = MailJob.Kind
STAFF_ADDRESS = "processes@example.org"
# Personal data of the customer that must never reach a staff mail (option A, 2026-12-20).
PROFILE = {
    "first_name": "Wilhelmina", "last_name": "Grossenbacher", "street": "Sonnenbergweg", "house_number": "77",
    "town": "Zollikofen", "swiss_postal_code": 3052, "phone_number": "+41315556677",
}
EMAIL = "wilhelmina.private@example.org"


def set_address(value):
    ManagementSettings.objects.update_or_create(id=1, defaults={"notification_email": value})


def staff_jobs():
    return list(MailJob.objects.filter(kind__in=MailJob.STAFF_NOTICE_KINDS).order_by("pk"))


class DefinitionTests(SimpleTestCase):
    def test_every_staff_kind_has_a_handler_and_a_builder_and_is_no_notification(self):
        for kind in MailJob.STAFF_NOTICE_KINDS:
            with self.subTest(kind=kind):
                self.assertIn(kind, mail_queue.STAFF_HANDLERS)
                self.assertIn(kind, staff_notifications._BUILDERS)
                # No greeting and no account: the notification rules (D-068) never apply.
                self.assertNotIn(kind, MailJob.NOTIFICATION_KINDS)
                self.assertIn(kind, mail_queue.RETRY_UNTIL_STALE_KINDS)
                self.assertIn(kind, mail_queue.LONG_KEPT_KINDS)


class FooterTests(SimpleTestCase):
    def test_the_frame_takes_the_reason_of_the_staff_mail_and_keeps_the_default_otherwise(self):
        from django.utils.translation import gettext_lazy

        from leg_platform.accounts import mail_frame
        from leg_platform.accounts.tests.test_mail_frame import portal

        reason = gettext_lazy(
            "You are receiving this email because this address is entered as the email for new processes at %(name)s."
        )
        staff = mail_frame.build_html("S", "Body", portal(), reason=reason)
        plain = mail_frame.build_html("S", "Body", portal())
        self.assertIn("als E-Mail für neue Vorgänge eingetragen", staff)
        self.assertNotIn("Ihr Konto", staff)
        self.assertIn("Ihr Konto", plain)


@tag("mariadb")
class StaffMailCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.staff = staff_user("notice.staff@example.org")
        cls.person = customer(EMAIL, **PROFILE)
        own_iban.set_own_iban(cls.person, GOOD_IBAN)

    def setUp(self):
        set_address(STAFF_ADDRESS)
        django_mail.outbox.clear()

    def send_all(self):
        mail_queue.process_pending()
        return [message for message in django_mail.outbox if message.to == [STAFF_ADDRESS]]

    def assert_no_personal_data(self, message, numbers=()):
        values = (
            PROFILE["first_name"], PROFILE["last_name"], PROFILE["street"], PROFILE["town"],
            str(PROFILE["swiss_postal_code"]), "555 66 77", EMAIL, GOOD_IBAN, GOOD_IBAN[4:12],
        )
        text = f"{message.subject}\n{message.body}"
        self.assertNotIn("@", text)
        # The HTML alternative too ("@" is in its style sheet, "@media"; the full address is checked).
        html = message.alternatives[0][0]
        for part in (text, html):
            for value in values:
                self.assertNotIn(value, part)
            for number in numbers:
                self.assertNotIn(number, part)
                self.assertNotIn(number[-6:], part)

    def assert_account_and_link(self, message, path):
        self.assertIn(f"Konto {self.person.customer_number_display}", message.subject)
        self.assertIn(f"Konto {self.person.customer_number_display}", message.body)
        self.assertIn(f"\n{settings.INSTANCE_BASE_URL}{path}\n", message.body)
        # The portal sender, never another address (D-116, D-143).
        self.assertEqual(message.from_email, GraphConfiguration.load().sender_address)

    def submitted(self, **kwargs):
        application, _building = ready_draft(self.person, feed_in=True, **kwargs)
        applications.submit(self.person, application, today=TODAY)
        return application


class ApplicationTests(StaffMailCase):
    def test_a_submission_queues_one_job_with_the_id_only_and_sends_the_mail(self):
        application = self.submitted()

        jobs = staff_jobs()
        self.assertEqual(len(jobs), 1)
        job = jobs[0]
        self.assertEqual(
            (job.kind, job.address, job.reference, job.account_id, job.greeting_name),
            (Kind.STAFF_APPLICATION_SUBMITTED, STAFF_ADDRESS, application.pk, None, ""),
        )
        numbers = list(
            ApplicationMeteringPoint.objects.filter(building__application=application).values_list("number", flat=True)
        )
        self.assertEqual(len(numbers), 2)

        sent = self.send_all()

        self.assertEqual(len(sent), 1)
        message = sent[0]
        self.assert_account_and_link(message, reverse("management:processes_application", args=(application.pk,)))
        self.assertTrue(message.subject.startswith("Neue Anmeldung: Konto "))
        self.assertIn("Gebäude: 1\nMesspunkte: 2\n", message.body)
        self.assert_no_personal_data(message, numbers)
        self.assertEqual(staff_jobs(), [])

    def test_with_an_empty_address_nothing_is_queued(self):
        set_address("")
        self.submitted()
        self.assertEqual(staff_jobs(), [])
        self.assertEqual(self.send_all(), [])

    def test_without_the_settings_row_there_is_no_address(self):
        ManagementSettings.objects.all().delete()
        self.assertEqual(staff_notifications.recipient(), "")
        self.assertFalse(ManagementSettings.objects.exists())

    def test_a_draft_queues_nothing(self):
        ready_draft(self.person)
        self.assertEqual(staff_jobs(), [])

    def test_a_resubmission_queues_nothing_like_the_customer_confirmation(self):
        application = self.submitted()
        applications.withdraw(self.person, application)
        applications.submit(self.person, application, today=TODAY)

        self.assertEqual(len(staff_jobs()), 1)

    def test_a_rolled_back_submission_queues_nothing(self):
        application, _building = ready_draft(self.person, feed_in=True)

        with self.assertRaises(RuntimeError), transaction.atomic():
            applications.submit(self.person, application, today=TODAY)
            self.assertEqual(len(staff_jobs()), 1)
            raise RuntimeError("the surrounding change fails")

        self.assertEqual(staff_jobs(), [])

    def test_an_application_gone_before_the_send_sends_nothing(self):
        self.assertIsNone(staff_notifications.compose(Kind.STAFF_APPLICATION_SUBMITTED, 987654321))
        mail_queue.enqueue(Kind.STAFF_APPLICATION_SUBMITTED, STAFF_ADDRESS, reference=987654321)

        self.assertEqual(self.send_all(), [])
        self.assertEqual(staff_jobs(), [])

    def test_a_staff_job_survives_a_worker_that_was_down_for_some_hours_and_a_failed_send_is_retried(self):
        application = self.submitted()
        MailJob.objects.exclude(kind__in=MailJob.STAFF_NOTICE_KINDS).delete()
        MailJob.objects.update(created_at=timezone.now() - timedelta(hours=5))
        self.assertEqual(mail_queue.delete_stale_jobs(), 0)

        MailJob.objects.update(attempts=mail_queue.MAX_ATTEMPTS)
        with patch.object(emails, "send_staff_notice", side_effect=OSError("down")):
            mail_queue.process_pending()
        self.assertEqual([job.reference for job in staff_jobs()], [application.pk])

        MailJob.objects.update(created_at=timezone.now() - timedelta(hours=25))
        self.assertEqual(mail_queue.delete_stale_jobs(), 1)

    def test_a_stored_value_that_is_no_valid_address_sends_nothing(self):
        # The raw table face of the administration writes without the model validators (D-091).
        ManagementSettings.objects.filter(id=1).update(notification_email="processes@example.org\nBcc: x@example.org")
        with self.assertLogs("leg_platform.community.staff_notifications", "WARNING"):
            self.submitted()
        self.assertEqual(staff_jobs(), [])

    def test_a_queued_job_goes_to_the_address_in_the_settings_when_it_is_sent(self):
        application = self.submitted()
        new_address = "other.processes@example.org"
        for new, expected in ((new_address, [[new_address]]), (STAFF_ADDRESS.upper(), [[STAFF_ADDRESS.upper()]]), ("", [])):
            with self.subTest(new=new):
                MailJob.objects.all().delete()
                mail_queue.enqueue(Kind.STAFF_APPLICATION_SUBMITTED, STAFF_ADDRESS, reference=application.pk)
                set_address(new)
                django_mail.outbox.clear()

                mail_queue.process_pending()

                # Only the current address; the old one is in no recipient list.
                self.assertEqual([message.to for message in django_mail.outbox], expected)
                for message in django_mail.outbox:
                    self.assertEqual((message.cc, message.bcc), ([], []))
                # Sent or skipped, the job is done either way.
                self.assertEqual(staff_jobs(), [])

    def test_the_html_footer_names_the_staff_setting_not_the_account(self):
        self.submitted()
        message = self.send_all()[0]
        html = message.alternatives[0][0]
        self.assertIn("als E-Mail für neue Vorgänge eingetragen", html)
        self.assertNotIn("Ihr Konto", html)
        # Said once in each part: the plain text ends with its sentence, the HTML has only the one of its footer.
        self.assertEqual(html.count("als E-Mail für neue Vorgänge eingetragen"), 1)
        self.assertTrue(message.body.endswith(
            "\n\nSie erhalten diese E-Mail, weil diese Adresse in den Einstellungen der Verwaltung als E-Mail für neue "
            "Vorgänge eingetragen ist."
        ))

    def test_an_address_that_became_the_sender_gets_no_mail(self):
        self.submitted()
        GraphConfiguration.load()
        GraphConfiguration.objects.filter(id=1).update(sender_address=STAFF_ADDRESS.upper())
        self.assertEqual(staff_notifications.recipient(), "")
        self.assertEqual(self.send_all(), [])
        self.assertEqual(staff_jobs(), [])

    def test_the_reference_is_kept_only_for_staff_kinds(self):
        mail_queue.enqueue(Kind.IBAN_CHANGED, EMAIL, reference=5)
        self.assertIsNone(MailJob.objects.get(kind=Kind.IBAN_CHANGED).reference)


class DeregistrationTests(StaffMailCase):
    def setUp(self):
        super().setUp()
        self.location = make_location(egid=70_101)
        self.draw = active_point(1, self.person, self.location)
        self.feed_in = active_point(2, self.person, self.location, Direction.FEED_IN)

    def test_a_deregistration_queues_one_job_and_sends_the_mail(self):
        deregistration = deregistrations.request_deregistration(self.person, location_id=self.location.pk, today=TODAY)

        jobs = staff_jobs()
        self.assertEqual([(job.kind, job.reference) for job in jobs], [(Kind.STAFF_DEREGISTRATION_SUBMITTED, deregistration.pk)])

        sent = self.send_all()

        self.assertEqual(len(sent), 1)
        message = sent[0]
        self.assert_account_and_link(
            message, reverse("management:processes_deregistration", args=(deregistration.pk,))
        )
        self.assertTrue(message.subject.startswith("Neue Abmeldung: Konto "))
        self.assertIn("Messpunkte: 2\n", message.body)
        self.assert_no_personal_data(message, [self.draw.number, self.feed_in.number])

    def test_without_an_address_nothing_is_queued(self):
        set_address("")
        deregistrations.request_deregistration(self.person, location_id=self.location.pk, today=TODAY)
        self.assertEqual(staff_jobs(), [])

    def test_a_rolled_back_deregistration_queues_nothing(self):
        with self.assertRaises(RuntimeError), transaction.atomic():
            deregistrations.request_deregistration(self.person, location_id=self.location.pk, today=TODAY)
            raise RuntimeError("the surrounding change fails")
        self.assertEqual(staff_jobs(), [])


class AccountDeletedTests(StaffMailCase):
    def at_operator(self):
        application = self.submitted()
        application_staff.mark_operator_started(application, self.staff, TODAY, today=TODAY)
        return application

    def delete_account(self):
        with transaction.atomic():
            account_deletion.prepare(self.person, actor=self.person)
            self.person.delete_or_deactivate()

    def test_the_deletion_during_a_registration_queues_one_job_for_the_notice_and_sends_the_mail(self):
        application = self.at_operator()
        numbers = list(
            ApplicationMeteringPoint.objects.filter(building__application=application).values_list("number", flat=True)
        )
        MailJob.objects.all().delete()

        self.delete_account()

        notice = ApplicationNotice.objects.get(kind=ApplicationNotice.Kind.ACCOUNT_DELETED)
        self.assertEqual(
            [(job.kind, job.reference) for job in staff_jobs()], [(Kind.STAFF_ACCOUNT_DELETED, notice.pk)]
        )
        sent = self.send_all()
        self.assertEqual(len(sent), 1)
        message = sent[0]
        # The account is only deactivated (the contract acceptance set the retention duty): the number stays.
        self.assert_account_and_link(message, reverse("management:processes_notices"))
        self.assertIn("Messpunkte: 2\n", message.body)
        self.assert_no_personal_data(message, numbers)

    def test_a_deletion_without_a_registration_at_the_operator_sends_no_such_mail(self):
        self.submitted()
        MailJob.objects.all().delete()

        self.delete_account()

        self.assertFalse(MailJob.objects.filter(kind=Kind.STAFF_ACCOUNT_DELETED).exists())

    def test_without_the_notice_the_mail_says_an_account_and_links_to_the_notices(self):
        with translation.override("de-ch"):
            subject, body = staff_notifications.compose(Kind.STAFF_ACCOUNT_DELETED, 987654321)
        self.assertNotIn("Konto ", subject)
        self.assertIn("Ein Konto wurde gelöscht", body)
        self.assertIn(f"{settings.INSTANCE_BASE_URL}{reverse('management:processes_notices')}", body)

    def test_the_notice_is_written_also_above_the_cap_of_open_notices(self):
        for index in range(MAX_UNRESOLVED_NOTICES_PER_PERSON):
            application_notices.record(
                self.person, ApplicationNotice.Kind.NUMBER_UNAVAILABLE, numbers=[full_number(500 + index)]
            )

        notice = application_notices.record(self.person, ApplicationNotice.Kind.ACCOUNT_DELETED, egid=1, numbers=["x"])

        self.assertIsNotNone(notice)
