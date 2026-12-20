"""``migrate --check --database=default``: the start lock of the service units (D-076, docs/DEPLOYMENT.md 8.1).

The units run it as ``ExecStartPre=``. It must exit non-zero while a migration of the default database is
pending, exit 0 otherwise, never apply anything and never open the address directory (alias ``addresses``,
its in-place migrations are the setup's business). ``migrate`` is the project's override (it marks the
process as a directory writer), so the Django behaviour is checked through it.
"""

from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.db import connection
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.recorder import MigrationRecorder
from django.test import TestCase

from leg_platform.addresses import storage


class MigrateCheckTests(TestCase):
    # Only the default database: a query on the address directory would fail the test.
    databases = {"default"}

    def run_check(self):
        # The override marks the process as a writer; restore the flag for the other tests.
        with patch.object(storage, "_writer", storage._writer):
            call_command("migrate", check_unapplied=True, database="default", stdout=StringIO(), stderr=StringIO())

    def test_no_pending_migration_passes(self):
        self.run_check()

    def test_a_pending_migration_refuses_with_exit_status_1_and_applies_nothing(self):
        graph = MigrationLoader(connection).graph
        # leaf_nodes() only excludes dependents in the same app (django/db/migrations/graph.py); a migration that no
        # other app depends on either keeps the history consistent while it is recorded as unapplied.
        app_label, name = next(key for key in sorted(graph.leaf_nodes()) if not graph.node_map[key].children)
        recorder = MigrationRecorder(connection)
        recorder.record_unapplied(app_label, name)

        with self.assertRaises(SystemExit) as caught:
            self.run_check()

        self.assertEqual(caught.exception.code, 1)
        self.assertNotIn((app_label, name), recorder.applied_migrations())
