"""Ask the local Gunicorn for the login page (D-145, the check of the automatic patch update): exit code 0 for HTTP 200.

One request over the Unix socket of this instance's Gunicorn (``settings.INSTANCE_LAYOUT.web_socket``, the socket unit of
``docs/DEPLOYMENT.md`` 8.1, D-147: no TCP port) with the host of ``INSTANCE_BASE_URL`` (in ``ALLOWED_HOSTS``) and the
headers nginx sets for HTTPS (``X-Forwarded-Proto``, a two-entry ``X-Forwarded-For`` as in 7.4); no redirect is followed,
nothing else is sent. Called by the root updater through ``systemd-run`` as the service user, in a unit that has the
socket's group.
"""

import http.client
import socket
from urllib.parse import urlsplit

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.urls import reverse

TIMEOUT_SECONDS = 10


class UnixHTTPConnection(http.client.HTTPConnection):
    """An HTTP/1.1 connection over a Unix stream socket (only ``connect`` differs from the standard library)."""

    def __init__(self, path, timeout=TIMEOUT_SECONDS):
        super().__init__("localhost", timeout=timeout)
        self.socket_path = str(path)

    def connect(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        try:
            sock.connect(self.socket_path)
        except OSError:
            sock.close()
            raise
        self.sock = sock


class Command(BaseCommand):
    help = "Check that the local Gunicorn answers the login page with 200 (D-145)."

    def handle(self, *args, **options):
        host = urlsplit(settings.INSTANCE_BASE_URL).hostname or ""
        connection = UnixHTTPConnection(settings.INSTANCE_LAYOUT.web_socket)
        try:
            connection.request(
                "GET", reverse("accounts:login"),
                headers={"Host": host, "X-Forwarded-Proto": "https", "X-Forwarded-For": "127.0.0.1, 127.0.0.1"},
            )
            status = connection.getresponse().status
        except OSError as error:
            raise CommandError(f"The login page did not answer ({type(error).__name__}).") from error
        finally:
            connection.close()
        if status != 200:
            raise CommandError(f"The login page answered with HTTP {status}.")
        self.stdout.write("The login page answers.")
