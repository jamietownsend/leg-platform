"""The login page and passkeys (D-156): the autofill hint of the email field, the error that names the passkey button
for every account alike, and the focus and ARIA state after a failed login. The script is tested in
``test_passkey_script.PasskeyLoginAutofillScriptTests``."""

import re
from datetime import timedelta
from unittest.mock import patch

from django.test import Client, SimpleTestCase, TestCase, override_settings, tag
from django.urls import reverse
from django.utils import translation

from leg_platform.accounts import passkey_views
from leg_platform.accounts.forms import LoginForm
from leg_platform.accounts.models import User
from leg_platform.accounts.tests.helpers import OTHER_PASSWORD, PASSWORD, create_active_user
from leg_platform.accounts.tests.test_second_factor_reset import with_second_factor
from leg_platform.accounts.tests.test_self_recovery import passkey_account

LOGIN_URL = reverse("accounts:login")
FAILED = "The email address or the password is incorrect. If you use a passkey, choose “%(button)s”."
EMPTY = "Enter your password. If you use a passkey, choose “%(button)s”."
PENDING = "Signing you in with your passkey …"
FAILED_DE = (
    "Die E-Mail-Adresse oder das Passwort ist falsch. Wenn Sie einen Passkey verwenden, wählen Sie «Mit Passkey anmelden»."
)
EMPTY_DE = "Geben Sie Ihr Passwort ein. Wenn Sie einen Passkey verwenden, wählen Sie «Mit Passkey anmelden»."


def tag_with_id(html, element_id):
    found = re.findall(rf'<input\b[^>]*\bid="{element_id}"[^>]*>', html)
    assert len(found) == 1, f"expected one input {element_id}, found {len(found)}"
    return found[0]


def alert(html):
    found = re.findall(r'<div class="alert alert-danger"[^>]*>.*?</div>', html, re.S)
    assert len(found) == 1, f"expected one alert, found {len(found)}"
    return found[0]


class LoginFormTests(SimpleTestCase):
    def test_the_email_field_offers_passkeys_in_its_autofill_and_has_the_focus(self):
        form = LoginForm()
        self.assertEqual(form.fields["username"].widget.attrs["autocomplete"], "username webauthn")
        field = str(form["username"])
        self.assertIn('autocomplete="username webauthn"', field)
        self.assertIn("autofocus", field)
        self.assertNotIn("autofocus", str(form["password"]))

    def test_a_failed_login_moves_the_focus_to_the_password_described_by_the_alert(self):
        with translation.override("de-ch"), patch("django.contrib.auth.forms.authenticate", return_value=None):
            form = LoginForm(data={"username": "someone@example.org", "password": "wrong"})
            self.assertFalse(form.is_valid())
            self.assertEqual(form.non_field_errors(), [FAILED_DE])
            username, password = str(form["username"]), str(form["password"])
        self.assertNotIn("autofocus", username)
        self.assertIn('aria-invalid="true"', username)
        self.assertIn('value="someone@example.org"', username)
        self.assertIn("autofocus", password)
        self.assertIn('aria-invalid="true"', password)
        self.assertIn('aria-describedby="login-error"', password)
        # The password is never sent back.
        self.assertNotIn("wrong", password)

    def test_an_empty_password_names_the_passkey_button_and_gets_the_focus(self):
        with translation.override("de-ch"):
            form = LoginForm(data={"username": "someone@example.org", "password": ""})
            self.assertFalse(form.is_valid())
            self.assertEqual(form.errors["password"], [EMPTY_DE])
            username, password = str(form["username"]), str(form["password"])
        self.assertNotIn("autofocus", username)
        self.assertIn("autofocus", password)
        self.assertIn('aria-invalid="true"', password)
        self.assertNotIn('aria-describedby="login-error"', password)

    def test_with_both_fields_empty_the_email_field_keeps_the_focus(self):
        with translation.override("de-ch"):
            form = LoginForm(data={"username": "", "password": ""})
            self.assertFalse(form.is_valid())
            username, password = str(form["username"]), str(form["password"])
        self.assertIn("autofocus", username)
        self.assertNotIn("autofocus", password)

    def test_the_new_texts_are_translated_in_every_catalogue(self):
        for language in ("de-ch", "fr", "it"):
            with self.subTest(language=language), translation.override(language):
                button = translation.gettext("Sign in with a passkey")
                self.assertNotEqual(button, "Sign in with a passkey")
                for source in (FAILED, EMPTY, PENDING):
                    text = translation.gettext(source)
                    self.assertNotEqual(text, source)
                    self.assertNotIn("ß", text)
                    if "%(button)s" in source:
                        self.assertIn(button, text % {"button": button})


