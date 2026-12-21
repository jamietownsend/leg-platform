"""The host-level names of one instance and the root-owned instance registry (D-147, ``leg_platform.instance_layout``):
strict identifiers (no traversal, no wildcard, no escaping), one naming scheme, no path shared between two instances,
and a registry that is refused when it is a link, not a regular file, not root's, or writable by group or others (a file
the service user could write is never a source)."""

import os
import shutil
import stat
import tempfile
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from unittest import TestCase, skipUnless

from leg_platform import instance_layout
from leg_platform.instance_layout import InstanceError

POSIX = hasattr(os, "getuid") and hasattr(os, "symlink") and os.name == "posix"

PATH_PROPERTIES = (
    "base", "app", "venv", "instance_static", "environment_file", "state_directory", "logs_directory",
    "address_directory_file", "request_flag", "lock_directory", "lock_state", "accepted_file", "run_lock", "web_root",
    "static_root", "maintenance_page", "backup_directory", "backup_status_file", "update_state_directory",
    "attempts_file", "web_socket",
)
NAME_PROPERTIES = ("service_user", "backup_user", "database", "state_name", "socket_group")


class IdentifierTests(TestCase):
    def test_valid_identifiers(self):
        for value in ("stage", "production", "a", "test2", "a" * 12):
            with self.subTest(value=value):
                self.assertEqual(instance_layout.validate_identifier(value), value)

    def test_invalid_identifiers(self):
        for value in ("", "a" * 13, "Stage", "1stage", "stage-1", "stage_1", "stage.1", "../stage", "stage/x",
                      "stage\n", " stage", "stage ", "%i", "*", "st%ge", "ståge", None, 1, b"stage"):
            with self.subTest(value=value), self.assertRaises(InstanceError):
                instance_layout.validate_identifier(value)
        with self.assertRaises(InstanceError):
            instance_layout.layout("../etc")

    def test_reserved_identifiers_are_refused(self):
        # Security review of #59, L-3: names that collide with host-level names of the scheme or of the layout before
        # D-147 (leg-platform-lock, leg-platform-backup, leg-platform-default, instances, /opt/leg-platform/app, venv).
        for value in ("default", "lock", "backup", "instances", "app", "venv"):
            with self.subTest(value=value), self.assertRaises(InstanceError):
                instance_layout.validate_identifier(value)
        with self.assertRaises(InstanceError):
            instance_layout.parse_registry("stage\nlock\n")
        self.assertEqual(instance_layout.validate_identifier("local"), "local")


class SchemeTests(TestCase):
    def test_the_documented_names_of_an_instance(self):
        layout = instance_layout.layout("stage")
        expected = {
            "service_user": "leg-platform-stage",
            "backup_user": "leg-backup-stage",
            "database": "leg_platform_stage",
            "app": "/opt/leg-platform/stage/app",
            "venv": "/opt/leg-platform/stage/venv",
            "environment_file": "/etc/leg-platform/stage.env",
            "state_directory": "/var/lib/leg-platform-stage",
            "logs_directory": "/var/log/leg-platform-stage",
            "request_flag": "/var/lib/leg-platform-stage/lock-request",
            "lock_state": "/var/lib/leg-platform-lock-stage/locked",
            "accepted_file": "/var/lib/leg-platform-lock-stage/accepted-advisories",
            "run_lock": "/var/lib/leg-platform-lock-stage/.run.lock",
            "maintenance_page": "/var/www/leg-platform-stage/maintenance/leg-maintenance.html",
            "static_root": "/var/www/leg-platform-stage/static",
            "backup_directory": "/var/backups/leg-platform-stage",
            "backup_status_file": "/var/lib/leg-platform-backup-stage/housekeeping-backup.json",
            "attempts_file": "/var/lib/leg-security-update-stage/attempts.json",
            "address_directory_file": "/var/lib/leg-platform-stage/address-directory.sqlite3",
        }
        for name, value in expected.items():
            with self.subTest(name=name):
                actual = getattr(layout, name)
                self.assertEqual(actual if isinstance(actual, str) else actual.as_posix(), value)
        self.assertEqual(layout.stopped_units, (
            "leg-platform-web@stage.socket", "leg-platform-web@stage.service", "leg-platform-mail@stage.service",
            "leg-platform-imports@stage.service", "leg-platform-tasks@stage.service"))
        self.assertEqual(layout.started_units, layout.stopped_units[:4])
        # D-147 (owner decision 2026-12-21): a Unix socket per instance, its own group, no TCP port.
        self.assertEqual(layout.web_socket.as_posix(), "/run/leg-platform-web-stage.sock")
        self.assertEqual(layout.socket_group, "leg-web-stage")
        self.assertEqual(layout.unit("leg-lock", "path"), "leg-lock@stage.path")

    def test_every_path_is_absolute_without_traversal_and_carries_the_identifier(self):
        layout = instance_layout.layout("stage")
        for name in PATH_PROPERTIES:
            with self.subTest(name=name):
                path = getattr(layout, name).as_posix()
                self.assertTrue(path.startswith(("/opt/", "/etc/", "/var/", "/run/")), path)
                self.assertNotIn("..", PurePosixPath(path).parts)
                self.assertIn("stage", path)
                self.assertFalse(any(ord(character) < 32 for character in path))

    def test_two_instances_share_no_path_no_account_and_no_unit(self):
        stage, production = instance_layout.layout("stage"), instance_layout.layout("production")
        stage_values = {getattr(stage, name).as_posix() for name in PATH_PROPERTIES}
        production_values = {getattr(production, name).as_posix() for name in PATH_PROPERTIES}
        self.assertFalse(stage_values & production_values)
        for name in NAME_PROPERTIES:
            self.assertNotEqual(getattr(stage, name), getattr(production, name))
        self.assertFalse(set(stage.stopped_units) & set(production.stopped_units))
        for path in stage_values:
            # No path of one instance is inside a folder of the other.
            for folder in (production.base, production.state_directory, production.lock_directory,
                           production.backup_directory, production.web_root):
                self.assertFalse(path.startswith(folder.as_posix() + "/"), path)

    def test_a_test_root_moves_every_path_below_it(self):
        folder = Path(tempfile.gettempdir()) / "leg-layout"
        layout = instance_layout.layout("stage", root=folder)
        for name in PATH_PROPERTIES:
            self.assertIn(folder, getattr(layout, name).parents)


