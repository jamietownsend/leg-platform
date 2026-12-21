"""The page shown while the portal is locked (D-145; owner decision 2026-12-20, designer variant B). Standard library
only: the root tool ``scripts/server/maintenance_page.py`` fills it at the installation (the file of the instance,
``instance_layout.Layout.maintenance_page``, D-147), the WSGI and ASGI gates serve the filled file, nginx serves it as
its 503 page.

* The template ``scripts/server/maintenance.html`` holds the placeholders ``<INSTANCE_NAME>`` and
  ``<INSTANCE_WEBSITE_URL>`` (no instance value in the repository, D-013, D-014); the website block is dropped when the
  instance has none.
* Its only style is one inline ``<style>`` element: the CSP allows exactly that content by its SHA-256
  (``STYLE_SHA256``); a test computes it from the template, so the gate, nginx (``docs/DEPLOYMENT.md`` 7.2) and the
  file cannot drift. No script, no external resource, no form.
"""

import base64
import hashlib
import html
import re
from pathlib import Path

TEMPLATE = Path(__file__).resolve().parents[2] / "scripts" / "server" / "maintenance.html"
STYLE_SHA256 = "sha256-93m0lv1PQPhpz3+7+TT0E9wZ3iwVWKTk9oM5R7LOC0Y="
CSP = (
    f"default-src 'none'; style-src '{STYLE_SHA256}'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)
STYLE = re.compile(r"<style>(.*?)</style>", re.S)
WEBSITE_BLOCK = re.compile(r"<!-- website -->.*?<!-- /website -->", re.S)
HTTPS_URL = re.compile(r"https://[A-Za-z0-9.-]+(?::[0-9]{1,5})?(?:/[A-Za-z0-9._~/%-]*)?")
MAX_BYTES = 64 * 1024


def normalized(text):
    return text.replace("\r\n", "\n")


def style_hash(text):
    """The CSP source of the content of the one ``<style>`` element (``sha256-<base64>``)."""
    match = STYLE.search(normalized(text))
    if match is None:
        raise ValueError("The page has no style element.")
    digest = hashlib.sha256(match.group(1).encode("utf-8")).digest()
    return "sha256-" + base64.b64encode(digest).decode("ascii")


def fill(template, name, website=""):
    """The page of the instance: the name HTML-escaped, the website only a clean https address (else left out)."""
    name = name.strip()
    if not name or len(name) > 100 or any(ord(c) < 32 for c in name):
        raise ValueError("The instance name is not valid.")
    page = normalized(template)
    website = (website or "").strip()
    if website and not HTTPS_URL.fullmatch(website):
        raise ValueError("The website must be a plain https address.")
    if website:
        page = page.replace("<INSTANCE_WEBSITE_URL>", html.escape(website, quote=True))
        page = page.replace("<!-- website -->", "").replace("<!-- /website -->", "")
    else:
        page = WEBSITE_BLOCK.sub("", page)
    return page.replace("<INSTANCE_NAME>", html.escape(name, quote=True))
