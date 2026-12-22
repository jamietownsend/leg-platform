"""The frame of the administration (D-150): the side navigation on every page, the breadcrumb with the group, the way back
with Django's preserved filters, the notice for narrow windows, the colours, and the rule that the frame shows what
``PortalAdminSite.get_app_list`` allows and nothing more. The rights themselves are tested in the admin tests."""

import re
from html import unescape
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote, urlsplit

from unittest import mock

from django.conf import settings
from django.contrib import admin
from django.contrib.admin.templatetags import admin_list
from django.contrib.auth.models import Group, Permission
from django.core.exceptions import ImproperlyConfigured
from django.template import Context, Template
from django.test import Client, RequestFactory, SimpleTestCase, TestCase, override_settings, tag
from django.urls import reverse
from django.utils import translation

from leg_platform.accounts.admin_boolean import install_translated_boolean_icon, translated_boolean_icon
from leg_platform.accounts.models import EmailText, LogNotificationSettings, User
from leg_platform.accounts.tests.helpers import VerifiedClient, create_active_user
from leg_platform.branding import contrast

ROOT = Path(settings.BASE_DIR) / "leg_platform"
CSS = (ROOT / "static" / "css" / "admin-portal.css").read_text(encoding="utf-8")
NOTICE = "Diese Seite ist für Desktop-Auflösung ausgelegt; mobile Ansicht nicht verfügbar."
NO_RIGHTS = "Ihr Konto hat noch keine Rechte in der Verwaltung. Bitte wenden Sie sich an einen Systemadministrator."
INDEX = reverse("admin:index")
GROUP_KEYS = ("users", "content", "data", "system")


def client_of(user):
    client = VerifiedClient()
    client.force_login(user)
    return client


def staff_with(email, *codenames):
    """A staff account with exactly these rights (no group)."""
    staff = create_active_user(email)
    staff.set_privileges(is_staff=True, is_superuser=False)
    staff.user_permissions.set(Permission.objects.filter(codename__in=codenames))
    return staff


def element_html(html, class_name):
    """The markup of the first element with this class, up to its own closing tag (void tags have none); "" if it is not closed."""
    from html.parser import HTMLParser

    void = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}

    class Finder(HTMLParser):
        depth = None
        start = end = None

        def handle_starttag(self, tag, attrs):
            if self.start is None and class_name in (dict(attrs).get("class") or "").split():
                self.start, self.depth = self.getpos(), 1
            elif self.depth is not None and self.end is None and tag not in void:
                self.depth += 1

        def handle_endtag(self, tag):
            if self.depth is not None and self.end is None and tag not in void:
                self.depth -= 1
                if self.depth == 0:
                    self.end = self.getpos()

    finder = Finder()
    finder.feed(html)
    if finder.start is None or finder.end is None:
        return ""
    lines = html.split("\n")

    def offset(position):
        return sum(len(line) + 1 for line in lines[: position[0] - 1]) + position[1]

    return html[offset(finder.start) : offset(finder.end)]


def sidebar_of(html):
    """The side navigation as ``[(key, title, [(href, name), ...]), ...]``; None where the page has none."""
    found = re.search(r'<nav id="nav-sidebar"[^>]*>(.*?)</nav>', html, re.S)
    if found is None:
        return None
    groups = []
    for key, body in re.findall(r'<details class="admin-group app-([a-z]+)" open>(.*?)</details>', found.group(1), re.S):
        title = unescape(re.search(r'<summary class="admin-group-title">(.*?)</summary>', body, re.S).group(1))
        entries = [
            (href, unescape(name)) for href, name in re.findall(r'<li><a href="([^"]+)"[^>]*>(.*?)</a></li>', body, re.S)
        ]
        groups.append((key, title, entries))
    return groups


def allowed_by_the_site(user):
    """What ``get_app_list`` shows to this account, in the form of ``sidebar_of``."""
    request = RequestFactory().get(INDEX)
    request.user = user
    with translation.override("de-ch"):
        return [
            (
                group["app_label"],
                str(group["name"]),
                [(model["admin_url"], str(model["name"])) for model in group["models"]],
            )
            for group in admin.site.get_app_list(request)
        ]


def start_cards_of(html):
    """The entries of the group cards of the start page: ``{key: [href, ...]}``."""
    cards = {}
    for key, body in re.findall(r'<section class="group-card" id="group-([a-z]+)"[^>]*>(.*?)</section>', html, re.S):
        cards[key] = re.findall(r'<li><a href="([^"]+)">', body)
    return cards


