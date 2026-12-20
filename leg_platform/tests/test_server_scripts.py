"""The root tools of the server (D-145, ``scripts/server/``): the lock executor and ``leg-unlock``. Run with temporary
paths and a recorded command runner: no command is executed, nothing is sent."""

import importlib.util
import shutil
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase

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
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.request = self.folder / "lock-request"
        self.state = self.folder / "locked"
        self.accepted = self.folder / "accepted-advisories"


class LockExecuteTests(Paths):
    def test_a_request_locks_stops_the_services_and_removes_the_flag(self):
        self.request.write_text("anything the application wrote", encoding="utf-8")
        runner = Runner()
        self.assertEqual(lock_execute.main([], runner, self.state, self.request), 0)
        self.assertTrue(self.state.exists())
        self.assertIn('"cause": "application request"', self.state.read_text(encoding="utf-8"))
        self.assertNotIn("anything", self.state.read_text(encoding="utf-8"))
        self.assertFalse(self.request.exists())
        self.assertEqual(runner.calls[0], [server_common.SYSTEMCTL, "stop", *server_common.STOPPED_UNITS])
        self.assertNotIn("mariadb.service", runner.calls[0])
        self.assertEqual(runner.calls[1], [server_common.LEG_MANAGE, "web", "security_lock_event", "executed"])

    def test_a_second_run_keeps_the_state_and_records_nothing_new(self):
        lock_execute.main([], Runner(), self.state, self.request)
        before = self.state.read_text(encoding="utf-8")
        runner = Runner()
        lock_execute.main([], runner, self.state, self.request)
        self.assertEqual(self.state.read_text(encoding="utf-8"), before)
        self.assertEqual(len(runner.calls), 1)

    def test_a_failed_stop_is_reported_and_the_lock_stays(self):
        self.assertEqual(lock_execute.main([], Runner(code=5), self.state, self.request), 1)
        self.assertTrue(self.state.exists())

    def test_the_units_never_include_the_database_or_the_web_server(self):
        units = set(server_common.STOPPED_UNITS) | set(server_common.STARTED_UNITS)
        self.assertFalse(any(name.startswith(("mariadb", "nginx", "leg-backup")) for name in units))


class UnlockTests(Paths):
    def run_unlock(self, argv, findings=(), runner=None, finder=None):
        runner = runner or Runner()
        code = unlock.main(argv, runner, finder or (lambda packages: list(findings)), {"django": "6.1.4"},
                           self.state, self.request, self.accepted)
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
        self.assertEqual(runner.calls[0], [server_common.SYSTEMCTL, "start", *server_common.STARTED_UNITS])
        self.assertEqual(runner.calls[1], [server_common.LEG_MANAGE, "web", "security_lock_event", "released"])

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
        broken_state = self.folder / "missing-folder" / "locked"
        self.assertEqual(lock_execute.main([], runner, broken_state, self.request), 1)
        self.assertEqual(runner.calls[0], [server_common.SYSTEMCTL, "stop", *server_common.STOPPED_UNITS])

    def test_an_empty_folder_at_the_flag_path_is_removed(self):
        self.request.mkdir()
        self.assertEqual(lock_execute.main([], Runner(), self.state, self.request), 0)
        self.assertFalse(self.request.exists())

    def test_a_folder_with_content_stays_and_unlock_refuses(self):
        self.request.mkdir()
        (self.request / "x").write_text("x", encoding="utf-8")
        lock_execute.main([], Runner(), self.state, self.request)
        self.assertTrue(self.request.exists())
        code = unlock.main([], Runner(), lambda packages: [], {"django": "6.1.4"}, self.state, self.request,
                           self.accepted)
        self.assertEqual(code, 2)
        self.assertTrue(self.state.exists())

    def test_an_unexpected_check_error_is_not_the_severe_code(self):
        self.state.write_text("{}", encoding="utf-8")

        def broken(packages):
            raise TypeError("unexpected")

        code = unlock.main([], Runner(), broken, {"django": "6.1.4"}, self.state, self.request, self.accepted)
        self.assertEqual(code, 3)
        self.assertTrue(self.state.exists())

    def test_root_scripts_append_to_the_path(self):
        for name in ("lock_execute.py", "unlock.py", "server_common.py"):
            text = (SCRIPTS / name).read_text(encoding="utf-8")
            self.assertNotIn("sys.path.insert(0", text, name)
