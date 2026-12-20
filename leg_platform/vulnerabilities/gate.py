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


class LockGate:
    def __init__(self, application, is_locked=None):
        self.application = application
        self.is_locked = is_locked or lock.is_locked

    def __call__(self, environ, start_response):
        if not self.is_locked():
            return self.application(environ, start_response)
        with translation.override(settings.LANGUAGE_CODE):
            body = gettext("The portal is closed for maintenance. Please try again later.").encode("utf-8")
        start_response("503 Service Unavailable", [*HEADERS, ("Content-Length", str(len(body)))])
        return [body]
