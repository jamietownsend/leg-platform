"""Ask the local Gunicorn for the login page (D-145, the check of the automatic patch update): exit code 0 for HTTP 200.

One request to ``127.0.0.1:<LEG_WEB_PORT>`` (the bind address of the web unit of this instance, ``docs/DEPLOYMENT.md``
8.1, D-147; the port comes from the root-owned environment file) with the host of
``INSTANCE_BASE_URL`` (in ``ALLOWED_HOSTS``) and the header nginx sets for HTTPS; no redirect is followed, nothing else
is sent. Called by the root updater through ``systemd-run`` as the service user.
"""

import http.client
from urllib.parse import urlsplit

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.urls import reverse

TIMEOUT_SECONDS = 10


class Command(BaseCommand):
    help = "Check that the local Gunicorn answers the login page with 200 (D-145)."

    def add_arguments(self, parser):
        parser.add_argument("--port", type=int, default=None)

    def handle(self, *args, **options):
        host = urlsplit(settings.INSTANCE_BASE_URL).hostname or ""
        port = options["port"] or settings.LEG_WEB_PORT
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=TIMEOUT_SECONDS)
        try:
            connection.request(
                "GET", reverse("accounts:login"), headers={"Host": host, "X-Forwarded-Proto": "https"},
            )
            status = connection.getresponse().status
        except OSError as error:
            raise CommandError(f"The login page did not answer ({type(error).__name__}).") from error
        finally:
            connection.close()
        if status != 200:
            raise CommandError(f"The login page answered with HTTP {status}.")
        self.stdout.write("The login page answers.")