class FrameTemplateTests(SimpleTestCase):
    def test_the_frame_keeps_the_blocks_of_djangos_base_template(self):
        # The frame is Django's ``admin/base.html`` with the same blocks; a Django upgrade that adds or removes a block has
        # to be looked at (D-150).
        from django.contrib.admin import __file__ as admin_init

        pattern = r"\{% block ([\w-]+)"
        django_blocks = set(
            re.findall(pattern, (Path(admin_init).parent / "templates" / "admin" / "base.html").read_text(encoding="utf-8"))
        )
        own_blocks = set(re.findall(pattern, (ROOT / "templates" / "admin" / "base.html").read_text(encoding="utf-8")))
        self.assertEqual(own_blocks - django_blocks, {"desktop-notice"})
        self.assertEqual(django_blocks - own_blocks, set())

    def test_no_admin_template_has_inline_code_or_an_external_resource(self):
        # The CSP allows the own origin only: no inline script or style, no event handler, no external address.
        templates = [*ROOT.glob("templates/admin/**/*.html"), *ROOT.glob("*/templates/admin/**/*.html")]
        self.assertGreater(len(templates), 30)
        for path in templates:
            text = path.read_text(encoding="utf-8")
            with self.subTest(template=path.relative_to(ROOT).as_posix()):
                self.assertNotRegex(text, r"<style\b|\sstyle\s*=|\son[a-z]+\s*=|javascript:")
                for tag_text in re.findall(r"<script\b[^>]*>", text):
                    self.assertIn("src=", tag_text)
                self.assertNotRegex(text, r"""<(?:link|script|img|iframe|source)\b[^>]*(?:href|src)=["']https?://""")

    def test_the_new_texts_are_translated_in_every_language_and_have_no_sharp_s(self):
        texts = (
            "This page is designed for desktop resolution; the mobile view is not available.",
            "Go to the navigation (below the page content)",
            "Hidden tasks",
            "Access and rights",
            "List of results",
        )
        for language in ("de-ch", "fr", "it"):
            with translation.override(language):
                for text in texts:
                    with self.subTest(language=language, text=text):
                        translated = translation.gettext(text)
                        self.assertNotEqual(translated, text)
                        self.assertNotIn("ß", translated)
                back = translation.gettext("Back to %(name)s") % {"name": "X"}
                self.assertNotEqual(back, "Back to X")
                self.assertNotIn("ß", back)
        with translation.override("de-ch"):
            self.assertEqual(translation.gettext(texts[0]), NOTICE)

    def test_the_frame_uses_nothing_that_only_django_6_1_has(self):
        # The declared minimum is Django 6.0.11 (pyproject.toml, requirements/minimum-constraints.txt, the CI matrix
        # "minimum"): ``csp_nonce_attr`` and the library ``admin_filters`` are new in 6.1 (the portal's CSP uses no nonce,
        # ``accounts/templatetags/admin_display.py`` replaces the library).
        for path in [*ROOT.glob("templates/admin/**/*.html"), *ROOT.glob("*/templates/admin/**/*.html")]:
            with self.subTest(template=path.relative_to(ROOT).as_posix()):
                text = path.read_text(encoding="utf-8")
                self.assertNotIn("csp_nonce_attr", text)
                self.assertNotRegex(text, r"\{% load [^%]*\badmin_filters\b")

    def test_a_list_of_eight_columns_fits_1024_px_without_scrolling_sideways(self):
        # The rule that makes the account list fit at 1024 px (measured in a browser: the table is as wide as its box): headers
        # in small letters, narrow cells, a long address or name wraps. Nothing is hidden.
        media = CSS[CSS.index("@media (max-width: 1279px) {\n  #changelist #result_list thead th") :]
        media = media[: media.index("\n}\n") + 3]
        self.assertRegex(media, r"thead th \{[^}]*text-transform: none;")
        self.assertRegex(media, r"thead th \.text,\s*#changelist #result_list thead th \.text a \{[^}]*padding-left: 0;")
        # An address stays in one piece (no break inside it); the names may wrap; the flag columns are narrow with their own header size.
        self.assertRegex(media, r"td\.field-email \{\s*white-space: nowrap;")
        self.assertRegex(media, r"td\.field-first_name,\s*#changelist #result_list td\.field-last_name \{\s*overflow-wrap: anywhere;")
        self.assertRegex(media, r"th\.column-is_superuser \{[^}]*min-width: 5rem;[^}]*overflow-wrap: anywhere;")
        # The three yes/no columns have horizontal headers (no rotated text anywhere) and are as narrow as their longest syllable.
        self.assertRegex(media, r"th\.column-is_superuser \{[^}]*width: 1%;")
        self.assertNotRegex(CSS, r"writing-mode")
        self.assertNotRegex(media, r"display:\s*none|visibility:\s*hidden|clip")

    def test_a_yes_no_value_is_a_check_mark_or_a_quiet_dash_and_never_a_red_cross(self):
        # Django prints an image with its text as alternative text; the image stays (so the text stays), it is drawn through a
        # mask in the status tokens: green-ish check for yes, muted dash for no. Red (the status-bad token) only for a problem.
        no_rule = re.search(r'\}\n\nimg\[src\$="/icon-no\.svg"\] \{([^}]*)\}', CSS).group(1)
        yes_rule = re.search(r'\}\n\nimg\[src\$="/icon-yes\.svg"\] \{([^}]*)\}', CSS).group(1)
        self.assertIn("var(--status-muted)", no_rule)
        self.assertIn("admin-no.svg", no_rule)
        self.assertIn("var(--status-ok)", yes_rule)
        self.assertIn("admin-yes.svg", yes_rule)
        self.assertNotIn("status-bad", no_rule + yes_rule)
        self.assertNotIn("display: none", CSS[CSS.index('img[src$="/icon-yes.svg"]') :][:900])
        static = ROOT / "static" / "img"
        for name in ("admin-yes.svg", "admin-no.svg"):
            with self.subTest(name=name):
                self.assertTrue((static / name).is_file())

    def test_the_colour_square_sits_right_next_to_its_field_and_has_a_line(self):
        swatch = re.search(r"\.portal-swatch \{([^}]*)\}", CSS).group(1)
        self.assertRegex(swatch, r"border: 2px solid var\(--body-fg\)")
        self.assertRegex(
            CSS,
            r"flex-container:has\(> input\.portal-colour\) > \.portal-swatch \{\s*grid-column: 3;",
        )
        self.assertRegex(CSS, r"input\.portal-colour \{\s*grid-column: 2;")

    def test_a_wide_window_uses_two_columns_for_the_account_form_and_the_portal_settings_only(self):
        wide = CSS[CSS.index("@media (min-width: 1700px)") :]
        wide = wide[: wide.index("\n}\n") + 3]
        self.assertIn("column-count: 2;", wide)
        self.assertIn("break-inside: avoid;", wide)
        self.assertIn("column-span: all;", wide)
        self.assertNotRegex(wide, r"\border:\s*-?\d")
        for selector in re.findall(r"^\s+([^\n{]+?)[,{]\s*$", wide, re.M):
            if "#content-main" in selector:
                self.assertRegex(selector, r"\.model-(user|portalsettings)\.change-form #content-main")

    def test_the_box_of_a_table_is_a_named_region_that_takes_the_keyboard_focus(self):
        template = (ROOT / "templates" / "admin" / "change_list_results.html").read_text(encoding="utf-8")
        self.assertRegex(template, r'<div class="results" role="region" tabindex="0" aria-label="\{% translate \'List of results\' %\}">')
        self.assertNotRegex(template, r"\bstyle=|<script")

    def test_the_first_steps_name_the_entry_first_and_its_status_right_next_to_it(self):
        template = (ROOT / "templates" / "admin" / "index.html").read_text(encoding="utf-8")
        self.assertRegex(template, r'(?s)<li>\s*<a href="\{\{ step\.url \}\}">.*?</a>\s*<span class="portal-state">')
        self.assertRegex(CSS, r"\.group-grid \{[^}]*align-items: stretch;")

    def test_the_actions_of_a_form_follow_the_error_note_in_the_template(self):
        template = (ROOT / "templates" / "admin" / "change_form.html").read_text(encoding="utf-8")
        self.assertRegex(template, r"\{% block object-tools %\}\{% endblock %\}")
        self.assertRegex(template, r"(?s)\{% block field_sets %\}.*?class=\"object-tools\".*?\{\{ block\.super \}\}")
        self.assertNotRegex(CSS, r"\border:\s*-1")

    def test_the_notice_is_shown_below_900_px_and_nothing_is_hidden(self):
        self.assertRegex(CSS, r"\.desktop-notice \{\s*display: none;")
        narrow = CSS[CSS.index("@media (max-width: 899px)") :]
        narrow = narrow[: narrow.index("\n}\n") + 3]
        self.assertRegex(narrow, r"\.desktop-notice \{\s*display: block;")
        # The navigation follows the content; the header stays; no rule of the notice area hides content.
        self.assertIn("order: 2;", narrow)
        self.assertNotRegex(narrow, r"display:\s*none|visibility:\s*hidden|clip")
        self.assertNotIn("pointer: coarse", CSS)

    def test_the_colours_of_the_frame_reach_the_contrast_of_the_design_rules(self):
        # 4.5:1 for text, 3:1 for lines, focus rings and the edge of a control (WCAG 2.2); both colour modes.
        def tokens(selector):
            block = re.search(re.escape(selector) + r" \{(.*?)\}", CSS, re.S).group(1)
            return dict(re.findall(r"--([\w-]+):\s*(#[0-9a-fA-F]{6});", block))

        light = tokens('html[data-theme="light"]')
        dark = {**light, **tokens(':root[data-theme="dark"]')}  # what the dark mode does not set stays as in the light mode
        light_page, dark_page = "#ffffff", "#121212"  # --body-bg of Django's light and dark mode
        light_panel, dark_panel = "#f8f8f8", "#212121"  # --darkened-bg
        for mode, own, page, panel in (("light", light, light_page, light_panel), ("dark", dark, dark_page, dark_panel)):
            with self.subTest(mode=mode):
                nav_background = own["portal-nav-bg"]
                self.assertGreaterEqual(contrast(own["portal-nav-fg"], nav_background), 4.5)
                self.assertGreaterEqual(contrast(own["portal-nav-muted"], nav_background), 4.5)
                self.assertGreaterEqual(contrast(own["portal-nav-fg"], own["portal-nav-hover"]), 4.5)
                self.assertGreaterEqual(contrast(own["portal-nav-current-fg"], own["portal-nav-current-bg"]), 4.5)
                self.assertGreaterEqual(contrast(own["portal-nav-current-bar"], nav_background), 3)
                self.assertGreaterEqual(contrast(own["portal-nav-focus"], nav_background), 3)
                self.assertGreaterEqual(contrast(own["portal-focus"], page), 3)
                self.assertGreaterEqual(contrast(own["portal-focus"], panel), 3)
                self.assertGreaterEqual(contrast(own["link-fg"], page), 4.5)
                self.assertGreaterEqual(contrast(own["link-fg"], panel), 4.5)
                self.assertGreaterEqual(contrast(own["portal-control-border"], page), 3)
                for button in ("button-bg", "button-hover-bg", "default-button-bg", "default-button-hover-bg"):
                    self.assertGreaterEqual(contrast("#ffffff", own[button]), 4.5, button)
                self.assertGreaterEqual(contrast(own["button-bg"], page), 3 if mode == "dark" else 1)
        # The hover colour of a link and the heading band of the group card use Django's variables of the same mode.
        self.assertGreaterEqual(contrast(light["link-hover-color"], light_page), 4.5)
        self.assertGreaterEqual(contrast("#ffffff", light["primary"]), 4.5)