@tag("mariadb")
class LoginErrorPageTests(TestCase):
    """The answer of a failed login is the same for every account (``docs/SECURITY.md``, section 3)."""

    @classmethod
    def setUpTestData(cls):
        create_active_user("password.person@example.org")
        with_second_factor(create_active_user("app.person@example.org"))
        passkey_account("passkey.person@example.org")
        create_active_user("blocked.person@example.org").set_status(User.Status.BLOCKED)
        create_active_user("deactivated.person@example.org").set_status(User.Status.DEACTIVATED)
        # An unverified account of a registration: no password yet.
        User.objects.create_user("unverified.person@example.org")

    def post(self, address, password, number):
        return Client().post(
            LOGIN_URL, {"username": address, "password": password}, REMOTE_ADDR=f"10.156.0.{number}"
        )

    def test_the_alert_and_the_fields_are_byte_identical_for_every_kind_of_account(self):
        cases = {
            "wrong password": ("password.person@example.org", OTHER_PASSWORD),
            "password and app, wrong password": ("app.person@example.org", OTHER_PASSWORD),
            "passkey account": ("passkey.person@example.org", PASSWORD),
            "blocked account": ("blocked.person@example.org", PASSWORD),
            "deactivated account": ("deactivated.person@example.org", PASSWORD),
            "unverified registration": ("unverified.person@example.org", PASSWORD),
            "unknown address": ("nobody.here@example.org", PASSWORD),
        }
        answers = set()
        for number, (name, (address, password)) in enumerate(cases.items(), start=1):
            with self.subTest(name):
                page = self.post(address, password, number)
                self.assertEqual(page.status_code, 200)
                self.assertNotIn("_auth_user_id", page.wsgi_request.session)
                html = page.content.decode()
                # The posted address is the only difference the page may show.
                username = tag_with_id(html, "id_username").replace(f'value="{address}"', 'value="ADDRESS"')
                answers.add((alert(html), username, tag_with_id(html, "id_password")))
        self.assertEqual(len(answers), 1, answers)
        shown_alert, username, password = answers.pop()
        self.assertEqual(shown_alert, f'<div class="alert alert-danger" role="alert" id="login-error">{FAILED_DE}</div>')
        self.assertIn('aria-describedby="login-error"', password)
        self.assertIn('aria-invalid="true"', password)
        self.assertIn("autofocus", password)
        self.assertNotIn("value=", password)
        self.assertIn('aria-invalid="true"', username)
        self.assertIn('value="ADDRESS"', username)
        self.assertNotIn("autofocus", username)

    def test_the_page_carries_the_autofill_hint_and_the_status_sentence(self):
        html = Client().get(LOGIN_URL).content.decode()
        username = tag_with_id(html, "id_username")
        self.assertIn('autocomplete="username webauthn"', username)
        self.assertIn("autofocus", username)
        self.assertIn('data-pending="Anmeldung mit Passkey läuft …"', html)
        self.assertNotIn("alert-danger", html)
        self.assertNotIn('id="login-error"', html)


@tag("mariadb")
@override_settings(INSTANCE_BASE_URL="https://portal.example.org")
class PasskeyBudgetTests(TestCase):
    """The options requests of the autofill have their own budget per client address (D-156): using it up does not
    refuse the passkey login itself, and the other way round."""

    def options(self, client):
        return client.post(reverse("accounts:passkey_options"), data='{"purpose": "login"}',
                           content_type="application/json", REMOTE_ADDR="10.156.1.1")

    def login(self, client):
        return client.post(reverse("accounts:passkey_login"), data='{"ceremony": "x", "credential": {}}',
                           content_type="application/json", REMOTE_ADDR="10.156.1.1")

    def test_used_up_options_do_not_refuse_the_login(self):
        client = Client()
        with patch.object(passkey_views, "OPTIONS_LIMITS", ((2, timedelta(minutes=5)),)):
            self.assertEqual([self.options(client).status_code for _ in range(3)], [200, 200, 429])
            # Refused as an invalid ceremony (400), not by the budget (429).
            self.assertEqual(self.login(client).status_code, 400)

    def test_a_used_up_login_budget_does_not_refuse_the_options(self):
        client = Client()
        with patch.object(passkey_views, "REQUEST_LIMITS", ((1, timedelta(minutes=5)),)):
            self.assertEqual([self.login(client).status_code for _ in range(2)], [400, 429])
            self.assertEqual(self.options(client).status_code, 200)

    def test_the_two_budgets_have_their_own_scope_and_the_login_keeps_its_limits(self):
        self.assertNotEqual(passkey_views.OPTIONS_SCOPE, passkey_views.REQUEST_SCOPE)
        self.assertEqual(passkey_views.REQUEST_LIMITS, ((30, timedelta(minutes=5)), (200, timedelta(hours=1))))
        self.assertEqual(passkey_views.OPTIONS_LIMITS, ((60, timedelta(minutes=5)), (400, timedelta(hours=1))))
