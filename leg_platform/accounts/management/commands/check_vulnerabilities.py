"""Check the installed packages against OSV.dev and respond (D-145); at most once per hour unless ``--now``."""

from django.core.management.base import BaseCommand

from leg_platform.vulnerabilities import watch


class Command(BaseCommand):
    help = "Check the installed packages against published vulnerabilities (OSV.dev) and respond (D-145)."

    def add_arguments(self, parser):
        parser.add_argument("--now", action="store_true", help="Check now, also within the hour of the last check.")

    def handle(self, *args, **options):
        result = watch.run(force=options["now"])
        if result == "failed":
            # Not an error of the scheduled run: the portal stays online and the warning mail follows after 24 hours
            # without a successful check (owner decision 2026-12-20); the reason is in the application log.
            self.stderr.write("Vulnerability check: failed (see the application log).")
            return
        self.stdout.write(f"Vulnerability check: {result}.")
