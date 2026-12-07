"""Run only the tests of the area that a change touches (docs/STARTUP.md, section 13; D-071).

Cross-platform runner (Windows, macOS, Linux); ``scripts/test.ps1`` is a thin Windows wrapper
around it. The areas (source paths -> test labels) are defined in ``scripts/test_areas.py``; this
script resolves them, then runs ``manage.py test`` with the same settings as CI:
``leg_platform.test_settings``, ``--noinput``, deprecation warnings as errors.

Interpreter of the tests: ``.venv/Scripts/python.exe`` (Windows) or ``.venv/bin/python``
(elsewhere) in the repository root. If the environment variable ``LEG_TEST_PYTHON`` is set, it
names the interpreter instead, for a setup without ``.venv`` (for example a container with its
environment in ``/venv``). The script itself needs only the standard library.

The full suite runs only with ``-Full``, or when a changed file is a core file or is not mapped
to any area (the safe default). A full local run belongs to the team lead, at most once per
commit block, before a deployment gate, and in CI.

One test run at a time against the MariaDB server (D-046): two runs drop each other's test
database. The script holds two OS file locks for the whole run and refuses to start while
another run holds one of them: a machine lock (``/tmp`` on macOS and Linux, the temporary folder
of the user on Windows) and a repository lock in the Git directory (shared by all worktrees of
the clone and by every container that mounts it). It also refuses while a ``manage.py test``
process is visible (a run started by hand). Limits (D-072): a run on another machine or in a
container that does not share the repository, a run started by hand with another command line,
and the processes of another user that cannot be read are not detected. A crashed run releases
its locks, because the operating system releases them when the process ends.

Exit codes: 0 all tests and checks passed; 1 a test or a check failed (the exit code of the
Django test runner is passed through, so is any other non-zero code); 2 wrong usage or missing
virtual environment; 3 another test run is active (lock held or process found). Nothing runs in
the cases 2 and 3.

Options (the PowerShell spellings of ``scripts/test.ps1`` work as well, in any letter case):

  -Area / --area NAME[,NAME]   one or more areas (repeatable); see -List
  -Changed / --changed         map the changed files (git status: working tree, staged, untracked)
  -Since / --since REV         additionally map the files changed since a revision
  -List / --list               print the areas and exit
  -Full / --full               run the whole suite (always with a fresh test database)
  -KeepDb / --keep-db          pass --keepdb (ignored, with a warning, when the plan needs a
                               fresh database: migration areas and the full suite)
  -Parallel / --parallel N     pass --parallel N (does not work with this project:
                               docs/STARTUP.md, section 13)
  -Durations / --durations N   pass --durations N (the N slowest tests)
  -Timing / --timing           pass --timing (database set-up and total time)
  -DryRun / --dry-run          print the plan and the commands, run nothing

Examples: ``python scripts/test.py -Changed``; ``python scripts/test.py --area registration,mail
--timing``; ``python scripts/test.py -Full -Durations 50``.
"""

from __future__ import annotations

import argparse
import errno
import importlib.util
import json
import os
import re
import signal
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
ROOT = SCRIPTS.parent

INTERPRETER_VARIABLE = "LEG_TEST_PYTHON"
LOCK_NAME = "leg-platform-test-run.lock"

EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_BUSY = 3

# The error numbers of a lock that another process holds.
BUSY_ERRORS = {errno.EACCES, errno.EAGAIN, getattr(errno, "EWOULDBLOCK", errno.EAGAIN)}

# A ``manage.py test`` process, also with a quoted path (``"...\\manage.py" test``).
TEST_PROCESS = re.compile(r'manage\.py"?\s+test\b')

# Option name (lower case, without "-" and "_") -> canonical spelling and whether it takes a value.
OPTIONS = {
    "area": ("--area", True),
    "changed": ("--changed", False),
    "since": ("--since", True),
    "list": ("--list", False),
    "full": ("--full", False),
    "keepdb": ("--keep-db", False),
    "parallel": ("--parallel", True),
    "durations": ("--durations", True),
    "timing": ("--timing", False),
    "dryrun": ("--dry-run", False),
    "help": ("--help", False),
    "h": ("--help", False),
}
OPTION_TOKEN = re.compile(r"-{1,2}([A-Za-z][A-Za-z_-]*)(?:[=:](.*))?", re.DOTALL)


