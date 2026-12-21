"""Record and mail the result of the automatic patch update (D-145). Called by the root updater through
``leg-manage``; every argument is checked against a fixed pattern or list (input of root, checked anyway)."""

import logging

from django.core.management.base import BaseCommand, CommandError

from leg_platform.accounts import emails, security_log
from leg_platform.accounts.models import SecurityEvent
from leg_platform.vulnerabilities import advisories, watch

logger = logging.getLogger(__name__)

RESULTS = ("succeeded", "installed-locked", "failed", "rolled-back", "rollback-failed")
STEPS = (
    "", "disk", "copy", "install", "pip-check", "version", "check-deploy", "migrate-check", "switch", "login-page",
    "interrupted",
)


class Command(BaseCommand):
    help = "Record and mail the result of the automatic patch update (D-145)."

    def add_arguments(self, parser):
        parser.add_argument("result", choices=RESULTS)
        parser.add_argument("package")
        parser.add_argument("installed")
        parser.add_argument("target")
        parser.add_argument("advisories", nargs="+")
        parser.add_argument("--step", choices=STEPS, default="")

    def handle(self, *args, **options):
        package, installed, target = options["package"], options["installed"], options["target"]
        ids = options["advisories"]
        if (
            not advisories.PACKAGE_NAME.fullmatch(package)
            or advisories.release(installed) is None
            or not advisories.same_line(installed, target)
            or not all(advisories.ADVISORY_ID.fullmatch(advisory) for advisory in ids)
        ):
            raise CommandError("Invalid arguments.")
        result, step = options["result"], options["step"]
        event = (
            SecurityEvent.Event.SECURITY_UPDATE_SUCCEEDED
            if result in ("succeeded", "installed-locked") else SecurityEvent.Event.SECURITY_UPDATE_FAILED
        )
        detail = f"{package} {installed} -> {target}, {', '.join(ids)}, result {result}"
        if step:
            detail += f", step {step}"
        security_log.record(event, detail=detail)
        address = watch.recipient()
        if address:
            try:
                emails.send_security_update(address, result, step, package, installed, target, ids)
            except Exception as error:  # noqa: BLE001 - the result is recorded; the mail is best effort
                logger.error("The update mail could not be sent (%s).", type(error).__name__)
        self.stdout.write("Recorded.")
