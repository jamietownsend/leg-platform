"""The block "Notifications" of the settings page (D-155): the email for new processes. Every staff account may save it
(D-086); one plain address or nothing; no display name, no list, no line break (no header injection), never the sender of
the portal; the change is in the history without the address; customers and visitors cannot save it."""

from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.test import Client, TestCase, tag
from django.urls import reverse

from leg_platform.accounts.models import SecurityEvent
from leg_platform.accounts.tests.helpers import VerifiedClient, create_active_user, instance_mail_addresses
from leg_platform.community import history, settings_service
from leg_platform.community.application_common import ApplicationError
from leg_platform.community.history import HistoryEvent
from leg_platform.community.models import HistoryEntry, ManagementSettings
from leg_platform.community.tests.helpers import staff_user

SETTINGS = reverse("management:settings")
URL = reverse("management:settings_notifications")
SENDER = "portal.sender@example.org"
ADDRESS = "processes@example.org"


def stored():
    return ManagementSettings.load().notification_email


def entries():
    return list(
        HistoryEntry.objects.filter(event=HistoryEvent.NOTIFICATION_EMAIL_CHANGED).order_by("pk").values_list(
            "detail", flat=True
        )
    )


@tag("mariadb")
@instance_mail_addresses(sender_address=SENDER)
class NotificationEmailPageTests(TestCase):
    # The page checks the sender address of the cards against the (here empty) directory file.
    databases = {"default", "addresses"}

    @classmethod
    def setUpTestData(cls):
        cls.staff = staff_user("notification.staff@example.org")  # no group, no permission
        cls.plain = create_active_user("notification.plain@example.org")

    def setUp(self):
        self.client = self.login(self.staff)

    def login(self, user):
        client = VerifiedClient()
        client.force_login(user)
        return client

    def test_the_page_shows_the_block_with_its_own_button(self):
        html = self.client.get(SETTINGS).content.decode()
        self.assertIn(f'action="{URL}"', html)
        self.assertIn("Benachrichtigungen", html)
        self.assertIn("E-Mail für neue Vorgänge", html)
        self.assertIn("Adresse speichern", html)

    def test_a_staff_account_saves_the_address_with_a_history_without_it_and_a_get_leads_back(self):
        self.assertRedirects(self.client.get(URL), SETTINGS, fetch_redirect_response=False)

        response = self.client.post(URL, {"notification_email": f"  {ADDRESS} "})

        self.assertRedirects(response, SETTINGS, fetch_redirect_response=False)
        self.assertEqual(stored(), ADDRESS)
        self.assertEqual(entries(), [{"set": True}])
        entry = HistoryEntry.objects.get(event=HistoryEvent.NOTIFICATION_EMAIL_CHANGED)
        self.assertEqual(entry.actor_id, self.staff.pk)
        self.assertNotIn("example.org", str(entry.detail))
        self.assertEqual(entry.subject_type, history.SETTINGS)
        # Also a security event (the change redirects the mails about every new process), with the actor only.
        event = SecurityEvent.objects.get(event=SecurityEvent.Event.STAFF_NOTIFICATION_EMAIL_CHANGED)
        self.assertEqual((event.actor_id, event.account_id), (self.staff.pk, None))
        self.assertIn(event.event, SecurityEvent.LONG_RETENTION)
        self.assertTrue(event.long_retention)

    def test_the_same_address_writes_no_history_and_an_empty_one_switches_the_mails_off(self):
        self.client.post(URL, {"notification_email": ADDRESS})
        self.client.post(URL, {"notification_email": ADDRESS})
        self.assertEqual(entries(), [{"set": True}])

        self.assertEqual(self.client.post(URL, {"notification_email": ""}).status_code, 302)

        self.assertEqual(stored(), "")
        self.assertEqual(entries(), [{"set": True}, {"set": False}])
        self.assertEqual(
            SecurityEvent.objects.filter(event=SecurityEvent.Event.STAFF_NOTIFICATION_EMAIL_CHANGED).count(), 2
        )

    def test_only_one_plain_address_is_accepted(self):
        for bad in (
            "not an address",
            "processes@example",
            "Processes <processes@example.org>",
            "processes@example.org, other@example.org",
            "processes@example.org;other@example.org",
            # Header injection: a line break followed by another header.
            "processes@example.org\nBcc: other@example.org",
            "processes@example.org\r\nBcc: other@example.org",
            "processes@example.org\rBcc: other@example.org",
            "pröcesses@example.org",
            "a" * 250 + "@example.org",
        ):
            with self.subTest(bad=bad):
                response = self.client.post(URL, {"notification_email": bad})
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, "mgmt-field-error")
                self.assertEqual(stored(), "")
        self.assertEqual(entries(), [])

    def test_the_sender_of_the_portal_is_refused(self):
        for value in (SENDER, SENDER.upper()):
            with self.subTest(value=value):
                response = self.client.post(URL, {"notification_email": value})
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, "Absender")
        self.assertEqual(stored(), "")

    def test_the_other_settings_are_not_touched(self):
        before = ManagementSettings.load()
        self.client.post(URL, {"notification_email": ADDRESS})
        after = ManagementSettings.load()
        for name in ("country_code", "identifier", "warning_threshold_percent", "sender_street", "reminder_after_days"):
            self.assertEqual(getattr(after, name), getattr(before, name), name)

    def test_a_customer_and_a_visitor_cannot_save_it(self):
        self.assertEqual(self.login(self.plain).post(URL, {"notification_email": ADDRESS}).status_code, 404)
        self.assertEqual(Client().post(URL, {"notification_email": ADDRESS}).status_code, 302)
        self.assertEqual(stored(), "")
        self.assertEqual(entries(), [])

    def test_the_service_refuses_a_customer_and_checks_the_address_again(self):
        with self.assertRaises(ApplicationError):
            settings_service.set_notification_email(ADDRESS, self.plain)
        with self.assertRaises(ValidationError):
            settings_service.set_notification_email("processes@example.org\nBcc: other@example.org", self.staff)
        self.assertEqual(stored(), "")

    def test_a_refusal_of_the_service_after_the_form_check_is_shown_on_the_form(self):
        # The sender may be set to the same address between the form check and the save: no error page, a message.
        refusal = ValidationError(settings_service.SAME_AS_SENDER, code="same_as_sender")
        with patch.object(settings_service, "clean_notification_email", side_effect=refusal):
            response = self.client.post(URL, {"notification_email": ADDRESS})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "mgmt-field-error")
        self.assertEqual(stored(), "")
        self.assertEqual(entries(), [])

    def test_an_account_that_lost_its_staff_access_meanwhile_is_refused(self):
        with patch.object(settings_service, "staff_actor", side_effect=ApplicationError("not_allowed")):
            response = self.client.post(URL, {"notification_email": ADDRESS})
        self.assertEqual(response.status_code, 404)
        self.assertEqual(stored(), "")
