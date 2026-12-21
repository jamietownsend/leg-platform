"""The first barrier of the lock (D-145): the WSGI and ASGI applications answer 503 to every request at once while the
portal is locked or a lock was asked for, before Django handles the request (no session, no database).

nginx serves the same maintenance page while locked, and the services are stopped; this barrier covers the seconds
between the request and the stop, and a web process that someone starts by hand. The lock files and the page are those
of this instance (``settings.INSTANCE_LAYOUT``, D-147); without a layout every request is refused (fail closed). The
page is the file the installation wrote (``layout.maintenance_page``), read once per process; without it a short fixed
text is served (never the portal).
"""

from django.conf import settings
from django.utils import translation
from django.utils.translation import gettext

from leg_platform.vulnerabilities import lock, maintenance

COMMON_HEADERS = [
    ("Cache-Control", "no-store"),
    ("Retry-After", "3600"),
    ("X-Content-Type-Options", "nosniff"),
]
_page = None


def _installed_page():
    try:
        return lock.configured().maintenance_page
    except Exception:  # noqa: BLE001 - no layout: the fixed text
        return None


def _load_page(path=None):
    path = path or _installed_page()
    if path is None:
        return None
    try:
        with open(path, "rb") as handle:
            data = handle.read(maintenance.MAX_BYTES + 1)
    except OSError:
        return None
    if not data or len(data) > maintenance.MAX_BYTES:
        return None
    return data


def response():
    """(headers, body) of the 503: the installed page as HTML with its CSP, else a fixed plain text."""
    global _page
    if _page is None:
        _page = _load_page() or b""
    if _page:
        headers = [("Content-Type", "text/html; charset=utf-8"), ("Content-Security-Policy", maintenance.CSP)]
        body = _page
    else:
        with translation.override(settings.LANGUAGE_CODE):
            body = gettext("The portal is temporarily closed. Please try again later.").encode("utf-8")
        headers = [("Content-Type", "text/plain; charset=utf-8"), ("Content-Security-Policy", "default-src 'none'")]
    return [*headers, *COMMON_HEADERS, ("Content-Length", str(len(body)))], body


class LockGate:
    def __init__(self, application, is_locked=None):
        self.application = application
        self.is_locked = is_locked or lock.instance_is_locked

    def __call__(self, environ, start_response):
        if not self.is_locked():
            return self.application(environ, start_response)
        headers, body = response()
        start_response("503 Service Unavailable", headers)
        return [body]


class AsgiLockGate:
    """The same barrier for the ASGI entry point: an HTTP request gets the 503 at once; a WebSocket is refused (the
    portal has none); the lifespan protocol passes through."""

    def __init__(self, application, is_locked=None):
        self.application = application
        self.is_locked = is_locked or lock.instance_is_locked

    async def __call__(self, scope, receive, send):
        if scope.get("type") not in ("http", "websocket") or not self.is_locked():
            return await self.application(scope, receive, send)
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1013})
            return None
        pairs, body = response()
        headers = [(name.lower().encode("latin-1"), value.encode("latin-1")) for name, value in pairs]
        await send({"type": "http.response.start", "status": 503, "headers": headers})
        await send({"type": "http.response.body", "body": body})
        return None