@tag("mariadb")
class FrameOnEveryPageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.administrator = create_active_user("frame.admin@example.org")
        cls.administrator.set_privileges(is_staff=True, is_superuser=True)
        cls.member = create_active_user("frame.member@example.org")
        cls.group = Group.objects.create(name="Frame test group")

    def urls(self):
        return (
            INDEX,
            reverse("admin:accounts_user_changelist"),
            reverse("admin:accounts_user_change", args=(self.member.pk,)),
            reverse("admin:accounts_user_history", args=(self.member.pk,)),
            reverse("admin:accounts_user_lifecycle", args=(self.member.pk, "block")),
            reverse("admin:accounts_user_reset_second_factor", args=(self.member.pk,)),
            reverse("admin:auth_group_changelist"),
            reverse("admin:auth_group_add"),
            reverse("admin:auth_group_change", args=(self.group.pk,)),
            reverse("admin:auth_group_delete", args=(self.group.pk,)),
            reverse("admin:accounts_emailtext_changelist"),
            reverse("admin:accounts_portalsettings_change", args=(1,)),
            reverse("admin:accounts_securityevent_changelist"),
            reverse("admin:community_location_changelist"),
            reverse("admin:community_gridoperator_changelist"),
            reverse("admin:datahub_datahubconfiguration_change", args=(1,)),
            reverse("admin:logs"),
            reverse("admin:logmenu"),
            reverse("admin:failed_logins"),
            reverse("admin:security_updates"),
        )

    def test_every_page_has_the_frame_the_notice_the_navigation_and_the_ways_out(self):
        client = client_of(self.administrator)
        for url in self.urls():
            with self.subTest(url=url):
                response = client.get(url, follow=True)
                self.assertEqual(response.status_code, 200)
                html = response.content.decode()
                self.assertIn('<a href="#content-start" class="skip-to-content-link">', html)
                self.assertEqual(html.count('<nav id="nav-sidebar"'), 1)
                self.assertEqual(html.count('class="desktop-notice" role="note"'), 1)
                self.assertIn(NOTICE, html)
                self.assertEqual(html.count("<h1"), 1)
                self.assertIn('<ol class="breadcrumbs">', html)
                self.assertIn('<span class="admin-workspace">Mitarbeitenden-Bereich</span>', html)
                self.assertEqual(html.count('class="theme-toggle"'), 1)
                # Log out is a POST with the token of the request; the ways into the portal and the password page stay.
                self.assertRegex(html, r'<form id="logout-form" method="post" action="/admin/logout/">\s*<input type="hidden" name="csrfmiddlewaretoken"')
                for target in ("/management/", "/", reverse("admin:password_change")):
                    self.assertIn(f'<a href="{target}">', html)
                # The own stylesheet is the last one of the head, so that it wins over Django's at equal weight.
                head = html[: html.index("</head>")]
                for sheet in ("base.css", "dark_mode.css", "dashboard.css", "changelists.css", "forms.css", "widgets.css"):
                    if f"/{sheet}" in head:
                        self.assertGreater(head.rindex("admin-portal.css"), head.rindex(f"/{sheet}"), sheet)
                self.assertNotRegex(html, r"<style\b|\sstyle\s*=|\son[a-z]+\s*=|javascript:")
                for script in re.findall(r"<script\b[^>]*>", html):
                    self.assertIn("src=", script)
                self.assertNotRegex(html, r"""<(?:link|script|img|iframe|source)\b[^>]*(?:href|src)=["']https?://""")
                self.assertNotIn("ß", html)
                # The head of the page (title and actions) is closed before the content: the content is not inside of it.
                head_of_page = element_html(html, "titles-and-tools")
                self.assertIn("<h1", head_of_page)
                self.assertNotIn("content-main", head_of_page)
                self.assertNotIn('class="module', head_of_page)

    def test_the_navigation_of_a_page_marks_exactly_the_page_that_is_shown(self):
        client = client_of(self.administrator)
        for url, name in (
            (reverse("admin:accounts_user_changelist"), "Konten"),
            (reverse("admin:accounts_user_change", args=(self.member.pk,)), "Konten"),
            (reverse("admin:logmenu"), "Protokolle"),
            (reverse("admin:logs"), "Protokolldateien"),
        ):
            with self.subTest(url=url):
                sidebar = re.search(r'<nav id="nav-sidebar".*?</nav>', client.get(url).content.decode(), re.S).group(0)
                marked = re.findall(r'<a href="[^"]+" aria-current="page">([^<]+)</a>', sidebar)
                self.assertEqual(marked, [name])

    def test_the_error_note_comes_before_the_actions_of_the_page_in_the_document(self):
        # The actions (history, lifecycle, ...) are in the form, after the error note; the page head holds title and subtitle only.
        client = client_of(self.administrator)
        url = reverse("admin:accounts_user_change", args=(self.member.pk,))
        form = client.get(url).context["adminform"].form
        data = {name: form[name].value() for name in form.fields if form[name].value() not in (None, False)}
        data["first_name"] = "X" * 200  # longer than the field allows: the form is refused and shown again
        response = client.post(url, data)
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        for page, label in ((html, "with errors"), (client.get(url).content.decode(), "without errors")):
            with self.subTest(label):
                head = page[page.index('<div class="titles-and-tools">') : page.index("</h1>")]
                self.assertNotIn("object-tools", page[page.index('<div class="titles-and-tools">') : page.index('id="user_form"')])
                self.assertIn("<h1", head)
                self.assertEqual(page.count('class="object-tools"'), 1)
                self.assertLess(page.index('id="user_form"'), page.index('class="object-tools"'))
                self.assertLess(page.index('class="object-tools"'), page.index('class="module aligned'))
        self.assertIn('class="errornote"', html)
        self.assertLess(html.index('class="errornote"'), html.index('class="object-tools"'))
        # Nothing was saved.
        self.assertNotEqual(User.objects.get(pk=self.member.pk).first_name, "X" * 200)

    def test_the_way_back_of_the_confirmation_page_never_leaves_the_site(self):
        client = client_of(self.administrator)
        delete = reverse("admin:auth_group_delete", args=(self.group.pk,))
        for hostile in ("//evil.example/", "https://evil.example/", "next=//evil.example/", "javascript:alert(1)", "q=frame"):
            with self.subTest(hostile=hostile):
                html = client.get(delete + f"?_changelist_filters={quote(hostile)}").content.decode()
                crumbs = re.search(r'<ol class="breadcrumbs">(.*?)</ol>', html, re.S).group(1)
                links = re.findall(r'<a href="([^"]+)"', crumbs)
                self.assertEqual(len(links), 4)  # home, the group of the start page, the list and the object
                for link in links:
                    parts = urlsplit(unescape(link))
                    self.assertEqual((parts.scheme, parts.netloc), ("", ""), link)
                    self.assertTrue(parts.path.startswith("/admin/"), link)

    def test_the_start_page_shows_first_steps_and_the_four_groups_as_cards_that_equal_the_navigation(self):
        html = client_of(self.administrator).get(INDEX).content.decode()
        self.assertIn('id="first-steps-title"', html)
        cards = start_cards_of(html)
        self.assertEqual(tuple(cards), GROUP_KEYS)
        navigation = {key: [href for href, _name in entries] for key, _title, entries in sidebar_of(html)}
        self.assertEqual(cards, navigation)
        for key in GROUP_KEYS:
            self.assertEqual(html.count(f'id="group-{key}"'), 1)
        # One label per group in the navigation (the summary), one heading per card; no counters, no search, no hints per entry.
        self.assertEqual(html.count('class="admin-group-title"'), 4)
        self.assertNotRegex(html, r'type="search"|id="nav-filter"|role="search"')

    def test_the_breadcrumb_has_the_group_as_a_link_to_its_card_and_the_page_last(self):
        client = client_of(self.administrator)
        for url, group, last in (
            (reverse("admin:accounts_user_changelist"), "users", "Konten"),
            (reverse("admin:accounts_emailtext_changelist"), "content", "Mailtexte"),
            (reverse("admin:community_location_changelist"), "data", "Standorte"),
            (reverse("admin:logmenu"), "system", "Protokolle"),
            (reverse("admin:failed_logins"), "system", "Fehlgeschlagene Anmeldungen"),
            (reverse("admin:security_updates"), "system", "Sicherheitsupdates"),
        ):
            with self.subTest(url=url):
                html = client.get(url).content.decode()
                crumbs = re.search(r'<ol class="breadcrumbs">(.*?)</ol>', html, re.S).group(1)
                self.assertIn(f'<li><a href="{INDEX}#group-{group}">', crumbs)
                self.assertTrue(crumbs.strip().endswith(f'<li aria-current="page">{last}</li>'), crumbs)
                self.assertIn(f'id="group-{group}"', client.get(INDEX).content.decode())

    def test_the_way_back_to_the_list_keeps_the_filters_of_the_list_and_never_leaves_the_site(self):
        client = client_of(self.administrator)
        change = reverse("admin:accounts_user_change", args=(self.member.pk,))
        listing = reverse("admin:accounts_user_changelist")

        def ways_back(html):
            return re.findall(r'<p class="back-link"><a href="([^"]+)"', html) + re.findall(
                r'<li><a href="([^"]+)">Konten</a></li>', html
            )

        for filters, wanted in (
            ("q=frame&status=active", f"{listing}?q=frame&amp;status=active"),
            ("", listing),
        ):
            with self.subTest(filters=filters):
                query = f"?_changelist_filters={quote(filters)}" if filters else ""
                html = client.get(change + query).content.decode()
                self.assertEqual(ways_back(html), [wanted, wanted])  # the link "Back to ..." and the breadcrumb
                self.assertIn("Zurück zu Konten", html)
        # A hostile value is only a query string on the list: every way back is a path of this site, the list itself.
        for hostile in ("//evil.example/", "https://evil.example/", "next=//evil.example/", "javascript:alert(1)"):
            with self.subTest(hostile=hostile):
                links = ways_back(client.get(change + f"?_changelist_filters={quote(hostile)}").content.decode())
                self.assertEqual(len(links), 2)
                for link in links:
                    parts = urlsplit(unescape(link))
                    self.assertEqual((parts.scheme, parts.netloc, parts.path), ("", "", listing))
        # The history page keeps the way back, too.
        history = reverse("admin:accounts_user_history", args=(self.member.pk,)) + f"?_changelist_filters={quote('q=frame')}"
        self.assertContains(client.get(history), f'<li><a href="{listing}?q=frame">Konten</a></li>')

    def test_a_page_that_is_the_whole_model_has_no_way_back_to_a_list_and_no_double_crumb(self):
        html = client_of(self.administrator).get(reverse("admin:accounts_portalsettings_change", args=(1,))).content.decode()
        self.assertNotIn('class="back-link"', html)
        crumbs = re.search(r'<ol class="breadcrumbs">(.*?)</ol>', html, re.S).group(1)
        self.assertEqual(crumbs.count("<li"), 3)

    def test_the_account_form_has_titled_groups_and_labelled_checkboxes(self):
        html = client_of(self.administrator).get(reverse("admin:accounts_user_change", args=(self.member.pk,))).content.decode()
        titles = re.findall(r'<h2 id="fieldset-0-\d+-heading" class="fieldset-heading">([^<]+)</h2>', html)
        self.assertEqual(titles, ["Konto", "Name", "Adresse", "Telefon", "Ausgeblendete Aufgaben", "Zugang und Rechte"])
        # The check boxes have a label that is tied to them: the accessible name is the name of the right.
        for field, name in (("is_staff", "Zugang zur Verwaltung"), ("is_superuser", "Systemadministrator")):
            self.assertRegex(html, rf'<input type="checkbox" name="{field}"[^>]*id="id_{field}"')
            self.assertRegex(html, rf'<label[^>]*\bfor="id_{field}"[^>]*>{name}</label>')
        self.assertRegex(html, r"<div class=\"readonly\">\d{3} \d{3}</div>")  # the customer number as before

    def test_the_account_list_is_a_named_region_and_every_yes_no_value_keeps_its_text(self):
        html = client_of(self.administrator).get(reverse("admin:accounts_user_changelist")).content.decode()
        self.assertIn('<div class="results" role="region" tabindex="0" aria-label="Ergebnisliste">', html)
        # Every flag is an image whose alternative text (read by a screen reader) is the translated word, not Django's "True"/"False";
        # the picture itself is drawn by the stylesheet.
        flags = re.findall(r'<img src="[^"]*/icon-(yes|no)\.svg" alt="([^"]*)">', html)
        self.assertGreaterEqual(len(flags), 3 * 2)
        self.assertEqual(set(flags), {("yes", "Ja"), ("no", "Nein")})
        self.assertNotRegex(html, r'alt="(True|False|None)"')
        for language, yes, no in (("fr", "Oui", "Non"), ("it", "Sì", "No")):
            with self.subTest(language=language), translation.override(language):
                self.assertIn(f'/icon-yes.svg" alt="{yes}">', translated_boolean_icon(True))
                self.assertIn(f'/icon-no.svg" alt="{no}">', translated_boolean_icon(False))
        with translation.override("de-ch"):
            self.assertIn('/icon-unknown.svg" alt="Unbekannt">', translated_boolean_icon(None))
        # The sort links of the three flag columns are plain links (no rotated text).
        for column in ("retention_obligation", "is_staff", "is_superuser"):
            self.assertRegex(html, rf'(?s)<th scope="col" class="[^"]*column-{column}[^"]*">.*?<a role="button" href="[^"]*o=')
        self.assertNotRegex(html, r"writing-mode")

    def test_the_groups_of_a_wide_form_are_direct_children_of_the_form_body(self):
        # The two columns of a form at 1700 px and more (CSS columns of ``form > div``) need the groups as its direct children,
        # the error note and the actions of the page before them, and the save row after them.
        for url, body_class in (
            (reverse("admin:accounts_user_change", args=(self.member.pk,)), "model-user"),
            (reverse("admin:accounts_portalsettings_change", args=(1,)), "model-portalsettings"),
        ):
            with self.subTest(url=url):
                html = client_of(self.administrator).get(url).content.decode()
                self.assertRegex(html, rf'<body class="[^"]*\b{body_class}\b[^"]*\bchange-form\b')
                body = re.search(r'<form[^>]* id="\w+_form"[^>]*>(.*?)</form>', html, re.S).group(1)
                first_group = body.index("<fieldset")
                head = body[:first_group]
                # Exactly one <div> (the body of the form) is open when the first group starts, the actions of the page come
                # before it, and the save row follows the last group.
                self.assertEqual(len(re.findall(r"<div\b", head)), 1)
                self.assertNotIn("</div>", head)
                self.assertIn('<ul class="object-tools">', head)
                self.assertLess(body.index('<div class="submit-row">'), len(body))
                self.assertGreater(body.index('<div class="submit-row">'), body.rindex("</fieldset>"))

    def test_the_actions_of_a_page_appear_once_on_every_version_of_django(self):
        # Django 6.0 defines the block "object-tools" inside the content of a page, Django 6.1 beside the title: the frame shows its
        # own slot only where the page does not (``tools_in_content``), so the buttons are there exactly once.
        client = client_of(self.administrator)
        for name, url in (
            ("group list", reverse("admin:auth_group_changelist")),
            ("location list", reverse("admin:community_location_changelist")),
            ("account form", reverse("admin:accounts_user_change", args=(self.member.pk,))),
            ("group form", reverse("admin:auth_group_change", args=(self.group.pk,))),
        ):
            with self.subTest(page=name):
                html = client.get(url).content.decode()
                self.assertEqual(html.count('class="object-tools"'), 1)
        # The account list has no "add" button for an account (accounts register themselves): none, never two.
        accounts = client.get(reverse("admin:accounts_user_changelist")).content.decode()
        self.assertLessEqual(accounts.count('class="object-tools"'), 1)

    def test_a_popup_has_no_frame(self):
        response = client_of(self.administrator).get(reverse("admin:accounts_user_changelist") + "?_popup=1&_to_field=id")
        html = response.content.decode()
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('id="nav-sidebar"', html)
        self.assertNotIn("desktop-notice", html)
        self.assertNotIn('id="header"', html)


