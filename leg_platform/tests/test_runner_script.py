"""The cross-platform test runner ``scripts/test.py`` (D-046, D-071).

Argument parsing (both spellings), the interpreter per platform, the hand-off to
``scripts/test_areas.py``, the dry run, the exit codes, the lock against a second run and the
process check. No database. The real run of this module is itself started by the runner, which
holds the real locks: every test here uses its own lock files and a fake process list.
"""

import errno
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.conf import settings
from django.test import SimpleTestCase

ROOT = Path(settings.BASE_DIR)
SCRIPT = ROOT / "scripts" / "test.py"
SPEC = importlib.util.spec_from_file_location("leg_test_runner", SCRIPT)
runner = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = runner
SPEC.loader.exec_module(runner)

SCOPED_PLAN = {
    "mode": "scoped", "areas": ["registration"], "fresh_db": False, "reasons": [],
    "labels": ["leg_platform.accounts.tests.test_registration", "leg_platform.tests.test_repository"],
    "checks": [["manage.py", "check", "--fail-level", "WARNING"]],
}
FULL_PLAN = {
    "mode": "full", "areas": [], "labels": [], "fresh_db": True, "checks": [],
    "reasons": ["core file: leg_platform/settings.py"],
}
NOTHING_PLAN = {
    "mode": "nothing", "areas": [], "labels": [], "fresh_db": False, "checks": [],
    "reasons": ["no changed files"],
}


def call_main(*argv):
    """Run ``main`` and return ``(exit code, standard output, standard error)``."""
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            code = runner.main(list(argv))
        except SystemExit as error:
            code = error.code
    return code, out.getvalue(), err.getvalue()


