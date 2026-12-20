"""Record that the root side locked or unlocked the portal (D-145). Called by ``leg-lock.service`` and ``leg-unlock``
through ``leg-manage``; it writes one security event and nothing else."""

from django.core.management.base import BaseCommand

from leg_platform.accounts import security_log
from leg_platform.accounts.models import SecurityEvent

EVENTS = {
    "executed": SecurityEvent.Event.SECURITY_LOCK_EXECUTED,
    "released": SecurityEvent.Event.SECURITY_LOCK_RELEASED,
}
# The fixed detail words the root side may pass (never free text).
DETAILS = ("", "accepted-advisories", "without-check")


class Command(BaseCommand):
    help = "Record the lock or the unlock of the portal in the security log (D-145)."

    def add_arguments(self, parser):
        parser.add_argument("event", choices=sorted(EVENTS))
        parser.add_argument("--detail", choices=DETAILS, default="")

    def handle(self, *args, **options):
        security_log.record(EVENTS[options["event"]], detail=options["detail"])
        self.stdout.write("Recorded.")
