"""What the root tools of the server share (D-145): paths, unit names, the call of ``leg-manage``.

The root tools run with the system Python in isolated mode (``/usr/bin/python3 -I``) and import only the standard
library and the standard-library modules ``leg_platform.vulnerabilities.advisories``, ``cvss`` and ``lock`` from the
root-owned checkout. They never import Django and never run code of the virtual environment as root.
"""

import contextlib
import glob
import os
import subprocess
import sys
from pathlib import Path

APP = Path("/opt/leg-platform/app")
if str(APP) not in sys.path and APP.is_dir():
    # Appended: the standard library always comes first (security review).
    sys.path.append(str(APP))

VENV = Path("/opt/leg-platform/venv")
SYSTEMCTL = "/usr/bin/systemctl"
LEG_MANAGE = "/usr/local/sbin/leg-manage"
# The services the lock stops and the unlock starts again. MariaDB, nginx and the backups keep running.
STOPPED_UNITS = (
    "leg-platform-web.service",
    "leg-platform-mail.service",
    "leg-platform-imports.service",
    "leg-platform-tasks.service",
)
STARTED_UNITS = ("leg-platform-web.service", "leg-platform-mail.service", "leg-platform-imports.service")
COMMAND_TIMEOUT = 300
# One lock for the automatic update and leg-unlock: they never run at the same time (security review of #51, L-5).
RUN_LOCK = Path("/var/lib/leg-platform-lock/.run.lock")


@contextlib.contextmanager
def run_lock(path=RUN_LOCK):
    """Hold the shared run lock (non-blocking); yields False when another run holds it."""
    import fcntl  # POSIX only; the tests import this module on every platform

    path = Path(path)
    path.parent.mkdir(mode=0o755, exist_ok=True)
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        yield True
    finally:
        os.close(descriptor)


def require_root():
    if os.geteuid() != 0:
        print("Run this as root (sudo).", file=sys.stderr)
        raise SystemExit(2)


def site_packages(venv=VENV):
    """The one site-packages folder of the virtual environment."""
    found = glob.glob(str(venv / "lib" / "python3*" / "site-packages"))
    if len(found) != 1:
        raise RuntimeError("The virtual environment has no single site-packages folder.")
    return found[0]


def remove_flag(path):
    """Remove the request flag of the application without following it: a file or link is unlinked, an empty
    folder removed, a folder with content left in place and reported (security review L-5). True when gone."""
    try:
        os.unlink(path)
        return True
    except FileNotFoundError:
        return True
    except (IsADirectoryError, PermissionError):
        # Linux reports a folder with EISDIR; Windows and macOS with EPERM/EACCES.
        if not os.path.isdir(path) or os.path.islink(path):
            raise
    try:
        os.rmdir(path)
        return True
    except OSError as error:
        print(f"The request flag {path} is a folder that could not be removed ({type(error).__name__}); "
              "remove it by hand, then: systemctl reset-failed leg-lock.path", file=sys.stderr)
        return False


def run(arguments, runner=subprocess.run, timeout=COMMAND_TIMEOUT):
    """Run a command without a shell; return its exit code (output goes to the journal)."""
    try:
        return runner(list(arguments), check=False, timeout=timeout).returncode
    except (OSError, subprocess.SubprocessError) as error:
        print(f"{arguments[0]} failed: {type(error).__name__}", file=sys.stderr)
        return 1


def record_event(event, detail="", runner=subprocess.run):
    """One security event through the application (as the service user): ``executed`` or ``released``."""
    arguments = [LEG_MANAGE, "web", "security_lock_event", event]
    if detail:
        arguments += ["--detail", detail]
    return run(arguments, runner)
