"""The nginx text of the runbook keeps token URLs out of the nginx logs (D-037, D-148; docs/DEPLOYMENT.md 7.2, 7.5).

Every route that carries a token in its path must be matched by the access-log ``map`` (redacted) and by the token
location of the server block, whose error log is discarded: nginx writes the request line into the error log for an
upstream that does not answer (V43, F-5). The location must keep the lock test and the proxy of every other location.
The patterns are compared with the URL configuration and with ``log_filters.TOKEN_URL_PATTERN``.
"""

import re
from pathlib import Path
from urllib.parse import unquote

from django.conf import settings
from django.test import SimpleTestCase
from django.urls import URLPattern, URLResolver, get_resolver

from leg_platform.log_filters import TOKEN_URL_PATTERN

TOKEN = "T" * 43


def runbook():
    return (Path(settings.BASE_DIR) / "docs" / "DEPLOYMENT.md").read_text(encoding="utf-8")


def pcre(pattern):
    """The nginx (PCRE) pattern as a Python pattern: only the named-group syntax differs in these lines."""
    return re.compile(pattern.replace("(?<", "(?P<"))


def routes(resolver=None, prefix=""):
    """Every route of the URL configuration as text, with its converters (``register/verify/<slug:token>/``)."""
    resolver = resolver or get_resolver()
    for entry in resolver.url_patterns:
        text = prefix + str(entry.pattern)
        if isinstance(entry, URLResolver):
            yield from routes(entry, text)
        elif isinstance(entry, URLPattern):
            yield text


def token_paths():
    return sorted("/" + route.replace("<slug:token>", TOKEN) for route in routes() if "<slug:token>" in route)


def other_paths():
    return sorted(
        "/" + re.sub(r"<[^>]+>", "1", route).lstrip("^").rstrip("$")
        for route in routes()
        if "<slug:token>" not in route and "(?P<" not in route
    )


class NginxRunbookTests(SimpleTestCase):
    def logged_map(self):
        """The body of the map that fills $leg_logged_uri."""
        match = re.search(r'^map "\$leg_token_path\|\$uri" \$leg_logged_uri \{\n((?:    .*\n)+?)\}', runbook(), re.M)
        self.assertIsNotNone(match, "the map of $leg_logged_uri of 7.2 was not found")
        return match.group(1)

    def path_map(self):
        """The pattern of the map on the normalised path ``$uri``."""
        match = re.search(r'^map \$uri \$leg_token_path \{\n\s*default "";\n\s*"~(\^\S+)" "token";\n\}', runbook(), re.M)
        self.assertIsNotNone(match, "the map on $uri of 7.2 was not found")
        return match.group(1)

    def token_locations(self):
        found = re.findall(r"^    location ~ (\S+) \{\n((?:        .*\n)+?)    \}", runbook(), re.M)
        return [(pcre(pattern), body) for pattern, body in found if "error_log /dev/null;" in body]

    def test_the_url_configuration_has_token_routes(self):
        # Guards the tests below against an empty list.
        self.assertGreaterEqual(len(token_paths()), 6, token_paths())

    def test_the_logged_path_is_the_request_unless_it_is_a_token_route_or_the_locked_page(self):
        # Three lines only: no other branch may log a path that holds a token (re-check of #60, N-1).
        lines = [line.strip() for line in self.logged_map().splitlines()]
        self.assertEqual(lines, [
            "default $request_uri;",
            '"~^token\\|" "<redacted token URL>";',
            '"|/leg-maintenance.html" "<locked: path not logged>";',
        ])
        self.assertIn('"$request_method $leg_logged_uri $server_protocol"', runbook())

    def test_the_maintenance_page_is_the_only_internal_redirect(self):
        # The locked branch of the map relies on it: another error_page would log $request_uri of its original request.
        pages = re.findall(r"^\s*error_page\s+(.+);$", runbook(), re.M)
        self.assertEqual(pages, ["503 /leg-maintenance.html"])
        self.assertIn('"|/leg-maintenance.html"', self.logged_map())
        self.assertIn("location = /leg-maintenance.html {", runbook())

    def test_every_token_route_is_redacted_in_the_access_log_and_in_the_application_log(self):
        path_map = pcre(self.path_map())
        for path in token_paths():
            with self.subTest(path=path):
                self.assertIsNotNone(path_map.match(path))
                self.assertNotIn(TOKEN, TOKEN_URL_PATTERN.sub("x", path))

    def test_every_spelling_of_a_token_url_is_redacted_by_the_normalised_path(self):
        # nginx decodes the path and merges slashes before it selects the location and fills $uri (security review of
        # #60, L-2), so the map on $uri sees the same path as the location.
        path_map = pcre(self.path_map())
        for raw in ("/register/%76erify/" + TOKEN + "/", "/register/verify%2F" + TOKEN + "/", "//register/verify/" + TOKEN + "/",
                    "/register/./verify/" + TOKEN + "/", "/sign-in-method/verify/" + TOKEN):
            with self.subTest(raw=raw):
                normalised = re.sub(r"/(?:\./)+", "/", re.sub(r"/{2,}", "/", unquote(raw)))
                self.assertIsNotNone(path_map.match(normalised))
        for path in token_paths():
            self.assertIsNotNone(path_map.match(path), path)

    def test_the_path_map_and_the_token_location_use_the_same_pattern(self):
        self.assertEqual([p.pattern for p, _ in self.token_locations()], [self.path_map().replace("(?<", "(?P<")])

    def test_no_secret_route_uses_another_parameter_name(self):
        # A new secret route named <slug:key> or <str:code> would be missed by the map and the location (L-3).
        for route in routes():
            if re.search(r"(?:^|/)(?:verify|stop)/", route) and "<" in route:
                with self.subTest(route=route):
                    self.assertEqual(re.findall(r"<[^>]+>", route), ["<slug:token>"])

    def test_exactly_one_token_location_discards_the_error_log_of_every_token_route(self):
        locations = self.token_locations()
        self.assertEqual(len(locations), 1)
        pattern, _ = locations[0]
        for path in token_paths():
            with self.subTest(path=path):
                self.assertIsNotNone(pattern.match(path))

    def test_the_token_location_matches_no_other_route(self):
        # Only the token routes lose their error log; the pages of the same prefix without a token keep it.
        pattern, _ = self.token_locations()[0]
        others = other_paths()
        self.assertIn("/email-change/stop/", others)
        for path in others:
            with self.subTest(path=path):
                self.assertIsNone(pattern.match(path))

    def test_the_token_location_keeps_the_lock_and_the_proxy(self):
        _, body = self.token_locations()[0]
        self.assertIn("if (-f /var/lib/leg-platform-lock-<ID>/locked) { return 503; }", body)
        self.assertIn("include snippets/leg-platform-<ID>-proxy.conf;", body)

    def test_every_server_block_listens_on_ipv6(self):
        text = runbook()
        self.assertEqual(text.count("    listen 443 ssl;\n    listen [::]:443 ssl;\n"), 1)
        self.assertEqual(text.count("    listen 80;\n    listen [::]:80;\n"), 2)
        self.assertIn("    listen 80 default_server;\n    listen [::]:80 default_server;\n"
                      "    listen 443 ssl default_server;\n    listen [::]:443 ssl default_server;\n", text)
