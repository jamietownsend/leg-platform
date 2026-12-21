"""The page shown while the portal is locked (D-145, owner decision 2026-12-20): the style hash of the template equals
the CSP of the gate and of the nginx line of the runbook; placeholders filled and escaped; no "sharp s"; the gate
serves the installed file as HTML with 503, Retry-After and the CSP, and falls back to plain text without it."""

import shutil
import tempfile
from pathlib import Path
from unittest import TestCase, mock

from django.conf import settings
from django.test import override_settings

from leg_platform import instance_layout

from leg_platform.tests.test_server_scripts import load
from leg_platform.vulnerabilities import gate, maintenance

maintenance_page = load("maintenance_page")


class TemplateTests(TestCase):
    def template(self):
        return maintenance.TEMPLATE.read_text(encoding="utf-8")

    def test_the_style_hash_is_the_one_of_the_gate_and_of_nginx(self):
        self.assertEqual(maintenance.style_hash(self.template()), maintenance.STYLE_SHA256)
        self.assertIn(f"style-src '{maintenance.STYLE_SHA256}'", maintenance.CSP)
        runbook = (Path(settings.BASE_DIR) / "docs" / "DEPLOYMENT.md").read_text(encoding="utf-8")
        self.assertIn(f'add_header Content-Security-Policy "{maintenance.CSP}" always;', runbook)

    def test_no_script_no_inline_style_attribute_no_sharp_s(self):
        text = self.template()
        for forbidden in ("<script", "style=", "ß", "http://", "@import", "url("):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, text)
        self.assertEqual(text.count("<style>"), 1)

    def test_placeholders_are_filled_and_escaped(self):
        page = maintenance.fill(self.template(), 'LEG <Muster> & "Co"', "https://www.example.org/leg")
        self.assertNotIn("<INSTANCE_", page)
        self.assertIn("LEG &lt;Muster&gt; &amp; &quot;Co&quot;", page)
        self.assertIn('href="https://www.example.org/leg"', page)
        self.assertIn("Das Portal wird gewartet", page)
        self.assertEqual(maintenance.style_hash(page), maintenance.STYLE_SHA256)

    def test_without_a_website_the_line_is_dropped(self):
        page = maintenance.fill(self.template(), "LEG Muster")
        self.assertNotIn("Website:", page)
        self.assertNotIn("<INSTANCE_", page)

    def test_a_website_that_is_not_plain_https_is_refused(self):
        for website in ("http://example.org", 'https://example.org/"onload=x', "javascript:alert(1)",
                        "https://example.org/a b"):
            with self.subTest(website=website), self.assertRaises(ValueError):
                maintenance.fill(self.template(), "LEG", website)

    def test_the_script_writes_the_file(self):
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder, True)
        output = maintenance_page.write("LEG Muster", "https://www.example.org", folder / "out" / "page.html")
        text = output.read_text(encoding="utf-8")
        self.assertIn("LEG Muster", text)
        layout = instance_layout.layout("stage", root=folder)
        self.assertEqual(maintenance_page.main(["stage", "LEG", "ftp://x"], layout=layout), 2)
        self.assertEqual(maintenance_page.main(["stage", "LEG Muster"], layout=layout), 0)
        self.assertTrue(layout.maintenance_page.is_file())
        self.assertFalse(instance_layout.layout("production", root=folder).maintenance_page.exists())
        self.assertEqual(maintenance_page.main(["LEG"]), 2)

    def test_the_script_refuses_an_instance_outside_the_registry(self):
        # Without a layout from the test the script asks the root-owned registry of the server, which this machine
        # does not have (or which does not list the name): refused, nothing written.
        self.assertEqual(maintenance_page.main(["../etc", "LEG"]), 2)
        self.assertEqual(maintenance_page.main(["nosuchinstance", "LEG"]), 2)


class GatePageTests(TestCase):
    def setUp(self):
        self.addCleanup(setattr, gate, "_page", None)
        gate._page = None

    def call(self, locked=True):
        statuses = []
        body = gate.LockGate(lambda e, s: [b"app"], is_locked=lambda: locked)(
            {}, lambda status, headers: statuses.append((status, dict(headers)))
        )
        return statuses, b"".join(body)

    def test_the_installed_page_is_served_as_html_with_its_csp(self):
        page = maintenance.fill(maintenance.TEMPLATE.read_text(encoding="utf-8"), "LEG Muster")
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder, True)
        installed = folder / "page.html"
        installed.write_text(page, encoding="utf-8", newline="\n")
        layout = mock.Mock(maintenance_page=installed, lock_state=folder / "locked", request_flag=folder / "flag")
        with override_settings(INSTANCE_LAYOUT=layout):
            statuses, body = self.call()
        status, headers = statuses[0]
        self.assertEqual(status, "503 Service Unavailable")
        self.assertEqual(headers["Content-Type"], "text/html; charset=utf-8")
        self.assertEqual(headers["Content-Security-Policy"], maintenance.CSP)
        self.assertEqual(headers["Retry-After"], "3600")
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertIn("Das Portal wird gewartet".encode("utf-8"), body)
        self.assertNotIn(b"503", body)

    def test_without_the_file_a_plain_text_and_never_the_portal(self):
        missing = mock.Mock(maintenance_page=Path(tempfile.gettempdir()) / "missing-leg-page.html")
        with override_settings(INSTANCE_LAYOUT=missing):
            statuses, body = self.call()
        status, headers = statuses[0]
        self.assertEqual(status, "503 Service Unavailable")
        self.assertEqual(headers["Content-Type"], "text/plain; charset=utf-8")
        self.assertNotEqual(body, b"app")

    def test_without_a_layout_every_request_is_refused(self):
        # Fail closed (D-147): no INSTANCE_LAYOUT counts as locked; the portal is never served.
        statuses = []
        with override_settings(INSTANCE_LAYOUT=None):
            body = gate.LockGate(lambda e, s: [b"app"])({}, lambda status, headers: statuses.append(status))
        self.assertEqual(statuses, ["503 Service Unavailable"])
        self.assertNotEqual(b"".join(body), b"app")