def _load_test_areas():
    """Load ``scripts/test_areas.py`` (the one mapping of D-071) without changing ``sys.path``."""
    spec = importlib.util.spec_from_file_location(
        "leg_platform_runner_test_areas", SCRIPTS / "test_areas.py"
    )
    module = importlib.util.module_from_spec(spec)
    # Registered before the execution: dataclasses look their module up in sys.modules.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


test_areas = _load_test_areas()


def _on_windows(windows=None):
    """The platform switch; tests pass True or False to check both paths on any system."""
    return os.name == "nt" if windows is None else windows


class RunRefused(Exception):
    """Another test run is active, or the lock could not be taken (exit code 3)."""


# --- Arguments -------------------------------------------------------------------------------


def normalize_arguments(argv):
    """Translate the PowerShell spellings (``-Changed``, ``-Area:x``) to the canonical options.

    Only a token in the place of an option is translated; the value of an option that takes one
    is passed on unchanged, even if it starts with "-" (``--since`` refuses it later).
    """
    result = []
    tokens = list(argv)
    index = 0
    while index < len(tokens):
        token = tokens[index]
        index += 1
        match = OPTION_TOKEN.fullmatch(token)
        key = match.group(1).lower().replace("-", "").replace("_", "") if match else None
        if key not in OPTIONS:
            result.append(token)  # argparse reports it (exit code 2).
            continue
        canonical, takes_value = OPTIONS[key]
        if match.group(2) is not None:
            result.append(f"{canonical}={match.group(2)}")
        elif takes_value and index < len(tokens):
            # Bound with "=": a value such as "-x" stays a value and is not read as an option.
            result.append(f"{canonical}={tokens[index]}")
            index += 1
        else:
            result.append(canonical)  # A missing value: argparse reports it (exit code 2).
    return result


