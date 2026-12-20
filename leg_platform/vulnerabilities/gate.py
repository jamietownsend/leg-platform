"""The first barrier of the lock (D-145): the WSGI application answers 503 to every request at once while the portal
is locked or a lock was asked for, before Django handles the request (no session, no database).

nginx serves its own maintenance page while locked, and the services are stopped; this barrier covers the seconds
between the request and the stop, and a web process that someone starts by hand.
"""

from django.conf import settings
from django.utils import translation
from django.utils.translation import gettext

from leg_platform.vulnerabilities import lock

HEADERS = [
    ("Content-Type", "text/plain; charset=utf-8"),
    ("Cache-Control", "no-store"),
    ("Retry-After", "3600"),
    ("Content-Security-Policy", "default-src 'none'"),
    ("X-Content-Type-Options", "nosniff"),
]


def _body():
    with translation.override(settings.LANGUAGE_CODE):
        return gettext("The portal is closed for maintenance. Please try again later.").encode("utf-8")


class LockGate:
    def __init__(self, application, is_locked=None):
        self.application = application
        self.is_locked = is_locked or lock.is_locked

    def __call__(self, environ, start_response):
        if not self.is_locked():
            return self.application(environ, start_response)
        body = _body()
        start_response("503 Service Unavailable", [*HEADERS, ("Content-Length", str(len(body)))])
        return [body]


class AsgiLockGate:
    """The same barrier for the ASGI entry point: an HTTP request gets the 503 at once; a WebSocket is refused (the
    portal has none); the lifespan protocol passes through."""

    def __init__(self, application, is_locked=None):
        self.application = application
        self.is_locked = is_locked or lock.is_locked

    async def __call__(self, scope, receive, send):
        if scope.get("type") not in ("http", "websocket") or not self.is_locked():
            return await self.application(scope, receive, send)
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1013})
            return None
        body = _body()
        headers = [(name.lower().encode("latin-1"), value.encode("latin-1")) for name, value in HEADERS]
        headers.append((b"content-length", str(len(body)).encode("latin-1")))
        await send({"type": "http.response.start", "status": 503, "headers": headers})
        await send({"type": "http.response.body", "body": body})
        return None