class TranslatedBooleanIconInstallTests(SimpleTestCase):
    """``accounts/admin_boolean.py`` replaces a private function of Django: it must say so at start-up when it is gone."""

    def test_it_is_installed_in_the_running_application(self):
        self.assertIs(admin_list._boolean_icon, translated_boolean_icon)

    def test_a_function_that_is_not_callable_stops_the_start_loudly(self):
        with mock.patch.object(admin_list, "_boolean_icon", new=None):
            with self.assertRaisesMessage(ImproperlyConfigured, "_boolean_icon is gone"):
                install_translated_boolean_icon()
            self.assertIsNone(admin_list._boolean_icon)  # nothing was replaced

    def test_a_function_that_is_missing_stops_the_start_loudly(self):
        with mock.patch.object(admin_list, "_boolean_icon", new=translated_boolean_icon):
            delattr(admin_list, "_boolean_icon")
            with self.assertRaisesMessage(ImproperlyConfigured, "_boolean_icon is gone"):
                install_translated_boolean_icon()
            self.assertFalse(hasattr(admin_list, "_boolean_icon"))
        self.assertIs(admin_list._boolean_icon, translated_boolean_icon)  # restored by the patch

    def test_an_existing_function_is_replaced(self):
        with mock.patch.object(admin_list, "_boolean_icon", new=lambda value: "Django's"):
            install_translated_boolean_icon()
            self.assertIs(admin_list._boolean_icon, translated_boolean_icon)