class RegistryTextTests(TestCase):
    def test_comments_and_blank_lines(self):
        self.assertEqual(instance_layout.parse_registry("# host\n\nstage\n  production  \n"), ("stage", "production"))
        self.assertEqual(instance_layout.parse_registry(""), ())

    def test_a_bad_line_a_duplicate_or_too_many_refuse_the_whole_file(self):
        for text in ("stage\n../etc\n", "stage\nstage\n", "stage production\n", "Stage\n",
                     "".join(f"i{n}\n" for n in range(17))):
            with self.subTest(text=text[:20]), self.assertRaises(InstanceError):
                instance_layout.parse_registry(text)

    def test_owner_and_modes_are_checked_on_every_platform(self):
        def info(uid=0, mode=0o100644):
            return SimpleNamespace(st_uid=uid, st_mode=mode)

        instance_layout._check_trusted(info(), "file", 0)
        for bad in (info(uid=1000), info(mode=0o100664), info(mode=0o100646), info(mode=0o100666)):
            with self.subTest(bad=bad), self.assertRaises(InstanceError):
                instance_layout._check_trusted(bad, "file", 0)


@skipUnless(POSIX, "POSIX owners, modes and links")
class RegistryFileTests(TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.registry = self.folder / "instances"
        self.registry.write_text("stage\nproduction\n", encoding="ascii")
        os.chmod(self.registry, 0o644)
        self.uid = os.getuid()

    def read(self, path=None, uid=None):
        return instance_layout.read_registry(path or self.registry, self.uid if uid is None else uid,
                                             check_folders=False)

    def test_a_trusted_file_is_read(self):
        self.assertEqual(self.read(), ("stage", "production"))
        layout = instance_layout.registered_layout("stage", self.registry, expected_uid=self.uid,
                                                   check_folders=False)
        self.assertEqual(layout.identifier, "stage")
        with self.assertRaises(InstanceError):
            instance_layout.registered_layout("test", self.registry, expected_uid=self.uid, check_folders=False)

    def test_a_file_writable_by_group_or_others_is_refused(self):
        # The file a service user could write: never a source of the root tools.
        for mode in (0o664, 0o646, 0o666):
            os.chmod(self.registry, mode)
            with self.subTest(mode=oct(mode)), self.assertRaises(InstanceError):
                self.read()

    def test_a_file_of_another_owner_is_refused(self):
        with self.assertRaises(InstanceError):
            self.read(uid=self.uid + 1)

    def test_a_link_is_refused(self):
        link = self.folder / "link"
        os.symlink(self.registry, link)
        with self.assertRaises(InstanceError):
            self.read(link)

    def test_a_folder_or_a_fifo_is_refused(self):
        with self.assertRaises(InstanceError):
            self.read(self.folder)
        fifo = self.folder / "fifo"
        os.mkfifo(fifo)
        with self.assertRaises(InstanceError):
            self.read(fifo)

    def test_an_oversized_or_non_ascii_file_is_refused(self):
        self.registry.write_bytes(b"stage\n" * 1000)
        with self.assertRaises(InstanceError):
            self.read()
        self.registry.write_bytes("ståge\n".encode("utf-8"))
        with self.assertRaises(InstanceError):
            self.read()

    def test_a_missing_file_is_refused(self):
        with self.assertRaises(InstanceError):
            self.read(self.folder / "missing")

    def test_a_folder_writable_by_others_is_refused(self):
        os.chmod(self.folder, 0o777)
        with self.assertRaises(InstanceError):
            instance_layout.read_registry(self.registry, self.uid, check_folders=True)

    def test_a_linked_folder_is_refused(self):
        linked = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, linked, True)
        link = linked / "etc"
        os.symlink(self.folder, link)
        with self.assertRaises(InstanceError):
            instance_layout.read_registry(link / "instances", self.uid, check_folders=True)

    def test_the_server_registry_is_root_owned(self):
        # The defaults: the fixed path and uid 0; on a test machine without it (or with another owner) refused.
        if not Path(str(instance_layout.REGISTRY)).exists():
            with self.assertRaises(InstanceError):
                instance_layout.read_registry()
        self.assertEqual(stat.S_IMODE(os.stat(self.registry).st_mode), 0o644)
