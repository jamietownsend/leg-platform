"""The root tools of the server (D-145, D-147, ``scripts/server/``): the lock executor and ``leg-unlock``, each acting on
exactly one instance. Run with the layout of an instance below a temporary folder and a recorded command runner: no
command is executed, nothing is sent."""

import importlib.util
import os
import shutil
import stat
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase, mock, skipUnless

from leg_platform import instance_layout
from leg_platform.vulnerabilities import advisories

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts" / "server"


def load(name):
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    spec = importlib.util.spec_from_file_location(f"leg_server_{name}", SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


lock_execute = load("lock_execute")
unlock = load("unlock")
server_common = sys.modules["server_common"]


class Runner:
    def __init__(self, code=0):
        self.calls = []
        self.code = code

    def __call__(self, arguments, check=False, timeout=None):
        self.calls.append(list(arguments))
        return SimpleNamespace(returncode=self.code)


def severe(advisory="GHSA-aaaa-bbbb-cccc", fixed=()):
    return advisories.Finding(package="django", installed="6.1.4", advisory=advisory, aliases=("CVE-2026-0001",),
                              score=9.8, vector="", confidentiality_high=True, fixed=fixed)


class Paths(TestCase):
    """Two instances below one temporary folder; the tools act on ``stage`` only."""

    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.layout = instance_layout.layout("stage", root=self.folder)
        self.other = instance_layout.layout("production", root=self.folder)
        for layout in (self.layout, self.other):
            layout.state_directory.mkdir(parents=True)
            layout.lock_directory.mkdir(parents=True)
        self.request = self.layout.request_flag
        self.state = self.layout.lock_state
        self.accepted = self.layout.accepted_file

    def lock_execute(self, runner, layout=None):
        return lock_execute.main(layout or self.layout, runner)

    def assert_other_untouched(self, runner):
        """Nothing of the other instance was named in a command, and its lock files do not exist."""
        for call in runner.calls:
            for word in call:
                self.assertNotIn("production", str(word), call)
        self.assertFalse(self.other.lock_state.exists())
        self.assertFalse(self.other.request_flag.exists())


class LockExecuteTests(Paths):
    def test_a_request_locks_stops_the_services_and_removes_the_flag(self):
        self.request.write_text("anything the application wrote", encoding="utf-8")
        runner = Runner()
        self.assertEqual(self.lock_execute(runner), 0)
        self.assertTrue(self.state.exists())
        self.assertIn('"cause": "application request"', self.state.read_text(encoding="utf-8"))
        self.assertNotIn("anything", self.state.read_text(encoding="utf-8"))
        self.assertFalse(self.request.exists())
        self.assertEqual(runner.calls[0], [server_common.SYSTEMCTL, "stop", *self.layout.stopped_units])
        self.assertNotIn("mariadb.service", runner.calls[0])
        self.assertEqual(runner.calls[1], [server_common.LEG_MANAGE, "stage", "web", "security_lock_event", "executed"])

    def test_a_second_run_keeps_the_state_and_records_nothing_new(self):
        self.lock_execute(Runner())
        before = self.state.read_text(encoding="utf-8")
        runner = Runner()
        self.lock_execute(runner)
        self.assertEqual(self.state.read_text(encoding="utf-8"), before)
        self.assertEqual(len(runner.calls), 1)

    def test_a_failed_stop_is_reported_and_the_lock_stays(self):
        self.assertEqual(self.lock_execute(Runner(code=5)), 1)
        self.assertTrue(self.state.exists())

    def test_the_units_never_include_the_database_or_the_web_server(self):
        units = set(self.layout.stopped_units) | set(self.layout.started_units)
        self.assertFalse(any(name.startswith(("mariadb", "nginx", "leg-backup")) for name in units))


class UnlockTests(Paths):
    def run_unlock(self, argv, findings=(), runner=None, finder=None):
        runner = runner or Runner()
        code = unlock.main(argv, self.layout, runner, finder or (lambda packages: list(findings)), {"django": "6.1.4"})
        return code, runner

    def lock(self):
        self.state.write_text("{}", encoding="utf-8")

    def test_not_locked_does_nothing(self):
        code, runner = self.run_unlock([])
        self.assertEqual(code, 0)
        self.assertEqual(runner.calls, [])

    def test_refused_while_a_package_is_severe(self):
        self.lock()
        code, runner = self.run_unlock([], findings=[severe()])
        self.assertEqual(code, 1)
        self.assertTrue(self.state.exists())
        self.assertEqual(runner.calls, [])

    def test_unlocks_when_nothing_severe_remains(self):
        self.lock()
        self.request.write_text("", encoding="utf-8")
        low = advisories.Finding(package="django", installed="6.1.5", advisory="GHSA-low", aliases=(), score=4.0,
                                 vector="", confidentiality_high=False)
        code, runner = self.run_unlock([], findings=[low])
        self.assertEqual(code, 0)
        self.assertFalse(self.state.exists())
        self.assertFalse(self.request.exists())
        self.assertEqual(runner.calls[0], [server_common.SYSTEMCTL, "start", *self.layout.started_units])
        self.assertEqual(runner.calls[1], [server_common.LEG_MANAGE, "stage", "web", "security_lock_event", "released"])

    def test_a_false_alarm_is_accepted_by_name_and_recorded(self):
        self.lock()
        code, runner = self.run_unlock(["--accept-advisory", "GHSA-aaaa-bbbb-cccc"], findings=[severe()])
        self.assertEqual(code, 0)
        self.assertEqual(self.accepted.read_text(encoding="utf-8"), "GHSA-aaaa-bbbb-cccc\n")
        self.assertIn("accepted-advisories", runner.calls[1])

    def test_only_a_severe_advisory_of_now_can_be_accepted(self):
        self.lock()
        code, _runner = self.run_unlock(["--accept-advisory", "GHSA-other"], findings=[severe()])
        self.assertEqual(code, 2)
        self.assertFalse(self.accepted.exists())
        code, _runner = self.run_unlock(["--accept-advisory", "../x"], findings=[severe()])
        self.assertEqual(code, 2)

    def test_a_failed_check_refuses_unless_without_check(self):
        self.lock()

        def failing(packages):
            raise advisories.CheckError("The vulnerability database could not be reached.")

        code, _runner = self.run_unlock([], finder=failing)
        self.assertEqual(code, 2)
        self.assertTrue(self.state.exists())
        code, runner = self.run_unlock(["--without-check"], finder=failing)
        self.assertEqual(code, 0)
        self.assertIn("without-check", runner.calls[1])

    def test_a_start_failure_is_reported(self):
        self.lock()
        code, _runner = self.run_unlock([], runner=Runner(code=1))
        self.assertEqual(code, 1)


class ReviewFindingScriptTests(Paths):
    """Security review L-5: the services are stopped even when the state cannot be written; a folder at the flag path."""

    def test_services_are_stopped_when_the_state_cannot_be_written(self):
        runner = Runner()
        shutil.rmtree(self.layout.lock_directory)
        self.assertEqual(self.lock_execute(runner), 1)
        self.assertEqual(runner.calls[0], [server_common.SYSTEMCTL, "stop", *self.layout.stopped_units])

    def test_an_empty_folder_at_the_flag_path_is_removed(self):
        self.request.mkdir()
        self.assertEqual(self.lock_execute(Runner()), 0)
        self.assertFalse(self.request.exists())

    def test_a_folder_with_content_stays_and_unlock_refuses(self):
        self.request.mkdir()
        (self.request / "x").write_text("x", encoding="utf-8")
        self.lock_execute(Runner())
        self.assertTrue(self.request.exists())
        code = unlock.main([], self.layout, Runner(), lambda packages: [], {"django": "6.1.4"})
        self.assertEqual(code, 2)
        self.assertTrue(self.state.exists())

    def test_an_unexpected_check_error_is_not_the_severe_code(self):
        self.state.write_text("{}", encoding="utf-8")

        def broken(packages):
            raise TypeError("unexpected")

        code = unlock.main([], self.layout, Runner(), broken, {"django": "6.1.4"})
        self.assertEqual(code, 3)
        self.assertTrue(self.state.exists())

    def test_root_scripts_append_to_the_path(self):
        for name in ("lock_execute.py", "unlock.py", "server_common.py"):
            text = (SCRIPTS / name).read_text(encoding="utf-8")
            self.assertNotIn("sys.path.insert(0", text, name)


class OneInstanceOnlyTests(Paths):
    """D-147: locking or unlocking one instance never stops, locks or starts another."""

    def test_the_lock_of_one_instance_leaves_the_other_running_and_unlocked(self):
        self.request.write_text("", encoding="utf-8")
        runner = Runner()
        self.assertEqual(self.lock_execute(runner), 0)
        self.assertTrue(self.state.exists())
        self.assertEqual(runner.calls[0][2:], ["leg-platform-web@stage.socket"] + [f"{name}@stage.service" for name in (
            "leg-platform-web", "leg-platform-mail", "leg-platform-imports", "leg-platform-tasks")])
        self.assert_other_untouched(runner)

    def test_the_request_flag_of_the_other_instance_is_neither_read_nor_removed(self):
        self.other.request_flag.write_text("", encoding="utf-8")
        runner = Runner()
        self.lock_execute(runner)
        self.assertTrue(self.other.request_flag.exists())
        self.assertFalse(self.other.lock_state.exists())
        self.assertIn('"cause": "root"', self.state.read_text(encoding="utf-8"))

    def test_the_unlock_of_one_instance_leaves_the_lock_of_the_other(self):
        self.state.write_text("{}", encoding="utf-8")
        self.other.lock_state.write_text("{}", encoding="utf-8")
        runner = Runner()
        code = unlock.main([], self.layout, runner, lambda packages: [], {"django": "6.1.4"})
        self.assertEqual(code, 0)
        self.assertFalse(self.state.exists())
        self.assertTrue(self.other.lock_state.exists())
        for call in runner.calls:
            self.assertFalse(any("production" in str(word) for word in call), call)

    def test_an_accepted_advisory_is_written_for_this_instance_only(self):
        self.state.write_text("{}", encoding="utf-8")
        code = unlock.main(["--accept-advisory", "GHSA-aaaa-bbbb-cccc"], self.layout, Runner(),
                           lambda packages: [severe()], {"django": "6.1.4"})
        self.assertEqual(code, 0)
        self.assertTrue(self.accepted.exists())
        self.assertFalse(self.other.accepted_file.exists())

    @skipUnless(os.name == "posix", "POSIX file modes")
    def test_the_lock_state_and_the_accepted_list_are_not_readable_for_others(self):
        self.lock_execute(Runner())
        self.assertEqual(stat.S_IMODE(os.stat(self.state).st_mode), 0o640)
        unlock.write_accepted(self.accepted, {"GHSA-aaaa-bbbb-cccc"}, gid=os.getgid())
        info = os.stat(self.accepted)
        self.assertEqual(stat.S_IMODE(info.st_mode), 0o640)
        self.assertEqual(info.st_gid, os.getgid())


class InstanceArgumentTests(TestCase):
    """The instance a root tool acts on: a valid identifier, listed in the root-owned registry, and the instance whose
    checkout the tool belongs to (D-147)."""

    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.registry = self.folder / "instances"
        self.registry.write_text("# instances of this host\nstage\nproduction\n", encoding="ascii")

    def resolve(self, argv, app=None):
        try:
            layout = instance_layout.layout(argv[0]) if argv else None
        except instance_layout.InstanceError:
            layout = None
        app = app or (layout.app if layout else self.folder)
        with mock.patch.object(instance_layout, "read_registry",
                               lambda path, uid=0, check=True: instance_layout.parse_registry(
                                   self.registry.read_text(encoding="ascii"))):
            return server_common.instance_layout_for(argv, app=app, registry=self.registry)

    def test_a_registered_instance_of_this_checkout_is_accepted(self):
        layout = self.resolve(["stage"])
        self.assertEqual(layout.identifier, "stage")
        self.assertEqual(layout.stopped_units[0], "leg-platform-web@stage.socket")

    def test_wrong_identifiers_are_refused(self):
        for value in ("", "../etc", "stage/../production", "Stage", "stage-1", "stage_1", "1stage", "stage\n",
                      "a" * 13, "-stage", "stage production", "%i", "lock", "backup", "default"):
            with self.subTest(value=value), self.assertRaises(server_common.Refused):
                self.resolve([value])
        with self.assertRaises(server_common.Refused):
            self.resolve([])

    def test_an_instance_missing_from_the_registry_is_refused(self):
        with self.assertRaises(server_common.Refused):
            self.resolve(["test"])

    def test_the_tool_of_one_instance_never_acts_on_another(self):
        with self.assertRaises(server_common.Refused):
            self.resolve(["production"], app=instance_layout.layout("stage").app)

    def test_without_the_server_registry_everything_is_refused(self):
        # This machine has no root-owned /etc/leg-platform/instances (or not one that lists this name).
        with self.assertRaises(server_common.Refused):
            server_common.instance_layout_for(["stage"], app=instance_layout.layout("stage").app)