class RunnerTestCase(SimpleTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.python = self.directory / "python"
        self.python.write_text("", encoding="utf-8")
        self.locks = [self.directory / "machine.lock", self.directory / "repository.lock"]
        for target, value in (
            ("resolve_interpreter", lambda: self.python),
            ("lock_paths", lambda: list(self.locks)),
            ("find_test_processes", lambda: ([], 0)),
        ):
            patcher = patch.object(runner, target, side_effect=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def plan(self, value):
        return patch.object(runner, "make_plan", return_value=value)

    def runs(self, *codes):
        """Replace the start of a Python process; each call returns the next exit code."""
        return patch.object(runner, "_run", side_effect=list(codes))


class ArgumentTests(SimpleTestCase):
    def test_powershell_and_conventional_spellings_are_equal(self):
        for argv in (
            ["-Changed", "-DryRun", "-KeepDb", "-Timing"],
            ["--changed", "--dry-run", "--keep-db", "--timing"],
            ["-changed", "-dryrun", "--keepdb", "-TIMING"],
        ):
            with self.subTest(argv=argv):
                arguments = runner.parse_arguments(argv)
                self.assertTrue(arguments.changed)
                self.assertTrue(arguments.dry_run)
                self.assertTrue(arguments.keep_db)
                self.assertTrue(arguments.timing)

    def test_areas_are_comma_separated_and_repeatable(self):
        for argv in (
            ["-Area", "registration,mail", "-Area", "login"],
            ["--area", "registration, mail", "--area=login"],
            ["-Area:registration,mail", "-area", "login"],
        ):
            with self.subTest(argv=argv):
                self.assertEqual(
                    runner.parse_arguments(argv).area_names, ["registration", "mail", "login"]
                )

    def test_numbers_and_the_revision(self):
        arguments = runner.parse_arguments(
            ["-Since", "HEAD~3", "-Parallel", "2", "-Durations", "50", "-Full", "-List"]
        )
        self.assertEqual(arguments.since, "HEAD~3")
        self.assertEqual((arguments.parallel, arguments.durations), (2, 50))
        self.assertTrue(arguments.full)
        self.assertTrue(arguments.list)
        defaults = runner.parse_arguments([])
        self.assertEqual((defaults.parallel, defaults.durations, defaults.area_names), (0, 0, []))

    def test_a_value_starting_with_a_dash_stays_a_value(self):
        # It reaches test_areas.verified_revision, which refuses it (exit code 1, not an option).
        self.assertEqual(runner.parse_arguments(["-Since", "--output=x"]).since, "--output=x")
        self.assertEqual(runner.normalize_arguments(["-Since", "-Full"]), ["--since=-Full"])

    def test_wrong_usage_is_exit_code_2(self):
        for argv in (
            ["-Bogus"], ["-Parallel", "x"], ["-Durations"], ["--chan"], ["positional"],
        ):
            with self.subTest(argv=argv):
                with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as context:
                    runner.parse_arguments(argv)
                self.assertEqual(context.exception.code, 2)


class InterpreterTests(SimpleTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def make(self, *parts):
        path = self.root.joinpath(*parts)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("", encoding="utf-8")
        return path

    def test_the_venv_interpreter_per_platform(self):
        windows = self.make(".venv", "Scripts", "python.exe")
        posix = self.make(".venv", "bin", "python")
        self.assertEqual(runner.resolve_interpreter(self.root, windows=True, environ={}), windows)
        self.assertEqual(runner.resolve_interpreter(self.root, windows=False, environ={}), posix)

    def test_a_missing_venv_is_exit_code_2_with_the_documented_message(self):
        for windows, shown in ((True, r".venv\Scripts\python.exe"), (False, ".venv/bin/python")):
            with self.subTest(windows=windows):
                err = io.StringIO()
                with redirect_stderr(err), self.assertRaises(SystemExit) as context:
                    runner.resolve_interpreter(self.root, windows=windows, environ={})
                self.assertEqual(context.exception.code, 2)
                self.assertIn(f"The virtual environment is missing: {shown}", err.getvalue())
                self.assertIn("LEG_TEST_PYTHON", err.getvalue())

    def test_the_override_wins_and_must_exist(self):
        self.make(".venv", "bin", "python")
        other = self.make("venv", "bin", "python")
        environ = {"LEG_TEST_PYTHON": str(other)}
        self.assertEqual(runner.resolve_interpreter(self.root, windows=False, environ=environ), other)
        missing = {"LEG_TEST_PYTHON": str(self.root / "nowhere" / "python")}
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as context:
            runner.resolve_interpreter(self.root, windows=False, environ=missing)
        self.assertEqual(context.exception.code, 2)

    def test_a_relative_override_is_made_absolute_and_a_bare_name_is_refused(self):
        other = self.make("venv", "bin", "python")
        previous = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, previous)
        found = runner.resolve_interpreter(
            ROOT, windows=False, environ={"LEG_TEST_PYTHON": os.path.join("venv", "bin", "python")}
        )
        self.assertTrue(found.is_absolute())
        self.assertTrue(found.samefile(other))
        for bare in ("python3", "python"):
            with self.subTest(bare=bare):
                with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as context:
                    runner.resolve_interpreter(ROOT, windows=False, environ={"LEG_TEST_PYTHON": bare})
                self.assertEqual(context.exception.code, 2)

    def test_the_link_of_a_virtual_environment_is_kept(self):
        # The "python" of a venv is a link to the base interpreter; only the link starts the venv.
        if os.name == "nt":
            self.skipTest("POSIX link.")
        base = self.make("base", "python3")
        link = self.root / "env" / "bin" / "python"
        link.parent.mkdir(parents=True)
        link.symlink_to(base)
        found = runner.resolve_interpreter(ROOT, windows=False, environ={"LEG_TEST_PYTHON": str(link)})
        self.assertEqual(found, link)

    def test_main_checks_the_interpreter_before_anything_else(self):
        real = runner.resolve_interpreter
        missing = patch.object(
            runner, "resolve_interpreter", side_effect=lambda: real(self.root, environ={})
        )
        with missing, patch.object(runner, "make_plan") as plan:
            code, _, err = call_main("-Changed")
        self.assertEqual(code, 2)
        self.assertIn("The virtual environment is missing", err)
        plan.assert_not_called()


class PlanHandOffTests(RunnerTestCase):
    def test_the_options_reach_test_areas(self):
        with patch.object(runner.test_areas, "changed_files", return_value=["docs/STARTUP.md"]) as changed:
            with patch.object(runner.test_areas, "plan", return_value=NOTHING_PLAN) as plan:
                code, out, _ = call_main("-Changed", "-Since", "HEAD~3", "-Area", "login,mail")
        self.assertEqual(code, 0)
        self.assertIn("No changed files: nothing to run.", out)
        changed.assert_called_once_with("HEAD~3")
        plan.assert_called_once_with(
            files=["docs/STARTUP.md"], area_names=["login", "mail"], full=False
        )

    def test_without_changed_or_since_no_git_is_asked(self):
        with patch.object(runner.test_areas, "changed_files") as changed:
            code, out, _ = call_main("-Area", "docs", "-DryRun")
        changed.assert_not_called()
        self.assertEqual(code, 0)
        self.assertIn("Areas: docs", out)
        self.assertIn("manage.py test leg_platform.tests.test_repository --settings", out)

    def test_a_refusal_of_test_areas_is_exit_code_1(self):
        code, _, err = call_main("-Area", "does-not-exist")
        self.assertEqual(code, 1)
        self.assertIn("Unknown area 'does-not-exist'", err)

    def test_list_prints_the_areas_of_test_areas(self):
        code, out, _ = call_main("-List")
        self.assertEqual(code, 0)
        self.assertIn("Core files (the full suite runs):", out)
        self.assertIn("testing", out)

    def test_no_selection_is_exit_code_2(self):
        with patch.object(runner, "make_plan") as plan:
            code, _, err = call_main("-DryRun")
        self.assertEqual(code, 2)
        self.assertIn("Give -Area", err)
        plan.assert_not_called()


class DryRunTests(RunnerTestCase):
    def test_a_scoped_dry_run_prints_the_plan_and_the_commands(self):
        with self.plan(SCOPED_PLAN), self.runs() as run:
            code, out, _ = call_main("-Changed", "-DryRun", "-Timing", "-Durations", "5", "-Parallel", "2")
        self.assertEqual(code, 0)
        run.assert_not_called()
        self.assertEqual(
            out.splitlines(),
            [
                "Mode: scoped",
                "Areas: registration",
                "Labels: leg_platform.accounts.tests.test_registration leg_platform.tests.test_repository",
                "python -W error::DeprecationWarning -W error::PendingDeprecationWarning manage.py "
                "test leg_platform.accounts.tests.test_registration leg_platform.tests.test_repository "
                "--settings=leg_platform.test_settings --noinput --parallel 2 --durations 5 --timing",
                "python manage.py check --fail-level WARNING",
            ],
        )

    def test_a_full_dry_run_names_the_reasons_and_no_labels(self):
        with self.plan(FULL_PLAN):
            code, out, _ = call_main("-Changed", "-DryRun")
        self.assertEqual(code, 0)
        self.assertIn("Mode: full\n  reason: core file: leg_platform/settings.py\n", out)
        self.assertIn(
            "manage.py test --settings=leg_platform.test_settings --noinput\n", out
        )

    def test_keep_db_is_ignored_when_the_plan_needs_a_fresh_database(self):
        with self.plan(FULL_PLAN):
            _, out, err = call_main("-Full", "-KeepDb", "-DryRun")
        self.assertIn("-KeepDb ignored", err)
        self.assertNotIn("--keepdb", out)
        with self.plan(SCOPED_PLAN):
            _, out, err = call_main("-Changed", "-KeepDb", "-DryRun")
        self.assertEqual(err, "")
        self.assertIn("--noinput --keepdb", out)

    def test_a_changed_test_module_only(self):
        plan = dict(SCOPED_PLAN, areas=[], checks=[])
        with self.plan(plan):
            _, out, _ = call_main("-Changed", "-DryRun")
        self.assertIn("Areas: (changed test modules only)", out)


class ExitCodeTests(RunnerTestCase):
    def test_the_exit_code_of_the_tests_is_passed_through(self):
        for codes, expected in (((0, 0), 0), ((1, 0), 1), ((0, 1), 1), ((1, 4), 4)):
            with self.subTest(codes=codes):
                with self.plan(SCOPED_PLAN), self.runs(*codes) as run:
                    code, out, _ = call_main("-Changed")
                self.assertEqual(code, expected)
                self.assertEqual(run.call_count, 2)
                self.assertEqual(run.call_args_list[0].args[0], self.python)
                self.assertEqual(run.call_args_list[1].args[1], SCOPED_PLAN["checks"][0])
                self.assertIn(f"exit code {expected}", out)

    def test_the_full_suite_runs_no_checks(self):
        with self.plan(FULL_PLAN), self.runs(0) as run:
            code, _, _ = call_main("-Full")
        self.assertEqual(code, 0)
        run.assert_called_once()

    def test_a_visible_test_process_is_exit_code_3_and_nothing_runs(self):
        with patch.object(runner, "find_test_processes", return_value=([4242], 0)):
            with self.plan(SCOPED_PLAN), self.runs() as run:
                code, _, err = call_main("-Changed")
        self.assertEqual(code, 3)
        self.assertIn("Another test run is active (process 4242)", err)
        run.assert_not_called()

    def test_a_signal_is_reported_like_the_shell(self):
        self.assertEqual(runner._exit_code(-15), 143)
        self.assertEqual(runner._exit_code(1), 1)


class LockTests(RunnerTestCase):
    def test_a_second_holder_is_refused_and_the_lock_is_released_afterwards(self):
        with runner.held_locks(self.locks):
            for path in self.locks:
                with self.subTest(path=path.name):
                    with self.assertRaises(runner.RunRefused) as context:
                        with runner.held_locks([path]):
                            pass
                    self.assertIn("Another test run of this script is active", str(context.exception))
        with runner.held_locks(self.locks):
            pass  # Released at the end of the first block.

    def test_a_lock_held_by_another_process_refuses_the_run_with_exit_code_3(self):
        holder = subprocess.Popen(
            [
                sys.executable, "-c",
                "import importlib.util, sys\n"
                "spec = importlib.util.spec_from_file_location('holder', sys.argv[1])\n"
                "module = importlib.util.module_from_spec(spec); sys.modules['holder'] = module\n"
                "spec.loader.exec_module(module)\n"
                "with module.held_locks([sys.argv[2]]):\n"
                "    print('held', flush=True); sys.stdin.readline()\n",
                str(SCRIPT), str(self.locks[1]),
            ],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        )
        self.addCleanup(holder.wait, 30)
        self.addCleanup(holder.stdin.close)
        self.assertEqual(holder.stdout.readline().strip(), "held")
        with self.plan(SCOPED_PLAN), self.runs() as run:
            code, _, err = call_main("-Changed")
        self.assertEqual(code, 3)
        self.assertIn("Another test run of this script is active", err)
        run.assert_not_called()
        holder.stdin.write("\n")
        holder.stdin.flush()
        self.assertEqual(holder.wait(30), 0)
        with self.plan(SCOPED_PLAN), self.runs(0, 0) as run:
            self.assertEqual(call_main("-Changed")[0], 0)  # The ended holder released it.

    def test_a_lock_that_cannot_be_opened_is_exit_code_3(self):
        self.locks[:] = [self.directory / "missing-folder" / "x.lock"]
        with self.plan(SCOPED_PLAN), self.runs() as run:
            code, _, err = call_main("-Changed")
        self.assertEqual(code, 3)
        self.assertIn("The test lock could not be taken", err)
        run.assert_not_called()

    def test_another_lock_error_refuses_the_run_as_not_taken(self):
        if os.name == "nt":
            self.skipTest("POSIX lock.")
        import fcntl

        with patch.object(fcntl, "flock", side_effect=OSError(errno.ENOLCK, "no locks")):
            with self.assertRaises(runner.RunRefused) as context:
                with runner.held_locks(self.locks):
                    pass
        self.assertIn("could not be taken", str(context.exception))

    def test_the_windows_lock_with_a_fake_msvcrt(self):
        calls = []

        def locking(descriptor, mode, size):
            calls.append((mode, size))
            if mode == "nonblocking" and outcome:
                raise outcome.pop(0)

        fake = SimpleNamespace(LK_NBLCK="nonblocking", LK_UNLCK="unlock", locking=locking)
        descriptor = os.open(self.locks[0], os.O_RDWR | os.O_CREAT)
        self.addCleanup(os.close, descriptor)
        with patch.dict(sys.modules, {"msvcrt": fake}):
            outcome = []
            self.assertTrue(runner._try_lock(descriptor, windows=True))
            runner._unlock(descriptor, windows=True)
            outcome = [OSError(errno.EACCES, "locked")]
            self.assertFalse(runner._try_lock(descriptor, windows=True))
            outcome = [OSError(errno.EBADF, "bad")]
            with self.assertRaises(OSError):
                runner._try_lock(descriptor, windows=True)
        self.assertEqual(calls[:2], [("nonblocking", 1), ("unlock", 1)])

    def refused_without_hanging(self, paths):
        """Take the locks in a thread: a hang fails the test instead of the run."""
        outcome = []

        def take():
            try:
                with runner.held_locks(paths):
                    outcome.append("taken")
            except runner.RunRefused as refused:
                outcome.append(str(refused))

        thread = threading.Thread(target=take, daemon=True)
        thread.start()
        thread.join(10)
        self.assertFalse(thread.is_alive(), "the lock blocked")
        self.assertEqual(len(outcome), 1)
        self.assertIn("could not be taken", outcome[0])

    def test_a_planted_fifo_is_refused_without_hanging(self):
        if not hasattr(os, "mkfifo"):
            self.skipTest("No FIFO on this system.")
        os.mkfifo(self.locks[0])
        self.refused_without_hanging([self.locks[0]])
        with patch.object(runner.os, "open", side_effect=self.read_only_open()):
            self.refused_without_hanging([self.locks[0]])  # Also through the read-only fallback.

    def test_a_directory_and_a_second_link_are_refused(self):
        self.locks[0].mkdir()
        self.refused_without_hanging([self.locks[0]])
        self.locks[1].write_text("", encoding="utf-8")
        os.link(self.locks[1], self.directory / "second-name")
        self.refused_without_hanging([self.locks[1]])

    def test_a_symbolic_link_is_refused_with_exit_code_3(self):
        if os.name == "nt":
            self.skipTest("POSIX link.")
        target = self.directory / "target"
        target.write_text("", encoding="utf-8")
        self.locks[0].symlink_to(target)
        with self.plan(SCOPED_PLAN), self.runs() as run:
            code, _, err = call_main("-Changed")
        self.assertEqual(code, 3)
        self.assertIn("could not be taken (OSError", err)  # ELOOP from O_NOFOLLOW.
        run.assert_not_called()

    def read_only_open(self):
        """``os.open`` as for a lock file of another user: read-write is refused."""
        real = os.open

        def fake(path, flags, *mode):
            if flags & os.O_RDWR:
                raise PermissionError(errno.EACCES, "owned by another user", str(path))
            return real(path, flags, *mode)

        return fake

    def test_the_read_only_fallback_still_excludes_a_second_holder(self):
        self.locks[0].write_text("", encoding="utf-8")
        with patch.object(runner.os, "open", side_effect=self.read_only_open()):
            with runner.held_locks([self.locks[0]]):
                with self.assertRaises(runner.RunRefused) as context:
                    with runner.held_locks([self.locks[0]]):
                        pass
        self.assertIn("Another test run of this script is active", str(context.exception))

    def test_unreadable_windows_command_lines_are_warned_about_in_the_guard(self):
        err = io.StringIO()
        with patch.object(runner, "find_test_processes", return_value=([], 2)), redirect_stderr(err):
            with runner.exclusive_run():
                pass
        self.assertIn("2 python process(es) have no readable command line", err.getvalue())

    def test_the_machine_lock_and_the_repository_lock(self):
        # setUp replaced ``lock_paths`` of the loaded module: a fresh copy has the real one.
        module = importlib.util.module_from_spec(SPEC)
        SPEC.loader.exec_module(module)
        with patch.object(module, "git_common_directory", return_value=Path("/repo/.git")):
            self.assertEqual(
                module.lock_paths(windows=False),
                [Path("/tmp/leg-platform-test-run.lock"), Path("/repo/.git/leg-platform-test-run.lock")],
            )
            self.assertEqual(
                module.lock_paths(windows=True)[0],
                Path(tempfile.gettempdir()) / "leg-platform-test-run.lock",
            )
        with patch.object(module, "git_common_directory", return_value=None):
            self.assertEqual(module.lock_paths(windows=False), [Path("/tmp/leg-platform-test-run.lock")])

    def test_the_git_directory_is_the_common_one_of_the_clone(self):
        directory = runner.git_common_directory(ROOT)
        if directory is None:
            self.skipTest("Git is not available.")
        # The Git directory itself is never part of the tracked tree.
        self.assertTrue((directory / "HEAD").is_file())
        self.assertTrue(directory.is_absolute())


def completed(stdout, returncode=0):
    return SimpleNamespace(stdout=stdout.encode("utf-8"), returncode=returncode)


class ProcessCheckTests(SimpleTestCase):
    def find(self, windows, result=None, error=None):
        def run(command, **options):
            self.command = command
            if error is not None:
                raise error
            return result

        err = io.StringIO()
        with redirect_stderr(err):
            found = runner.find_test_processes(windows=windows, run=run)
        return found, err.getvalue()

    def test_posix_uses_ps_and_matches_manage_py_test(self):
        base = os.getpid() + 100000  # Never the id of this process (which is excluded).
        table = (
            "    1 /sbin/init\n"
            f"  {base} /venv/bin/python -W error::DeprecationWarning manage.py test --settings=x\n"
            f"  {base + 1} /venv/bin/python manage.py testserver\n"
            f"  {base + 2} python \"/x y/manage.py\" test a.b\n"
            f"  {base + 3} python manage.py runserver\n"
            f" {os.getpid()} python manage.py test (this process)\n"
        )
        (active, unreadable), err = self.find(False, completed(table))
        self.assertEqual(self.command, ["ps", "-ww", "-A", "-o", "pid=", "-o", "args="])
        self.assertEqual((active, unreadable, err), ([base, base + 2], 0, ""))

    def test_windows_reads_win32_process_and_counts_unreadable_command_lines(self):
        base = os.getpid() + 100000
        rows = [
            {"ProcessId": base, "CommandLine": 'C:\\r\\.venv\\Scripts\\python.exe "C:\\r\\manage.py" test x'},
            {"ProcessId": base + 1, "CommandLine": None},
            {"ProcessId": base + 2, "CommandLine": "python.exe scripts\\test.py -Changed"},
        ]
        (active, unreadable), _ = self.find(True, completed(json.dumps(rows)))
        self.assertEqual(self.command[0], "powershell.exe")
        self.assertIn("Win32_Process", self.command[-1])
        self.assertEqual((active, unreadable), ([base], 1))

    def test_windows_with_one_or_no_process(self):
        pid = os.getpid() + 100000
        one = json.dumps({"ProcessId": pid, "CommandLine": "python manage.py test"})
        self.assertEqual(self.find(True, completed(one))[0], ([pid], 0))
        self.assertEqual(self.find(True, completed(""))[0], ([], 0))

    def test_an_unreadable_list_warns_and_the_lock_alone_protects(self):
        for windows, kwargs in (
            (False, {"error": FileNotFoundError("ps")}),
            (False, {"result": completed("", 1)}),
            (True, {"error": FileNotFoundError("powershell.exe")}),
            (True, {"result": completed("not json")}),
            (True, {"result": completed('[1, "text"]')}),
            (True, {"result": completed('[{"ProcessId": 1, "CommandLine": 5}]')}),
        ):
            with self.subTest(windows=windows, kwargs=kwargs):
                found, err = self.find(windows, **kwargs)
                self.assertEqual(found, (None, 0))
                self.assertIn("process list could not be read", err)


class WrapperTests(SimpleTestCase):
    """``scripts/test.ps1`` is only a wrapper (PowerShell is not needed to read it)."""

    def test_the_wrapper_passes_every_option_and_the_exit_code(self):
        text = (ROOT / "scripts" / "test.ps1").read_text(encoding="utf-8")
        for option in (
            "--area=", "--changed", "--since=", "--list", "--full", "--keep-db", "--parallel=",
            "--durations=", "--timing", "--dry-run",
        ):
            with self.subTest(option=option):
                self.assertIn(f"'{option}'", text)
        self.assertIn("'test.py'", text)
        self.assertIn("exit $LASTEXITCODE", text)
        self.assertIn("LEG_TEST_PYTHON", text)
        self.assertIn("IsPathRooted", text)  # A bare name is never looked up on PATH.
        self.assertNotIn("Mutex", text)


class BrowserFixtureGuardTests(RunnerTestCase):
    """``scripts/local/d106_browser_fixture.py`` refuses to start while a test run may be active.

    The fixture drops and recreates ``test_leg_platform``, so no test here may start it: ``main`` is
    replaced by a stand-in that fails the test when called, and the locks are the test's own files.
    """

    def setUp(self):
        self.real_find = runner.find_test_processes  # Before RunnerTestCase replaces it.
        super().setUp()
        spec = importlib.util.spec_from_file_location(
            "leg_browser_fixture", ROOT / "scripts" / "local" / "d106_browser_fixture.py"
        )
        self.fixture = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.fixture)
        patcher = patch.object(self.fixture, "main", side_effect=AssertionError("the fixture was started"))
        self.main = patcher.start()
        self.addCleanup(patcher.stop)

    def run_fixture(self):
        err = io.StringIO()
        with redirect_stderr(err):
            code = self.fixture.run(runner)
        self.main.assert_not_called()
        return code, err.getvalue()

    def test_an_unreadable_process_list_refuses_with_exit_code_3(self):
        # Fail closed: without the process list a test run started by hand cannot be ruled out.
        for windows in (False, True):
            with self.subTest(windows=windows):
                with (
                    patch.object(runner, "_posix_processes", return_value=None),
                    patch.object(runner, "_windows_processes", return_value=None),
                    patch.object(runner, "find_test_processes", side_effect=lambda: self.real_find(windows=windows)),
                ):
                    code, err = self.run_fixture()
                self.assertEqual(code, 3, err)
                self.assertIn("process list could not be read", err)
                self.assertIn("No fixture was started.", err)

    def test_a_visible_test_process_refuses_with_exit_code_3(self):
        with patch.object(runner, "find_test_processes", return_value=([4242], 0)):
            code, err = self.run_fixture()
        self.assertEqual(code, 3, err)
        self.assertIn("Another test run is active (process 4242)", err)

    def test_a_held_lock_refuses_with_exit_code_3(self):
        with runner.held_locks(self.locks[:1]):
            code, err = self.run_fixture()
        self.assertEqual(code, 3, err)
        self.assertIn("Another test run of this script is active", err)

    def test_the_runner_itself_only_warns_when_the_process_list_is_unreadable(self):
        # The locks alone protect a normal test run; only the fixture fails closed.
        with patch.object(runner, "find_test_processes", return_value=(None, 0)):
            with runner.exclusive_run():
                pass
            with self.assertRaises(runner.RunRefused):
                with runner.exclusive_run(require_process_list=True):
                    pass
