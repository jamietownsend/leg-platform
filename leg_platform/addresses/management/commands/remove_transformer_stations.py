"""Remove the stored transformer stations of one municipality (D-118), by hand.

The way out when a scan is refused for good with "The number of buildings with a transformer station dropped too
much." (the map really names far fewer buildings than the stored rows), and the way to remove the rows of a
municipality that was taken out of the service area (a scan never touches them). The rows of scans by postal code
(before 2026-12-02, without a municipality) of the buildings of that municipality go too. The next complete scan stores
the municipality anew: run ``scan_transformer_stations`` right after this command. Until then its buildings have no station; a circuit derived from a station is removed by the
scheduled ``fill_transformer_circuits`` (a circuit chosen by hand stays).

Refused while an import or a scan runs: the rows are deleted under the lock of the import claim, as the setup changes
the directory file. Writes the address directory file, so it needs the state directory of the instance. One security
event with the municipality and the number of rows. Prints one fixed sentence.
"""

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from leg_platform.accounts import security_log
from leg_platform.accounts.models import SecurityEvent
from leg_platform.addresses import jobs, transformers
from leg_platform.addresses.models import HousekeepingStatus, ImportRequest
from leg_platform.addresses.storage import DIRECTORY_ALIAS, mark_writer


class Command(BaseCommand):
    help = "Remove the stored transformer stations of one municipality (the next scan stores them anew)."

    def add_arguments(self, parser):
        parser.add_argument("municipality", help="The name of the municipality as the address directory writes it.")

    def handle(self, *args, **options):
        municipality = options["municipality"].strip()
        if not municipality:
            raise CommandError("Name the municipality.")
        mark_writer()
        with transaction.atomic():
            ImportRequest.objects.get_or_create(pk=1)
            job = ImportRequest.objects.select_for_update().get(pk=1)
            if jobs.is_alive(job) or HousekeepingStatus.lease_active(timezone.now()):
                raise CommandError("An import, a scan or the housekeeping is running. Nothing was removed.")
            # The rows and the event together: when the event cannot be recorded, nothing is removed.
            with transaction.atomic(using=DIRECTORY_ALIAS):
                removed, earlier = transformers.remove_stations(municipality)
                if not removed and not earlier:
                    raise CommandError("No stored transformer stations for this municipality. Nothing was removed.")
                security_log.record(
                    SecurityEvent.Event.TRANSFORMER_STATIONS_REMOVED,
                    detail=f"municipality: {municipality}, rows: {removed}, rows of earlier scans: {earlier}",
                )
        self.stdout.write(
            f"Removed the stored transformer stations of the municipality: {removed} rows, "
            f"and {earlier} rows of earlier scans of its buildings."
        )