def build_parser():
    parser = argparse.ArgumentParser(
        prog="scripts/test.py",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    parser.add_argument("--area", action="append", default=[], help="area name(s), comma separated")
    parser.add_argument("--changed", action="store_true", help="map the changed files")
    parser.add_argument("--since", help="also map the files changed since this revision")
    parser.add_argument("--list", action="store_true", help="print the areas and exit")
    parser.add_argument("--full", action="store_true", help="run the whole suite")
    parser.add_argument("--keep-db", action="store_true", help="pass --keepdb (local opt-in)")
    parser.add_argument("--parallel", type=int, default=0, help="pass --parallel N")
    parser.add_argument("--durations", type=int, default=0, help="pass --durations N")
    parser.add_argument("--timing", action="store_true", help="pass --timing")
    parser.add_argument("--dry-run", action="store_true", help="print the plan, run nothing")
    return parser


def parse_arguments(argv):
    """Return the parsed options; wrong usage exits with code 2 (argparse)."""
    arguments = build_parser().parse_args(normalize_arguments(argv))
    arguments.area_names = [
        name.strip() for value in arguments.area for name in value.split(",") if name.strip()
    ]
    return arguments


# --- Interpreter -----------------------------------------------------------------------------


def venv_python(root=ROOT, windows=None):
    """The interpreter of the virtual environment in the repository root."""
    windows = _on_windows(windows)
    if windows:
        return root / ".venv" / "Scripts" / "python.exe"
    return root / ".venv" / "bin" / "python"


def resolve_interpreter(root=ROOT, windows=None, environ=None):
    """Return the interpreter of the tests, or raise ``SystemExit`` with exit code 2."""
    environ = os.environ if environ is None else environ
    windows = _on_windows(windows)
    override = environ.get(INTERPRETER_VARIABLE, "").strip()
    if override:
        # Made absolute here, because the tests run with the repository root as working folder:
        # a relative path must mean the same file, and a bare name is never looked up on PATH.
        # Links are kept: the "python" of a virtual environment is a link to the base
        # interpreter, and only the link starts the environment.
        path = Path(os.path.abspath(Path(override).expanduser()))
        if not path.is_file():
            _fail(
                f"{INTERPRETER_VARIABLE} does not name an interpreter: {override} "
                "(docs/STARTUP.md, section 13).",
                EXIT_USAGE,
            )
        return path
    path = venv_python(root, windows)
    if not path.is_file():
        shown = r".venv\Scripts\python.exe" if windows else ".venv/bin/python"
        _fail(
            f"The virtual environment is missing: {shown} (docs/STARTUP.md, section 3). "
            f"Without .venv set {INTERPRETER_VARIABLE} to the interpreter of the project "
            "environment (docs/STARTUP.md, section 13).",
            EXIT_USAGE,
        )
    return path


# --- Plan and commands -----------------------------------------------------------------------


def make_plan(arguments):
    """Resolve the areas with ``scripts/test_areas.py`` (a failure there is exit code 1)."""
    files = []
    if arguments.changed or arguments.since:
        files = test_areas.changed_files(arguments.since)
    return test_areas.plan(files=files, area_names=arguments.area_names, full=arguments.full)


def test_command(plan, arguments, keep_db):
    """The arguments of the interpreter for ``manage.py test`` (as in CI)."""
    command = [
        "-W", "error::DeprecationWarning", "-W", "error::PendingDeprecationWarning",
        "manage.py", "test",
    ]
    if plan["mode"] == test_areas.SCOPED:
        command += list(plan["labels"])
    command += ["--settings=leg_platform.test_settings", "--noinput"]
    if keep_db:
        command.append("--keepdb")
    if arguments.parallel > 0:
        command += ["--parallel", str(arguments.parallel)]
    if arguments.durations > 0:
        command += ["--durations", str(arguments.durations)]
    if arguments.timing:
        command.append("--timing")
    return command


def print_plan(plan):
    print(f"Mode: {plan['mode']}")
    if plan["mode"] == test_areas.FULL:
        for reason in plan["reasons"]:
            print(f"  reason: {reason}")
    else:
        areas = ", ".join(plan["areas"]) if plan["areas"] else "(changed test modules only)"
        print(f"Areas: {areas}")
        print(f"Labels: {' '.join(plan['labels'])}")


# --- Lock and process check (D-046) ----------------------------------------------------------


def git_common_directory(root=ROOT):
    """The Git directory shared by all worktrees of the clone, or None (with a warning)."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--git-common-dir"],
            cwd=root, capture_output=True, check=False, timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        result = None
    if result is None or result.returncode != 0:
        _warn("The Git directory was not found: only the machine lock is held (D-046).")
        return None
    directory = Path(result.stdout.decode("utf-8", "replace").strip())
    return directory if directory.is_absolute() else (root / directory).resolve()


def lock_paths(root=ROOT, windows=None):
    """The lock files: the machine lock first, then the repository lock."""
    windows = _on_windows(windows)
    # macOS gives every user its own TMPDIR; the fixed /tmp is shared by all users like the
    # machine-wide mutex of the earlier PowerShell runner. Windows: the folder of the user.
    machine = Path(tempfile.gettempdir()) if windows else Path("/tmp")
    paths = [machine / LOCK_NAME]
    common = git_common_directory(root)
    if common is not None:
        paths.append(common / LOCK_NAME)
    return paths


def _open_lock_file(path):
    """Open a lock file without following a link and without blocking; refuse anything odd.

    ``O_NOFOLLOW`` refuses a planted link (``ELOOP``), ``O_NONBLOCK`` keeps a planted FIFO from
    blocking the open, and the descriptor must be a regular file with one link (the pattern of the
    log files, D-099). Windows has neither flag; the descriptor check remains. An ``OSError``
    here refuses the run (exit code 3).
    """
    extra = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        descriptor = os.open(path, os.O_RDWR | os.O_CREAT | extra, 0o666)
    except PermissionError:
        # A lock file created by another user (mode 0644): a read handle can hold the lock too.
        descriptor = os.open(path, os.O_RDONLY | extra)
    try:
        status = os.fstat(descriptor)
        if not stat.S_ISREG(status.st_mode) or status.st_nlink != 1:
            raise OSError(errno.EPERM, "not a regular file with one link", str(path))
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def _try_lock(descriptor, windows=None):
    """Take the lock without waiting: True when taken, False when another process holds it.

    Any other error is raised (the run is refused with "could not be taken"). Busy is ``EACCES``
    on Windows (Microsoft, ``_locking``) and ``EAGAIN`` or ``EACCES`` on POSIX (Python, ``fcntl``).
    """
    if _on_windows(windows):
        import msvcrt

        os.lseek(descriptor, 0, os.SEEK_SET)
        try:
            msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)  # One byte; may lie beyond the end.
        except OSError as error:
            if error.errno in BUSY_ERRORS:
                return False
            raise
        return True
    import fcntl

    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as error:
        if error.errno in BUSY_ERRORS:
            return False
        raise
    return True


def _unlock(descriptor, windows=None):
    """Windows: release the byte before closing (Microsoft, ``_locking``); POSIX: close releases."""
    if _on_windows(windows):
        import msvcrt

        os.lseek(descriptor, 0, os.SEEK_SET)
        msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)


@contextmanager
def held_locks(paths):
    """Hold every lock file for the duration of the block; raise ``RunRefused`` otherwise.

    The locks are released at the end of the block, at the latest when the process ends (also
    after a crash). The files stay; they hold no data.
    """
    opened = []
    locked = []
    try:
        for path in paths:
            try:
                descriptor = _open_lock_file(path)
                opened.append(descriptor)
                taken = _try_lock(descriptor)
            except OSError as error:
                raise RunRefused(
                    f"The test lock could not be taken ({type(error).__name__}: {path}); "
                    "no test run was started (D-046)."
                ) from None
            if not taken:
                raise RunRefused(
                    "Another test run of this script is active on this machine or in this "
                    "repository; wait for it, or stop it if you started it yourself (D-046)."
                )
            locked.append(descriptor)
        yield
    finally:
        for descriptor in reversed(opened):
            try:
                if descriptor in locked:
                    _unlock(descriptor)
            finally:
                os.close(descriptor)


def _windows_processes(run):
    script = (
        "ConvertTo-Json -Compress -InputObject @(Get-CimInstance Win32_Process "
        "-Filter \"Name='python.exe'\" | Select-Object ProcessId, CommandLine)"
    )
    result = run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True, check=False, timeout=60,
    )
    if result.returncode != 0:
        return None
    text = result.stdout.decode("utf-8", "replace").strip()
    rows = json.loads(text) if text else []
    if isinstance(rows, dict):
        rows = [rows]
    processes = []
    for row in rows:
        command = row.get("CommandLine") or ""
        if not isinstance(command, str):
            raise TypeError("CommandLine is not text")
        processes.append((row.get("ProcessId"), command))
    return processes


def _posix_processes(run):
    result = run(
        ["ps", "-ww", "-A", "-o", "pid=", "-o", "args="],  # -ww: never cut a command line.
        capture_output=True, check=False, timeout=60,
    )
    if result.returncode != 0:
        return None
    processes = []
    for line in result.stdout.decode("utf-8", "replace").splitlines():
        pid, _, command = line.strip().partition(" ")
        if pid.isdigit():
            processes.append((int(pid), command.strip()))
    return processes


def find_test_processes(windows=None, run=subprocess.run):
    """Return ``(ids of manage.py test processes, number of unreadable command lines)``.

    Windows: the python.exe processes of ``Win32_Process`` (as the PowerShell runner did); an
    empty command line belongs to another user or is not readable. macOS and Linux: ``ps -A``
    (POSIX). When the list cannot be read, a warning is printed and the ids are ``None``.
    """
    windows = _on_windows(windows)
    try:
        processes = _windows_processes(run) if windows else _posix_processes(run)
    except (OSError, subprocess.SubprocessError, ValueError, AttributeError, TypeError):
        processes = None  # Also a JSON row that is not an object.
    if processes is None:
        _warn("The process list could not be read: a test run started by hand is not detected.")
        return None, 0
    own = {os.getpid()}
    active = [
        pid for pid, command in processes
        if pid not in own and command and TEST_PROCESS.search(command)
    ]
    unreadable = sum(1 for _, command in processes if not command) if windows else 0
    return active, unreadable


@contextmanager
def exclusive_run(require_process_list=False):
    """The D-046 guard: hold the locks and refuse while a ``manage.py test`` process is visible.

    Raises ``RunRefused`` (exit code 3). When the process list cannot be read, the locks alone
    protect a test run; with ``require_process_list`` (``scripts/local/d106_browser_fixture.py``,
    which drops and recreates the test database) the guard refuses instead (fail closed).
    """
    with held_locks(lock_paths()):
        active, unreadable = find_test_processes()
        if active is None:
            if require_process_list:
                raise RunRefused(
                    "The process list could not be read, so a test run started by hand cannot "
                    "be ruled out (D-046)."
                )
            active = []
        if unreadable:
            _warn(
                f"{unreadable} python process(es) have no readable command line (another user, "
                "or no permission): a test run among them is not detected."
            )
        if active:
            raise RunRefused(
                f"Another test run is active (process {active[0]}); wait for it, or stop it if "
                "you started it yourself (D-046)."
            )
        yield


# --- Running ---------------------------------------------------------------------------------


def _warn(message):
    print(f"WARNING: {message}", file=sys.stderr, flush=True)


def _fail(message, code):
    print(message, file=sys.stderr, flush=True)
    raise SystemExit(code)


def _exit_code(returncode):
    """A POSIX child ended by a signal has a negative code; report it as the shell does."""
    return 128 - returncode if returncode < 0 else returncode


def _run(python, arguments):
    sys.stdout.flush()
    return _exit_code(subprocess.run([str(python), *arguments], cwd=ROOT, check=False).returncode)


def run_tests(python, plan, command):
    """Run the tests and, for a scoped plan, the checks of its areas; return the exit code."""
    started = time.monotonic()
    code = _run(python, command)
    if plan["mode"] == test_areas.SCOPED:
        for check in plan["checks"]:
            print(f"Check: python {' '.join(check)}", flush=True)
            check_code = _run(python, check)
            if check_code != 0:
                code = check_code
    print(f"Elapsed: {time.monotonic() - started:.1f} seconds, exit code {code}", flush=True)
    return code


def main(argv=None):
    arguments = parse_arguments(sys.argv[1:] if argv is None else argv)
    python = resolve_interpreter()
    if arguments.list:
        test_areas.main(["list"])
        return 0
    if not (arguments.area_names or arguments.changed or arguments.since or arguments.full):
        _fail(
            "Give -Area <name>[,<name>], -Changed, -Since <revision>, -Full or -List. "
            "Example: python scripts/test.py -Changed",
            EXIT_USAGE,
        )
    try:
        plan = make_plan(arguments)
    except SystemExit as error:
        # test_areas stops with a message (unknown area, refused revision, git failure).
        if isinstance(error.code, str):
            print(error.code, file=sys.stderr, flush=True)
            return EXIT_FAILED
        raise
    if plan["mode"] == test_areas.NOTHING:
        print("No changed files: nothing to run.")
        return 0
    print_plan(plan)
    keep_db = False
    if arguments.keep_db:
        if plan["fresh_db"]:
            _warn("-KeepDb ignored: this run needs a fresh test database (migrations or the full suite).")
        else:
            keep_db = True
    command = test_command(plan, arguments, keep_db)
    if arguments.dry_run:
        print(f"python {' '.join(command)}")
        for check in plan["checks"]:
            print(f"python {' '.join(check)}")
        return 0
    sys.stdout.flush()  # The plan before any refusal (standard error is not buffered).
    try:
        with exclusive_run():
            return run_tests(python, plan, command)
    except RunRefused as refused:
        print(refused, file=sys.stderr, flush=True)
        return EXIT_BUSY
    except KeyboardInterrupt:
        print("Interrupted; the next run recreates the test database.", file=sys.stderr, flush=True)
        return 128 + signal.SIGINT


if __name__ == "__main__":
    sys.exit(main())
