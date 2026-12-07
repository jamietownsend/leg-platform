"""The pages of the LEGs (D-080, D-086): the list (columns, triangles, filters, sort), the detail page in each state
(banner, cards, the table with its last column), the dialogs (create, quota, master data) with their refusals,
archive, restore and delete (never for an archived LEG), the returns to the place a dialog was opened from and the
flows without JavaScript. Every staff account sees and may do everything (D-086). The rules themselves are tested at
service level (``community/tests/test_leg_rules.py``); here only what the views add. The negative authorization of
every URL for anonymous, non-staff and second-factor-less accounts is in ``test_access.py`` (the route walk)."""

import re
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

from django.conf import settings
from django.test import TestCase, tag
from django.urls import reverse
from django.utils import timezone

from leg_platform.accounts.tests.helpers import VerifiedClient, create_active_user, without_tokens
from leg_platform.community import history
from leg_platform.community.history import HistoryEvent
from leg_platform.community.models import Direction, GridOperator, Leg
from leg_platform.community.tests.helpers import (
    assign_leg,
    assign_person,
    make_circuit,
    make_leg,
    make_location,
    make_metering_point,
    staff_user,
)

TODAY = timezone.localdate()
EARLIER = TODAY - timedelta(days=30)
LIST = reverse("management:legs")
HOSTILE = ("https://evil.example/x", "//evil.example/x", "/\\evil.example", "javascript:alert(1)")


