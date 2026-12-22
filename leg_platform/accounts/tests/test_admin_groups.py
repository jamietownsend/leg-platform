"""The admin groups as blocks of the side navigation in the spec's order (admin spec section 2, D-150)."""

from django.test import TestCase
from django.urls import reverse

from leg_platform.accounts.tests.helpers import VerifiedClient, create_active_user


class AdminGroupTests(TestCase):
    def setUp(self):
        self.superuser = create_active_user("admin.groups.superuser@example.org")
        self.superuser.set_privileges(is_staff=True, is_superuser=True)
        self.client_obj = VerifiedClient()
        self.client_obj.force_login(self.superuser)

    def test_the_groups_are_native_blocks_that_are_all_open(self):
        # D-150: no group is closed by the page (the start page has no current page, a page of one group does not close the
        # others); a person may close one with the keyboard or the mouse, without a script.
        for url in (reverse("admin:index"), reverse("admin:logmenu")):
            with self.subTest(url=url):
                html = self.client_obj.get(url).content.decode("utf-8")
                for key in ("users", "content", "data", "system"):
                    self.assertIn(f'<details class="admin-group app-{key}" open>', html)
                    self.assertNotIn(f'<details class="admin-group app-{key}">', html)

    def test_the_system_entries_are_in_the_spec_order(self):
        html = self.client_obj.get(reverse("admin:index")).content.decode("utf-8")
        urls = [
            reverse("admin:addresses_importrequest_changelist"),
            reverse("admin:addresses_housekeepingstatus_changelist"),
            reverse("admin:logmenu"),
            reverse("admin:logs"),
            reverse("admin:failed_logins"),
        ]
        positions = [html.index(f'href="{url}"') for url in urls]
        self.assertEqual(positions, sorted(positions))