@tag("mariadb")
class NavigationPerRoleTests(TestCase):
    databases = {"default", "addresses"}  # the data-import pages read the directory
    @classmethod
    def setUpTestData(cls):
        cls.administrator = create_active_user("role.admin@example.org")
        cls.administrator.set_privileges(is_staff=True, is_superuser=True)
        cls.nothing = staff_with("role.none@example.org")
        cls.some = staff_with("role.some@example.org", "view_user", "view_emailtext")
        cls.customer = create_active_user("role.customer@example.org")

    def sidebar(self, user, url=INDEX):
        return sidebar_of(client_of(user).get(url).content.decode())

    def test_the_navigation_of_every_role_is_what_get_app_list_allows(self):
        for user in (self.administrator, self.some):
            for url in (INDEX, reverse("admin:accounts_user_changelist")):
                with self.subTest(user=user.pk, url=url):
                    self.assertEqual(self.sidebar(user, url), allowed_by_the_site(user))

    def test_a_system_administrator_sees_the_four_groups_and_every_system_page(self):
        sidebar = self.sidebar(self.administrator)
        self.assertEqual([key for key, _title, _entries in sidebar], list(GROUP_KEYS))
        self.assertEqual([title for _key, title, _entries in sidebar], ["Benutzer", "Inhalte", "Verwaltungsdaten", "System"])
        hrefs = [href for _key, _title, entries in sidebar for href, _name in entries]
        for name in ("logs", "logmenu", "failed_logins", "security_updates"):
            self.assertIn(reverse(f"admin:{name}"), hrefs)

    def test_a_staff_account_with_some_rights_sees_those_entries_and_nothing_else(self):
        sidebar = self.sidebar(self.some)
        self.assertEqual(
            sidebar,
            [
                ("users", "Benutzer", [(reverse("admin:accounts_user_changelist"), "Konten")]),
                ("content", "Inhalte", [(reverse("admin:accounts_emailtext_changelist"), "Mailtexte")]),
            ],
        )
        html = client_of(self.some).get(INDEX).content.decode()
        self.assertEqual(start_cards_of(html), {"users": [reverse("admin:accounts_user_changelist")], "content": [reverse("admin:accounts_emailtext_changelist")]})
        for page in ("logs", "logmenu", "failed_logins", "security_updates"):
            self.assertNotIn(reverse(f"admin:{page}"), html)
        self.assertNotIn("/admin/community/", html)
        self.assertNotIn("/admin/addresses/", html)

    def test_every_entry_of_the_navigation_opens_for_that_role(self):
        # The counter-test to "the navigation equals get_app_list": what is shown can be opened (status 200, after the redirect
        # of a page that is the whole model), for the roles that see anything.
        for user in (self.administrator, self.some):
            client = client_of(user)
            entries = [(href, name) for _key, _title, group in self.sidebar(user) for href, name in group]
            self.assertGreaterEqual(len(entries), 2)
            for href, name in entries:
                with self.subTest(user=user.pk, entry=name):
                    self.assertEqual(client.get(href, follow=True).status_code, 200)

    # What a staff account without the right gets from a page that its navigation does not offer: the status of the first
    # request, not of a redirect. The log pages, the security updates, the Datahub and the portal settings are for system
    # administrators or for a right that these roles do not hold.
    CLOSED = (
        ("logs", (), 403),
        ("logmenu", (), 403),
        ("failed_logins", (), 403),
        ("security_updates", (), 403),
        ("security_updates_settings", (), 403),
        ("security_updates_lock", (), 403),
        ("accounts_portalsettings_change", (1,), 403),
        ("accounts_securityevent_changelist", (), 403),
        ("accounts_graphconfiguration_changelist", (), 403),
        ("auth_group_changelist", (), 403),
        ("auth_group_add", (), 403),
        ("community_location_changelist", (), 403),
        ("community_gridoperator_changelist", (), 403),
        ("datahub_datahubconfiguration_change", (1,), 403),
        ("addresses_importrequest_changelist", (), 403),
        ("addresses_housekeepingstatus_changelist", (), 403),
        ("addresses_servicemunicipality_changelist", (), 403),
    )

    def test_the_closed_pages_refuse_a_get_and_a_post_to_a_staff_account_with_some_rights(self):
        # The matrix: every page that the navigation of this role does not offer answers 403 to the GET and to the POST
        # (the status of the first request, not of a redirect), and a POST changes nothing.
        before = (Group.objects.count(), LogNotificationSettings.objects.count(), User.objects.filter(is_superuser=True).count())
        client = client_of(self.some)
        for name, args, status in self.CLOSED:
            url = reverse(f"admin:{name}", args=args)
            with self.subTest(page=name, method="GET"):
                self.assertEqual(client.get(url).status_code, status)
            with self.subTest(page=name, method="POST"):
                self.assertEqual(client.post(url, {"name": "Not allowed", "confirm": "on"}).status_code, status)
        self.assertEqual(
            before, (Group.objects.count(), LogNotificationSettings.objects.count(), User.objects.filter(is_superuser=True).count())
        )

    def test_a_customer_and_a_visitor_are_sent_to_the_login_from_every_page_of_the_administration(self):
        # The role "customer" (an account without access to the administration) and a visitor: GET and POST of every closed page,
        # the start page, and the pages of the navigation answer 302 to the login, never a page and never a 403 with content.
        urls = [INDEX, reverse("admin:accounts_user_changelist"), reverse("admin:accounts_emailtext_changelist")]
        urls += [reverse(f"admin:{name}", args=args) for name, args, _status in self.CLOSED]
        urls.append(reverse("admin:accounts_user_reset_second_factor", args=(self.customer.pk,)))
        for label, client in (("customer", client_of(self.customer)), ("visitor", Client())):
            for url in urls:
                with self.subTest(role=label, url=url):
                    for method in (client.get, client.post):
                        response = method(url)
                        self.assertEqual(response.status_code, 302)
                        self.assertTrue(urlsplit(response["Location"]).path.endswith("/login/"), response["Location"])
        self.assertEqual(User.objects.filter(is_superuser=True).count(), 1)

    def test_a_staff_account_with_view_rights_cannot_write_through_any_method_of_the_pages_it_is_offered(self):
        # The offered pages (accounts, e-mail texts) are view-only for this role. A POST is refused (403); the other methods
        # are no write in Django's admin (the page is shown as for a GET, 200): nothing changes.
        member = create_active_user("role.readonly@example.org", first_name="Rolf", last_name="Readonly")
        EmailText.objects.ensure_all()
        text = EmailText.objects.get(key=EmailText.Key.PASSWORD_RESET)
        subject = text.subject
        client = client_of(self.some)
        pages = (
            reverse("admin:accounts_user_change", args=(member.pk,)),
            reverse("admin:accounts_emailtext_change", args=(text.pk,)),
        )
        for url in pages:
            with self.subTest(page=url, method="post"):
                self.assertEqual(client.post(url, {"first_name": "Changed", "subject": "Changed", "_save": "Save"}).status_code, 403)
            for method in ("put", "patch", "delete"):
                with self.subTest(page=url, method=method):
                    response = getattr(client, method)(url, {"first_name": "Changed", "subject": "Changed"})
                    # Django treats a method other than POST as the display of the page: 200, and no write.
                    self.assertEqual(response.status_code, 200, (url, method))
                    self.assertNotIn("Changed", response.content.decode())
        # The list pages and the delete pages: no action and no deletion. A list answers a POST with the list (the action is
        # refused without a right), a delete page refuses every method.
        for url, data, status in (
            (reverse("admin:accounts_user_changelist"), {"action": "delete_selected", "_selected_action": [member.pk]}, 200),
            (reverse("admin:accounts_user_delete", args=(member.pk,)), {"post": "yes"}, 403),
            (reverse("admin:accounts_emailtext_delete", args=(text.pk,)), {"post": "yes"}, 403),
        ):
            for method in ("post", "put", "patch", "delete"):
                with self.subTest(page=url, method=method):
                    self.assertEqual(getattr(client, method)(url, data).status_code, status)
        member.refresh_from_db()
        text.refresh_from_db()
        self.assertEqual((member.first_name, member.last_name, member.status), ("Rolf", "Readonly", member.status))
        self.assertTrue(User.objects.filter(pk=member.pk).exists())
        self.assertEqual(text.subject, subject)
        self.assertTrue(EmailText.objects.filter(pk=text.pk).exists())

    def test_a_customer_and_a_visitor_cannot_write_through_any_method(self):
        member = create_active_user("role.untouched@example.org", first_name="Ulla", last_name="Untouched")
        pages = (
            reverse("admin:accounts_user_changelist"),
            reverse("admin:accounts_user_change", args=(member.pk,)),
            reverse("admin:accounts_user_delete", args=(member.pk,)),
        )
        for label, client in (("customer", client_of(self.customer)), ("visitor", Client())):
            for url in pages:
                for method in ("put", "patch", "delete"):
                    with self.subTest(role=label, page=url, method=method):
                        response = getattr(client, method)(url, {"first_name": "Changed"})
                        self.assertEqual(response.status_code, 302)
                        self.assertTrue(urlsplit(response["Location"]).path.endswith("/login/"), response["Location"])
        member.refresh_from_db()
        self.assertEqual((member.first_name, member.status), ("Ulla", member.status))
        self.assertTrue(User.objects.filter(pk=member.pk).exists())

    def test_the_recovery_page_for_a_staff_account_without_rights_shows_only_name_and_number(self):
        # D-106 (owner decision 2026-10-22): an active staff account without any right may start the recovery of a sign-in
        # method, and sees of the account only its name and customer number: no e-mail address, no right, no history, no field.
        target = create_active_user("recovery.target@example.org", first_name="Rita", last_name="Recovery")
        client = client_of(self.nothing)
        for account in (target, self.administrator):
            with self.subTest(account=account.pk):
                response = client.get(reverse("admin:accounts_user_change", args=(account.pk,)))
                html = response.content.decode()
                self.assertEqual(response.status_code, 200)
                self.assertIn(account.customer_number_display, html)
                self.assertIn(account.display_name, html)
                self.assertIn(reverse("admin:accounts_user_reset_second_factor", args=(account.pk,)), html)
                self.assertNotIn(account.email, html)
                for hidden in (
                    "Systemadministrator", "Zugang zur Verwaltung", "Berechtigungen", "Gruppen", "Änderungsverlauf", "/history/",
                    "<fieldset", 'name="is_', "Aufbewahrungspflicht", "Hat alle Berechtigungen",
                ):
                    self.assertNotIn(hidden, html)
                self.assertEqual(html.count("<form"), 1)  # the log out button of the header only
                self.assertEqual(html.count("<h1"), 1)
                self.assertIsNone(sidebar_of(html))  # nothing to navigate to
        self.assertEqual(client.get(reverse("admin:accounts_user_change", args=(2**31 - 1,))).status_code, 404)

    def test_the_recovery_page_for_a_staff_account_without_rights_cannot_change_anything(self):
        target = create_active_user("recovery.unchanged@example.org", first_name="Ute", last_name="Unchanged")
        client = client_of(self.nothing)
        change = reverse("admin:accounts_user_change", args=(target.pk,))
        for method in (client.post, client.put, client.patch, client.delete):
            with self.subTest(method=method.__name__):
                self.assertEqual(method(change).status_code, 403)
        self.assertEqual(client.post(change, {"first_name": "Changed", "is_superuser": "on", "is_staff": "on"}).status_code, 403)
        # No other page of the account is open to this account: the history, the lifecycle actions, the deletion.
        self.assertEqual(client.get(reverse("admin:accounts_user_history", args=(target.pk,))).status_code, 403)
        for operation in ("block", "delete", "end_sessions"):
            lifecycle = reverse("admin:accounts_user_lifecycle", args=(target.pk, operation))
            self.assertEqual(client.get(lifecycle).status_code, 403)
            self.assertEqual(client.post(lifecycle, {"confirm": "on"}).status_code, 403)
        self.assertEqual(client.get(reverse("admin:accounts_user_delete", args=(target.pk,))).status_code, 403)
        refreshed = User.objects.get(pk=target.pk)
        self.assertEqual((refreshed.first_name, refreshed.is_staff, refreshed.is_superuser, refreshed.status), ("Ute", False, False, target.status))

    def test_the_pages_that_the_navigation_does_not_offer_are_closed_with_a_concrete_status(self):
        for user in (self.some, self.nothing):
            client = client_of(user)
            for name, args, status in self.CLOSED:
                with self.subTest(user=user.pk, page=name):
                    self.assertEqual(client.get(reverse(f"admin:{name}", args=args)).status_code, status)

    def test_an_action_page_without_the_right_refuses_the_post_and_changes_nothing(self):
        member = create_active_user("role.member@example.org")
        for user in (self.some, self.nothing):
            client = client_of(user)
            with self.subTest(user=user.pk):
                lifecycle = reverse("admin:accounts_user_lifecycle", args=(member.pk, "block"))
                self.assertEqual(client.post(lifecycle, {"confirm": "on"}).status_code, 403)
                self.assertEqual(User.objects.get(pk=member.pk).status, member.status)
                self.assertEqual(client.post(reverse("admin:security_updates_lock")).status_code, 403)
                self.assertEqual(
                    client.post(reverse("admin:logmenu_settings"), {"enabled": "on", "email": "x@example.org"}).status_code, 403
                )
                self.assertFalse(LogNotificationSettings.objects.filter(email="x@example.org").exists())
                self.assertEqual(client.post(reverse("admin:auth_group_add"), {"name": "Not allowed"}).status_code, 403)
                self.assertFalse(Group.objects.filter(name="Not allowed").exists())
                portal = reverse("admin:accounts_portalsettings_change", args=(1,))
                self.assertEqual(client.post(portal, {"name": "Changed"}).status_code, 403)

    def test_the_page_of_the_logout_shows_no_navigation(self):
        # Django renders the page of the logout with the context of the account that is leaving; the navigation must not
        # depend on a template of Django that empties its block. The project redirects after the logout, so the page is
        # rendered here without that redirect, and the navigation template is also rendered with the context of a leaving account.
        with override_settings(LOGOUT_REDIRECT_URL=None):
            response = client_of(self.some).post(reverse("admin:logout"))
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('id="nav-sidebar"', response.content.decode())
        template = Template("{% include 'admin/nav_sidebar.html' %}")
        apps = [{"name": "Group", "app_label": "users", "models": [{"admin_url": "/admin/x/", "name": "Entry"}]}]
        leaving = template.render(Context({"available_apps": apps, "has_permission": False}))
        self.assertNotIn("nav-sidebar", leaving)
        self.assertIn('id="nav-sidebar"', template.render(Context({"available_apps": apps, "has_permission": True})))

    def test_the_ways_back_are_links_only_for_an_account_that_may_view(self):
        template = Template("{% load admin_display %}{% admin_may_view opts as may %}{{ may }}")
        for user, expected in ((self.administrator, "True"), (self.some, "True"), (self.nothing, "False")):
            request = RequestFactory().get(INDEX)
            request.user = user
            with self.subTest(user=user.pk):
                self.assertEqual(template.render(Context({"request": request, "opts": EmailText._meta})), expected)
        # A model that the administration does not know, and a request that is missing: no link.
        request = RequestFactory().get(INDEX)
        request.user = self.administrator
        self.assertEqual(template.render(Context({"request": request, "opts": SimpleNamespace(model=object)})), "False")
        self.assertEqual(template.render(Context({"opts": EmailText._meta})), "False")

    def test_a_staff_account_without_rights_gets_the_frame_without_a_navigation_and_one_message(self):
        response = client_of(self.nothing).get(INDEX)
        html = response.content.decode()
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(sidebar_of(html))
        self.assertNotIn('<nav id="nav-sidebar"', html)
        self.assertEqual(html.count(NO_RIGHTS), 1)
        self.assertNotIn('href="#nav-sidebar"', html)  # no link to a navigation that is not there
        self.assertIn(NOTICE, html)
        self.assertEqual(allowed_by_the_site(self.nothing), [])

    def test_a_visitor_and_a_customer_get_no_page_of_the_administration(self):
        for client in (Client(), client_of(self.customer)):
            response = client.get(INDEX)
            self.assertEqual(response.status_code, 302)
            self.assertIn("/login/", response["Location"])
            followed = client.get(INDEX, follow=True).content.decode()
            self.assertNotIn("nav-sidebar", followed)
            self.assertNotIn("desktop-notice", followed)

    def test_the_notice_comes_in_every_language_of_the_portal(self):
        client = client_of(self.administrator)
        for code, text in (
            ("de-ch", NOTICE),
            ("fr", "Cette page est conçue pour une résolution de bureau ; la vue mobile n’est pas disponible."),
            ("it", "Questa pagina è progettata per la risoluzione desktop; la vista mobile non è disponibile."),
        ):
            with self.subTest(language=code):
                client.cookies[settings.LANGUAGE_COOKIE_NAME] = code
                self.assertIn(text, client.get(reverse("admin:accounts_user_changelist")).content.decode())