@tag("mariadb")
class LegPageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.plain = create_active_user("plain.person@example.org")
        cls.staff = staff_user("staff.person@example.org")
        operator = GridOperator.load()
        operator.name = "Netzbetreiber Beispiel"
        operator.save()

        cls.circuit_a = make_circuit("TRA21359")
        cls.circuit_b = make_circuit("TRA21361")
        cls.place_a = make_location("Musterweg", "12", transformer_circuit=cls.circuit_a)
        cls.place_b = make_location("Lindenweg", "7", transformer_circuit=cls.circuit_b)
        cls.anna = create_active_user("anna.person@example.org", first_name="Anna", last_name="Muster")

        # Musterquartier: two circuits, 3 : 1, a good quota that was read today (no problem).
        cls.muster = make_leg(
            "LEG Musterquartier", production_quota_percent=Decimal("37.6"), quota_checked_on=TODAY,
            remark="Pilot Ittigen Nord",
        )
        points = {}
        for index, direction, place in (
            (1, Direction.CONSUMPTION, cls.place_a), (2, Direction.FEED_IN, cls.place_a),
            (3, Direction.CONSUMPTION, cls.place_a), (4, Direction.CONSUMPTION, cls.place_b),
        ):
            points[index] = make_metering_point(index, direction, place)
            assign_leg(points[index], cls.muster, valid_from=EARLIER)
        assign_person(points[1], cls.anna, EARLIER)
        cls.point_one = points[1]
        # Bahnhof: one circuit, consumers only and a low quota: two problems.
        cls.bahnhof = make_leg("LEG Bahnhof", production_quota_percent=Decimal("8.2"), quota_checked_on=TODAY)
        for index in (5, 6):
            assign_leg(make_metering_point(index, Direction.CONSUMPTION, cls.place_b), cls.bahnhof, valid_from=EARLIER)
        cls.neuland = make_leg("LEG Neuland")  # nothing yet: deletable
        cls.old = make_leg("LEG Alt", is_archived=True)

    def setUp(self):
        self.client = self.login(self.staff)

    def login(self, user, **kwargs):
        client = VerifiedClient(**kwargs)
        client.force_login(user)
        return client

    def detail(self, leg):
        return reverse("management:legs_detail", args=[leg.pk])

    def url(self, name, leg):
        return reverse(f"management:legs_{name}", args=[leg.pk])

    # The list -----------------------------------------------------------------------------------

    def test_the_list_shows_the_columns_the_triangles_and_the_discount_tiers(self):
        page = self.client.get(LIST)
        for text in (
            "LEG Musterquartier", "37.6 %", "3 : 1", "Basis-Rabatt", "Preisoptimiert", "8.2 %", "2 : 0",
            "Produktionsquote", "Teilnehmer", "Rabattstufe", "Messpunkte", "Probleme filtern (1)",
            "Problem: Produktionsquote unter 10 %", "Problem: kein Produzent in der LEG",
            "Verhältnis von Konsumenten zu Produzenten.", "Mindestens 5 % sind gesetzlich nötig.",
            "Die Netzbetreiber Beispiel bestimmt den tatsächlichen Rabatt.",
        ):
            self.assertContains(page, text)
        # A LEG without metering points: "–", no tier and no triangle; archived ones are not in this view.
        self.assertNotContains(page, "LEG Alt")
        self.assertContains(page, "LEG Neuland")
        # The remark is not in the list; the buttons "Print" (D-082) and "Create LEG" are in the head.
        for text in ("Pilot Ittigen Nord", "Nur Verbraucher", "knapp"):
            self.assertNotIn(text, without_tokens(page))
        self.assertContains(page, ">Drucken</a>")
        self.assertContains(page, "LEG anlegen")
        # The name is plain text, the icon at the right is the link to the page; the columns have their handle.
        self.assertContains(page, f'href="{self.detail(self.muster)}"')
        self.assertContains(page, 'class="mgmt-grip"')

    def test_the_default_order_is_the_name_and_each_column_sorts(self):
        client = self.client

        def order(**params):
            content = client.get(LIST, params).content.decode()
            return sorted(
                ("LEG Bahnhof", "LEG Musterquartier", "LEG Neuland"),
                key=lambda name: content.index(f'title="{name}"'),
            )

        self.assertEqual(order(), ["LEG Bahnhof", "LEG Musterquartier", "LEG Neuland"])
        self.assertEqual(order(sort="name", dir="desc")[0], "LEG Neuland")
        self.assertEqual(order(sort="quota")[:2], ["LEG Bahnhof", "LEG Musterquartier"])
        self.assertEqual(order(sort="quota", dir="desc")[:2], ["LEG Musterquartier", "LEG Bahnhof"])
        self.assertEqual(order(sort="points", dir="desc")[0], "LEG Musterquartier")
        self.assertEqual(order(sort="tier")[-1], "LEG Neuland")  # no tier: last
        self.assertEqual(order(sort="nonsense")[0], "LEG Bahnhof")  # an unknown column is the default
        # The pages of the list are cut from the sorted rows; a page beyond the end shows the last one.
        for params in ({"per": "30", "page": "9"}, {"per": "all"}, {"per": "x", "page": "-1"}):
            self.assertContains(client.get(LIST, params), "LEG Musterquartier")
        self.assertContains(client.get(LIST, {"per": "all"}), "1–3 von 3 LEGs")

    def test_search_display_and_the_problem_filter_come_from_the_address(self):
        client = self.client
        names = ("LEG Bahnhof", "LEG Musterquartier", "LEG Neuland", "LEG Alt")

        def shown(**params):
            content = client.get(LIST, params).content.decode()
            return [name for name in names if f'title="{name}"' in content]

        self.assertEqual(shown(q="tra21361"), ["LEG Bahnhof", "LEG Musterquartier"])
        self.assertEqual(shown(q="Pilot"), [])  # the remark is never searched
        self.assertEqual(shown(display="archived"), ["LEG Alt"])
        self.assertEqual(shown(display="x"), ["LEG Bahnhof", "LEG Musterquartier", "LEG Neuland"])
        self.assertEqual(shown(problems="1"), ["LEG Bahnhof"])
        # The button counts the current view: with a search that finds no problem it is gone.
        self.assertNotContains(client.get(LIST, {"q": "Muster"}), "Probleme filtern")
        self.assertContains(client.get(LIST, {"q": "no such leg"}), "Noch keine LEGs. Legen Sie die erste LEG an.")

    def test_the_menu_has_the_entry_and_the_other_pages_link_to_the_pages_of_the_leg(self):
        client = self.client
        page = client.get(LIST)
        self.assertContains(page, 'class="frame-item is-active" href="/management/legs/" aria-current="page"')
        # The list of the metering points and the page of a location link to the page of the LEG.
        self.assertContains(client.get(reverse("management:metering_points")), f'href="{self.detail(self.muster)}"')
        self.assertContains(client.get(reverse("management:locations_detail", args=[self.place_a.pk])), self.detail(self.muster))

    # The detail page ----------------------------------------------------------------------------

    def test_the_detail_page_shows_the_banner_the_cards_and_the_table_of_the_metering_points(self):
        page = self.client.get(self.detail(self.bahnhof))
        for text in (
            "← Zurück zu LEGs", "LEG Bahnhof", "2 Messpunkte", "Problem: Produktionsquote unter 10 %",
            "Problem: kein Produzent in der LEG", "Produktionsquote", "8.2 %", TODAY.strftime("%d.%m.%Y"), "Unter 10 %",
            "Die Quote kommt aus dem Netzbetreiber Beispiel-LEG-Portal. Mindestens 5 % sind gesetzlich nötig.",
            "Stammdaten", "Keine",
            "Zusammensetzung", "2 : 0", "Preisoptimiert", "TRA21361", "Messpunkte dieser LEG", "LEG archivieren",
            "keine Person", "eigenes", "Grün: schon im eigenen LEG.", "Information: Rabattstufe",
        ):
            self.assertContains(page, text)
        self.assertNotIn("BKW", without_tokens(page))
        self.assertNotContains(page, "LEG löschen")  # it has a history
        self.assertNotContains(page, "Ausreichend")
        # Every row can change its LEG through the shared dialog, and comes back to this page.
        point = self.bahnhof.assignments.first().metering_point
        self.assertContains(page, f'href="{reverse("management:metering_points_leg", args=[point.pk])}?next=')
        self.assertContains(page, "LEG für diesen Messpunkt wechseln")

    def test_below_1440_px_the_metering_points_are_cards_and_never_a_table_that_scrolls_sideways(self):
        # Tester finding (real browser): at 1024 and 1280 px the seven columns overflowed the card and cut the circuit.
        page = self.client.get(self.detail(self.bahnhof)).content.decode()
        self.assertIn('class="mgmt-table-view mgmt-members-view"', page)
        self.assertIn('class="mgmt-cards-view mgmt-members-cards"', page)
        css = (Path(settings.BASE_DIR) / "leg_platform/management/static/management/css/management.css").read_text(
            encoding="utf-8"
        )
        rule = re.search(r"@media \(min-width: 761px\) and \(max-width: 1439px\) \{(.*?)\n\}", css, re.S).group(1)
        self.assertRegex(rule, r"\.mgmt-members-view \{\s*display: none;")
        self.assertRegex(rule, r"\.mgmt-members-cards \{\s*display: block;")

    def test_a_leg_of_several_circuits_recommends_the_leg_of_its_own_and_has_no_banner_without_a_problem(self):
        client = self.client
        page = client.get(self.detail(self.muster))
        self.assertNotContains(page, "Problem:")  # no problem, no banner
        for text in (
            "37.6 %", "✓", "Ausreichend", "Pilot Ittigen Nord", "3 : 1", "Basis-Rabatt", "TRA21359", "TRA21361",
            "Anna Muster", "kein eigenes", "Blau: Wechsel empfohlen.", "Grau: kein eigenes LEG.",
        ):
            self.assertContains(page, text)
        # The metering point in circuit B is recommended the LEG that covers only B; the ones in A have none.
        self.assertContains(page, 'class="mgmt-action-state is-recommend" title="Blau: Wechsel empfohlen.">LEG Bahnhof<')
        self.assertContains(page, 'class="mgmt-action-state is-none"')
        self.assertNotContains(page, 'class="mgmt-action-state is-own"')
        # The table sorts by every heading; an unknown column is the default.
        content = client.get(self.detail(self.muster), {"sort": "address", "dir": "desc"}).content.decode()
        self.assertLess(content.index("Musterweg 12"), content.index("Lindenweg 7"))
        self.assertContains(client.get(self.detail(self.muster), {"sort": "x"}), self.point_one.number[:13])

    def test_the_table_names_the_occupants_and_links_to_the_locations_and_the_dialog(self):
        page = self.client.get(self.detail(self.muster))
        self.assertContains(page, "4 Messpunkte")
        self.assertContains(page, "Messpunkte dieser LEG")
        self.assertContains(page, self.point_one.number[:13])
        self.assertContains(page, "Anna Muster")  # the person of the first point is named
        self.assertContains(page, "keine Person")  # the others have none
        self.assertContains(page, "mgmt-swap")
        self.assertContains(page, f'href="{reverse("management:locations_detail", args=[self.place_a.pk])}"')
        self.assertContains(page, "Bearbeiten")
        self.assertContains(page, "LEG archivieren")

    def test_the_buttons_depend_on_the_history_and_the_archive_state(self):
        fresh = self.client.get(self.detail(self.neuland))
        self.assertContains(fresh, "LEG löschen")
        self.assertNotContains(fresh, "LEG archivieren")
        self.assertNotContains(self.client.get(self.detail(self.muster)), "LEG löschen")  # history
        # An archived LEG offers only the restore, also though it has no history and could be deleted (D-086).
        archived = self.client.get(self.detail(self.old))
        self.assertContains(archived, "LEG wiederherstellen")
        self.assertContains(archived, "archiviert")
        for text in ("LEG löschen", "LEG archivieren", self.url("delete", self.old)):
            self.assertNotContains(archived, text)

    # The dialogs --------------------------------------------------------------------------------

    def test_a_metering_point_without_a_leg_is_assigned_from_the_page_of_the_leg(self):
        loose = make_metering_point(20, Direction.CONSUMPTION, self.place_a)
        elsewhere = self.point_one  # has a LEG: not offered, "Change LEG" moves it
        archived_point = make_metering_point(21, is_archived=True)
        url = self.url("metering_point_assign", self.neuland)
        page = self.client.get(url)
        self.assertContains(page, "Messpunkt zuordnen")
        self.assertContains(page, f'<option value="{loose.pk}">')
        self.assertNotContains(page, f'<option value="{elsewhere.pk}">')
        self.assertNotContains(page, f'<option value="{archived_point.pk}">')
        self.assertContains(page, "Ab diesem Tag gehört der Messpunkt zu dieser LEG.")
        # UX-013: the lead names the LEG in words that read well; UX-011: a point without a location says so.
        self.assertContains(page, "Er wird der LEG «%s» zugeordnet." % self.neuland.name)
        self.assertNotContains(page, "Er kommt zur LEG")
        self.assertContains(page, "Gültig ab")
        bare = make_metering_point(23)  # no location at all
        page = self.client.get(url)
        self.assertRegex(page.content.decode(), rf'<option value="{bare.pk}">[^<]* · [^<]* · kein Standort</option>')
        # Nothing is chosen in advance: the empty option that says so is the selected one.
        self.assertContains(page, '<option value="" selected>Noch kein Messpunkt gewählt</option>')
        before = self.client.post(url, {"valid_from": TODAY.isoformat()})
        self.assertEqual(before.status_code, 200)
        done = self.client.post(url, {"metering_point": str(loose.pk), "valid_from": TODAY.isoformat()})
        self.assertRedirects(done, self.detail(self.neuland), fetch_redirect_response=False)
        self.assertEqual(loose.leg_assignments.get().leg, self.neuland)
        # The page of the LEG offers the action, with the new point listed.
        self.assertContains(self.client.get(self.detail(self.neuland)), self.url("metering_point_assign", self.neuland))

    def test_the_assignment_from_the_page_of_a_leg_refuses_what_is_not_offered(self):
        archived_point = make_metering_point(21, is_archived=True)
        url = self.url("metering_point_assign", self.neuland)
        before = Leg.objects.count(), self.point_one.leg_assignments.count()
        for forged in (str(self.point_one.pk), str(archived_point.pk), "999999", "-1", "abc", "9" * 40, ""):
            with self.subTest(forged=forged[:12]):
                self.assertEqual(
                    self.client.post(url, {"metering_point": forged, "valid_from": TODAY.isoformat()}).status_code, 200
                )
        self.assertEqual((Leg.objects.count(), self.point_one.leg_assignments.count()), before)
        self.assertFalse(archived_point.leg_assignments.exists())
        # An archived LEG offers no dialog and takes no point, also not by a direct post.
        gone = self.client.post(
            self.url("metering_point_assign", self.old),
            {"metering_point": str(make_metering_point(22).pk), "valid_from": TODAY.isoformat()}, follow=True,
        )
        self.assertContains(gone, "Diese LEG ist archiviert.")
        self.assertEqual(self.client.get(self.url("metering_point_assign", self.old)).status_code, 302)
        self.assertEqual(self.client.get(reverse("management:legs_metering_point_assign", args=[999999])).status_code, 404)

    def test_the_dialog_says_so_when_every_metering_point_has_a_leg(self):
        page = self.client.get(self.url("metering_point_assign", self.neuland))
        self.assertContains(page, "Alle Messpunkte gehören bereits zu einer LEG.")
        self.assertNotContains(page, "Messpunkt zuordnen</button>")

    def test_creating_a_leg_checks_the_name_and_the_date_and_returns_to_the_list(self):
        client = self.client
        create = reverse("management:legs_new")
        page = client.get(create)
        for text in (
            "LEG anlegen", "Eine LEG ist ein virtueller Netzzusammenschluss. Messpunkte ordnen Sie der LEG danach zu.",
            "z. B. LEG Musterquartier", "(optional)", "Geprüft am", "Bemerkung", "Abbrechen", 'type="date"',
            "leg-quota.js", f'data-today="{TODAY.isoformat()}"', "Kann auch über 100 % liegen.",
            "Erforderlich, wenn eine Quote eingegeben wird.", 'data-check="decimal"',
        ):
            self.assertContains(page, text)
        self.assertNotContains(page, "Speichern</button>")  # the button names the action
        self.assertNotContains(page, f'value="{TODAY.isoformat()}"')  # no quota: no date
        # A name in use (the case does not matter): the message under the field, nothing saved.
        refused = client.post(create, {"name": "leg musterquartier", "quota": "", "checked_on": ""})
        self.assertContains(refused, "Dieser Name wird bereits verwendet.")
        self.assertEqual(Leg.objects.filter(name__iexact="leg musterquartier").count(), 1)
        # A quota needs its date; the quota is a percentage; the day of the reading is not in the future.
        self.assertContains(client.post(create, {"name": "LEG X", "quota": "20"}), "Bitte füllen Sie dieses Feld aus.")
        self.assertEqual(client.post(create, {"name": "LEG X", "quota": "-1", "checked_on": TODAY.isoformat()}).status_code, 200)
        self.assertContains(client.post(create, {"name": "LEG X", "quota": "abc", "checked_on": TODAY.isoformat()}), "Zahl")
        tomorrow = (TODAY + timedelta(days=1)).isoformat()
        self.assertContains(
            client.post(create, {"name": "LEG X", "quota": "20", "checked_on": tomorrow}), "nicht in der Zukunft"
        )
        self.assertFalse(Leg.objects.filter(name="LEG X").exists())
        # A decimal comma is accepted; the new LEG is in the list with its quota.
        done = client.post(create, {"name": "LEG Neu", "quota": "37,6", "checked_on": EARLIER.isoformat(), "remark": "x"})
        leg = Leg.objects.get(name="LEG Neu")
        self.assertRedirects(done, f"{self.detail(leg)}?new=1&next=%2Fmanagement%2Flegs%2F", fetch_redirect_response=False)
        self.assertEqual((leg.production_quota_percent, leg.quota_checked_on), (Decimal("37.60"), EARLIER))
        self.assertContains(client.get(self.detail(leg), {"new": "1"}), "LEG angelegt. Weiter: Messpunkte der LEG zuordnen.")
        # A quota above 100 is a quota (D-089); a number that cannot be one is refused with the message of the field.
        self.assertEqual(
            client.post(create, {"name": "LEG Hoch", "quota": "204,1", "checked_on": EARLIER.isoformat()}).status_code, 302
        )
        self.assertContains(
            client.post(create, {"name": "LEG X", "quota": "1000", "checked_on": EARLIER.isoformat()}),
            "Die Quote muss zwischen 0 und 999.99 % liegen.",
        )
        self.assertEqual(history.entries_for(leg).get().event, HistoryEvent.CREATED)
        self.assertContains(client.get(LIST), "37.6 %")
        # Without a quota the date is dropped, whatever the form sent.
        client.post(create, {"name": "LEG Ohne", "quota": "", "checked_on": EARLIER.isoformat()})
        self.assertIsNone(Leg.objects.get(name="LEG Ohne").quota_checked_on)

    def test_editing_the_quota_and_the_master_data(self):
        client = self.client
        quota = self.url("quota", self.bahnhof)
        page = client.get(quota)
        for text in (
            "Produktionsquote bearbeiten", "Die Quote steht im Netzbetreiber Beispiel-LEG-Portal.", 'value="8.2"',
            f'value="{TODAY.isoformat()}"', "%",
        ):
            self.assertContains(page, text)
        self.assertContains(client.post(quota, {"quota": "9", "checked_on": ""}), "Bitte füllen Sie dieses Feld aus.")
        done = client.post(quota, {"quota": "9,5", "checked_on": TODAY.isoformat(), "next": self.detail(self.bahnhof)})
        self.assertRedirects(done, self.detail(self.bahnhof), fetch_redirect_response=False)
        self.bahnhof.refresh_from_db()
        self.assertEqual(self.bahnhof.production_quota_percent, Decimal("9.50"))
        self.assertTrue(history.entries_for(self.bahnhof).filter(event=HistoryEvent.QUOTA_CHANGED).exists())
        # An empty quota removes the quota and the date.
        client.post(quota, {"quota": "", "checked_on": TODAY.isoformat()})
        self.bahnhof.refresh_from_db()
        self.assertEqual((self.bahnhof.production_quota_percent, self.bahnhof.quota_checked_on), (None, None))

        edit = self.url("edit", self.muster)
        page = client.get(edit)
        for text in ("Stammdaten bearbeiten", "Name und Bemerkung der LEG. Die Bemerkung ist nur intern.", "Pilot Ittigen Nord"):
            self.assertContains(page, text)
        self.assertContains(client.post(edit, {"name": "LEG Bahnhof"}), "Dieser Name wird bereits verwendet.")
        self.assertContains(client.post(edit, {"name": ""}), "Bitte füllen Sie dieses Feld aus.")
        client.post(edit, {"name": "LEG Musterquartier", "remark": "neu"})  # the own name is no duplicate
        self.muster.refresh_from_db()
        self.assertEqual((self.muster.name, self.muster.remark), ("LEG Musterquartier", "neu"))

    def test_a_dialog_returns_only_to_a_page_of_this_site(self):
        client = self.client
        for hostile in HOSTILE:
            page = client.get(self.url("quota", self.neuland), {"next": hostile})
            self.assertNotContains(page, "evil.example")
            done = client.post(self.url("edit", self.neuland), {"name": "LEG Neuland", "next": hostile})
            self.assertRedirects(done, self.detail(self.neuland), fetch_redirect_response=False)

    # Archive, restore, delete -------------------------------------------------------------------

    def test_archive_and_restore_are_logged_and_only_a_post(self):
        post = self.url("archive", self.muster)
        client = self.client
        done = client.post(post, {"next": self.detail(self.muster)})
        self.assertRedirects(done, self.detail(self.muster), fetch_redirect_response=False)
        self.muster.refresh_from_db()
        self.assertTrue(self.muster.is_archived)
        client.post(post, {"archive": "0"})
        self.muster.refresh_from_db()
        self.assertFalse(self.muster.is_archived)
        self.assertEqual(
            [e.event for e in history.entries_for(self.muster)], [HistoryEvent.ARCHIVED, HistoryEvent.UNARCHIVED]
        )
        self.assertEqual(client.get(post).status_code, 405)  # a button, never a link

    def test_delete_asks_first_and_is_only_possible_without_a_history(self):
        client = self.client
        question = client.get(self.url("delete", self.neuland))
        self.assertContains(question, "Die LEG LEG Neuland wird endgültig gelöscht.")
        self.assertContains(question, "LEG löschen")
        self.assertEqual(client.get(self.url("delete", self.muster)).status_code, 404)  # a history
        refused = client.post(self.url("delete", self.muster), follow=True)
        self.assertContains(refused, "Diese LEG hat einen Verlauf und kann nicht gelöscht werden.")
        self.assertTrue(Leg.objects.filter(pk=self.muster.pk).exists())
        done = client.post(self.url("delete", self.neuland))
        self.assertRedirects(done, LIST, fetch_redirect_response=False)
        self.assertFalse(Leg.objects.filter(pk=self.neuland.pk).exists())
        self.assertEqual(client.get(self.url("delete", self.neuland)).status_code, 404)

    def test_an_archived_leg_is_never_deleted_not_even_without_a_history(self):
        # "LEG Alt" is archived and has no history, so by the history alone it would be deletable (D-086).
        url = self.url("delete", self.old)
        for method in (self.client.get, self.client.post):
            response = method(url, follow=True)
            self.assertEqual(response.redirect_chain, [(self.detail(self.old), 302)])
            self.assertContains(response, "Diese LEG ist archiviert.")
            self.assertTrue(Leg.objects.filter(pk=self.old.pk).exists())

    def test_every_post_is_protected_by_the_csrf_token(self):
        client = self.login(self.staff, enforce_csrf_checks=True)
        for url, data in (
            (reverse("management:legs_new"), {"name": "LEG Csrf"}), (self.url("quota", self.muster), {}),
            (self.url("edit", self.muster), {"name": "LEG Csrf"}), (self.url("archive", self.muster), {}),
            (self.url("delete", self.neuland), {}),
        ):
            self.assertEqual(client.post(url, data).status_code, 403, url)
        self.assertFalse(Leg.objects.filter(name="LEG Csrf").exists())
        self.assertTrue(Leg.objects.filter(pk=self.neuland.pk).exists())

    def test_a_normal_account_sees_nothing_and_an_unknown_leg_is_not_found(self):
        for url in (LIST, self.detail(self.muster)):
            self.assertEqual(self.login(self.plain).get(url).status_code, 404)
        self.assertEqual(self.client.get(reverse("management:legs_detail", args=[999999])).status_code, 404)
