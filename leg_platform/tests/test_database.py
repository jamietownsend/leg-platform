"""Tests of the MariaDB connection settings (D-002, D-028, D-030, D-031).

These tests need a MariaDB server and are tagged "mariadb". They run in continuous integration
against MariaDB 10.11 and 12.3. Without a server, exclude them:
``manage.py test --exclude-tag mariadb``.
"""

from django.conf import settings
from django.db import OperationalError, connection
from django.test import TestCase, tag

# Minimum supported MariaDB version (D-030): the oldest long-term support release with
# community support, also the minimum of Django 6.1.
MINIMUM_MARIADB_VERSION = (10, 11)
# MariaDB error 1577, "Cannot proceed, because event scheduler is disabled" (seen with event_scheduler=DISABLED).
EVENT_SCHEDULER_DISABLED = 1577


@tag("mariadb")
class MariaDbConnectionTests(TestCase):
    def _variable(self, name):
        with connection.cursor() as cursor:
            cursor.execute(f"SELECT @@{name}")
            return cursor.fetchone()[0]

    def test_backend_is_mariadb_in_a_supported_version(self):
        self.assertEqual(connection.vendor, "mysql")
        self.assertTrue(connection.mysql_is_mariadb)
        self.assertGreaterEqual(connection.mysql_version[:2], MINIMUM_MARIADB_VERSION)

    def test_connection_uses_utf8mb4(self):
        self.assertEqual(self._variable("character_set_connection"), "utf8mb4")
        self.assertEqual(self._variable("character_set_database"), "utf8mb4")
        self.assertEqual(self._variable("collation_database"), "utf8mb4_uca1400_ai_ci")

    def test_isolation_level_is_read_committed(self):
        # MariaDB 11.1 deprecated tx_isolation in favour of transaction_isolation; 10.11 only
        # has tx_isolation (MariaDB "Server System Variables").
        name = "transaction_isolation" if connection.mysql_version >= (11, 1) else "tx_isolation"
        self.assertEqual(self._variable(name), "READ-COMMITTED")

    def test_strict_mode_is_active(self):
        modes = set(self._variable("sql_mode").split(","))
        self.assertTrue(modes & {"STRICT_TRANS_TABLES", "STRICT_ALL_TABLES"})

    def test_sql_mode_is_set_by_the_settings(self):
        modes = set(self._variable("SESSION.sql_mode").split(","))
        self.assertEqual(modes, set(settings.DATABASE_SQL_MODE))

    def test_database_default_character_set_and_collation(self):
        # The database (here Django's test database) must be created with utf8mb4 and
        # utf8mb4_uca1400_ai_ci; MariaDB 10.11 would otherwise default to latin1 (D-031).
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT DEFAULT_CHARACTER_SET_NAME, DEFAULT_COLLATION_NAME "
                "FROM information_schema.SCHEMATA WHERE SCHEMA_NAME = DATABASE()"
            )
            self.assertEqual(cursor.fetchone(), ("utf8mb4", "utf8mb4_uca1400_ai_ci"))

    def test_collations_of_the_project_exist(self):
        # Default collation (utf8mb4_uca1400_ai_ci) and exact collation for identifier
        # columns (utf8mb4_bin, D-031) in every supported version. COLLATE fails for an
        # unknown collation; information_schema.COLLATIONS lists the UCA 14.0.0 collations
        # without the character set prefix and is therefore not used.
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT COLLATION(CONVERT('a' USING utf8mb4) COLLATE utf8mb4_uca1400_ai_ci), "
                "COLLATION(CONVERT('a' USING utf8mb4) COLLATE utf8mb4_bin)"
            )
            self.assertEqual(cursor.fetchone(), ("utf8mb4_uca1400_ai_ci", "utf8mb4_bin"))


@tag("mariadb")
class StoredObjectTests(TestCase):
    """The migrated schema holds no trigger, event, routine or view (D-119, owner decision 2026-12-20).

    The backup account may only read: its dumps skip triggers and events, so such an object would be missing from
    every backup without a warning. This also covers third-party apps. The application account cannot create such
    objects (it has neither TRIGGER, EVENT, CREATE ROUTINE nor CREATE VIEW, docs/INSTALLATION.md, "Database
    privileges"); information_schema shows this account only objects it holds a privilege on, so this test adds to
    those grants and to the text scan of tests/test_repository.py (BackupGrantTests).
    """

    def test_the_schema_has_no_trigger_event_routine_or_view(self):
        queries = {
            "TRIGGERS": "TRIGGER_SCHEMA",
            "EVENTS": "EVENT_SCHEMA",
            "ROUTINES": "ROUTINE_SCHEMA",
            "VIEWS": "TABLE_SCHEMA",
        }
        with connection.cursor() as cursor:
            for table, column in queries.items():
                try:
                    cursor.execute(f"SELECT COUNT(*) FROM information_schema.{table} WHERE {column} = DATABASE()")
                except OperationalError as error:
                    # 1577: the server runs with event_scheduler=DISABLED; then it has no events to dump.
                    if table == "EVENTS" and error.args[0] == EVENT_SCHEDULER_DISABLED:
                        continue
                    raise
                self.assertEqual(cursor.fetchone()[0], 0, table)
