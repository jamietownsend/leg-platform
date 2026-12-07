"""The writer marker reaches a directory connection that an earlier task of the same process opened read-only (D-075).

Found on the stage rehearsal (2026-12-01): ``run_scheduled_tasks`` runs every task in one process; a task before
``scheduled_address_import`` (``fill_transformer_circuits``, even without any location) opened the directory
connection while the process was not yet a writer, so it got ``PRAGMA query_only``; ``mark_writer`` only set a flag,
and the daily address and plant imports failed with "attempt to write a readonly database".

The test settings make the whole test process a writer; these tests switch the flag off like the real processes.
"""

import threading
from datetime import datetime, time
from zoneinfo import ZoneInfo
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.db import OperationalError, connections, transaction
from django.test import SimpleTestCase, TransactionTestCase, override_settings, tag

from leg_platform.accounts.management.commands import run_scheduled_tasks
from leg_platform.addresses import housekeeping, importer, plants, schedule, storage
from leg_platform.addresses.models import Directory, HousekeepingStatus, ImportRequest, PlantRegister
from leg_platform.addresses.tests.test_directory import archive_bytes, item_bytes
from leg_platform.addresses.tests.test_plants import archive as plant_archive
from leg_platform.addresses.tests.test_plants import csv_text, plant_line

ALIAS = storage.DIRECTORY_ALIAS


def opened():
    return connections[ALIAS].connection is not None


def read_only():
    with connections[ALIAS].cursor() as cursor:
        cursor.execute("PRAGMA query_only")
        return cursor.fetchone()[0] == 1


class WriterOffMixin:
    """The process starts as a reader, like every real process before it declares itself a writer."""

    databases = {"default", "addresses"}

    def setUp(self):
        connections[ALIAS].close()
        self.enterContext(patch.object(storage, "_writer", False))
        storage._thread.read_only_connection = None

    def tearDown(self):
        connections[ALIAS].close()
        storage._thread.read_only_connection = None


@tag("mariadb")
class ScheduledTasksWriterTests(WriterOffMixin, TransactionTestCase):
    """``run_scheduled_tasks`` as on a server: only the network is replaced."""

    def network(self):
        """The one place that talks to the network (``importer._chunks``, also used by ``plants``): fixed answers."""
        address_archive = archive_bytes()
        plants_zip = plant_archive(csv_text([plant_line(1)])).getvalue()
        answers = {
            importer.ITEM_URL: item_bytes(address_archive),
            importer.ASSET_URL: address_archive,
            importer.PLANT_URL: plants_zip,
        }
        calls = []

        def chunks(session, url, limit, on_chunk=None, *, on_headers=None, **kwargs):
            calls.append(url)
            if on_headers is not None:
                on_headers({"Last-Modified": "Tue, 01 Dec 2026 06:00:00 GMT"})
            yield answers[url]

        self.enterContext(patch.object(importer, "_chunks", side_effect=chunks))
        self.enterContext(patch.object(plants, "_chunks", side_effect=chunks))
        return calls

    def setUp(self):
        super().setUp()
        self.enterContext(override_settings(ADDRESS_IMPORT_AUTOMATIC=True))
        # The free disk of the build machine is not the subject here.
        self.enterContext(patch.object(importer, "_require_free_disk"))
        self.enterContext(patch.object(plants, "_require_free_disk"))
        # Not a Sunday and not a Saturday, as on the stage run: housekeeping and the transformer scan do nothing.
        self.enterContext(patch.object(housekeeping, "run_scheduled", return_value=housekeeping.NOT_SUNDAY))
        self.enterContext(patch.object(schedule, "run_transformer_weekly", return_value=schedule.NOT_SATURDAY))
        # The daily run is due at once (any time of day of the test run).
        schedule.set_import_run_time(time(0, 0))

    def test_the_daily_imports_write_after_an_earlier_task_read_the_directory(self):
        calls = self.network()
        out, err = StringIO(), StringIO()
        call_command("run_scheduled_tasks", stdout=out, stderr=err)
        self.assertEqual(err.getvalue(), "")
        self.assertIn("Address directory run: imported.", out.getvalue())
        self.assertEqual(calls, [importer.ITEM_URL, importer.ASSET_URL, importer.PLANT_URL])
        self.assertEqual(Directory.objects.get(pk=1).row_count, 1)
        self.assertEqual(PlantRegister.objects.get(pk=1).row_count, 1)
        job = ImportRequest.objects.get(pk=1)
        self.assertEqual(job.state, ImportRequest.State.SUCCEEDED)
        self.assertEqual(job.last_plant_state, ImportRequest.State.SUCCEEDED)
        self.assertFalse(read_only())

    def test_fill_transformer_circuits_opens_the_directory_even_without_locations(self):
        # The task that opened the connection on the stage server (no location there yet).
        call_command("fill_location_egids", stdout=StringIO())
        self.assertFalse(opened())
        call_command("fill_transformer_circuits", stdout=StringIO())
        self.assertTrue(opened())
        self.assertTrue(read_only())


@tag("mariadb")
class MarkWriterTests(WriterOffMixin, TransactionTestCase):
    """``mark_writer`` after a read: the read-only connection of the thread is replaced; the default is unchanged."""

    def test_a_reader_stays_read_only_without_a_marker(self):
        self.assertIsNone(Directory.objects.filter(pk=1).first())
        self.assertTrue(read_only())
        with self.assertRaises(OperationalError) as error:
            Directory.objects.create(pk=1, checksum="0" * 64)
        self.assertIn("readonly", str(error.exception).lower())

    def test_mark_writer_after_a_read_closes_the_read_only_connection_and_writes(self):
        self.assertIsNone(Directory.objects.filter(pk=1).first())
        self.assertTrue(read_only())
        storage.mark_writer()
        self.assertFalse(opened())
        Directory.objects.create(pk=1, checksum="0" * 64)
        self.assertFalse(read_only())
        # The same write path as the daily run after a takeover.
        importer.clear_stale_lease()
        self.assertEqual(Directory.objects.count(), 1)

    def test_mark_writer_before_any_connection_still_works(self):
        storage.mark_writer()
        self.assertFalse(opened())
        Directory.objects.create(pk=1, checksum="0" * 64)
        self.assertFalse(read_only())

    def test_mark_writer_leaves_a_writable_connection_open(self):
        storage.mark_writer()
        Directory.objects.create(pk=1, checksum="0" * 64)
        connection = connections[ALIAS].connection
        storage.mark_writer()
        self.assertIs(connections[ALIAS].connection, connection)

    def test_a_read_only_connection_cannot_start_a_transaction(self):
        # The directory begins every transaction with BEGIN IMMEDIATE (``storage.directory_database``), which a
        # read-only connection refuses: so the close of ``mark_writer`` never meets an open transaction in practice.
        self.assertTrue(read_only())
        with self.assertRaises(OperationalError):
            with transaction.atomic(using=ALIAS):
                pass

    def test_mark_writer_inside_a_transaction_on_the_directory_is_refused_and_changes_nothing(self):
        # Defensive: should a later change let a read-only connection hold a transaction, closing it would break that
        # transaction; the marker refuses instead and changes nothing.
        self.assertTrue(read_only())
        connection = connections[ALIAS].connection
        with patch.object(connections[ALIAS], "in_atomic_block", True):
            with self.assertRaises(RuntimeError):
                storage.mark_writer()
            with self.assertRaises(RuntimeError):
                storage.mark_thread_writer()
        self.assertFalse(storage.is_writer())
        self.assertIs(connections[ALIAS].connection, connection)
        self.assertTrue(read_only())

    def test_mark_thread_writer_after_a_read_closes_the_read_only_connection_of_that_thread(self):
        self.assertTrue(read_only())
        storage.mark_thread_writer()
        try:
            self.assertFalse(opened())
            Directory.objects.create(pk=1, checksum="0" * 64)
        finally:
            storage.unmark_thread_writer()

    def test_mark_writer_in_another_thread_leaves_the_connection_of_this_thread_alone(self):
        # Django keeps one connection per thread: a marker reaches only the thread that sets it.
        self.assertTrue(read_only())
        connection = connections[ALIAS].connection
        worker = threading.Thread(target=storage.mark_writer)
        worker.start()
        worker.join()
        self.assertTrue(storage.is_writer())
        self.assertIs(connections[ALIAS].connection, connection)
        self.assertTrue(read_only())


@tag("mariadb")
class HousekeepingWriterTests(WriterOffMixin, TransactionTestCase):
    """``housekeeping`` declares the process a writer only when a run starts (security review 2026-12-01): it is task
    10 of ``run_scheduled_tasks``, every 15 minutes, and the tasks after it must stay readers on the other ticks."""

    TUESDAY = datetime(2026, 12, 1, 15, 30, tzinfo=ZoneInfo("Europe/Zurich"))
    SUNDAY = datetime(2026, 12, 6, 5, 0, tzinfo=ZoneInfo("Europe/Zurich"))

    def run_command(self, moment, *arguments):
        seen = {}

        def execute(now):
            seen["writer"] = storage.is_writer()
            housekeeping._release_lease()

        with patch("django.utils.timezone.now", return_value=moment), \
                patch.object(housekeeping, "_execute", side_effect=execute):
            call_command("housekeeping", *arguments, stdout=StringIO())
        return seen

    def test_a_scheduled_tick_outside_sunday_leaves_the_process_a_reader(self):
        Directory.objects.filter(pk=1).first()  # an earlier task read the directory
        self.assertEqual(self.run_command(self.TUESDAY), {})
        self.assertFalse(storage.is_writer())
        self.assertTrue(read_only())
        with self.assertRaises(OperationalError):
            Directory.objects.create(pk=1, checksum="0" * 64)

    def test_a_refused_scheduled_run_leaves_the_process_a_reader(self):
        HousekeepingStatus.objects.update_or_create(pk=1, defaults={"last_run_week": housekeeping._week(self.SUNDAY)})
        self.assertEqual(self.run_command(self.SUNDAY), {})
        self.assertFalse(storage.is_writer())
        self.assertTrue(read_only())

    def test_a_scheduled_run_marks_the_writer_before_it_touches_the_directory(self):
        self.assertTrue(read_only())
        self.assertEqual(self.run_command(self.SUNDAY), {"writer": True})
        self.assertFalse(opened())  # the read-only connection was closed by the marker
        self.assertFalse(read_only())

    def test_the_manual_command_marks_the_writer_before_it_touches_the_directory(self):
        self.assertEqual(self.run_command(self.TUESDAY, "--now"), {"writer": True})
        self.assertFalse(read_only())

    def test_a_failing_marker_releases_the_lease(self):
        with patch.object(storage, "mark_writer", side_effect=RuntimeError), \
                self.assertRaises(RuntimeError):
            housekeeping.run_now("manual", now=self.TUESDAY, on_start=storage.mark_writer)
        self.assertIsNone(HousekeepingStatus.objects.get(pk=1).running_until)


class TaskOrderTests(SimpleTestCase):
    def test_the_daily_import_is_the_last_task(self):
        # It declares the process a writer on every tick (its fallback queue consumer may write at any time), so no
        # task may follow it in the same process (D-075).
        self.assertEqual(run_scheduled_tasks.TASKS[-1], "scheduled_address_import")
