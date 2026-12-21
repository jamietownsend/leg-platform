"""What the root tools of the server share (D-145, D-147): the instance they act on, the call of ``leg-manage``.

The root tools run with the system Python in isolated mode (``/usr/bin/python3 -I``) and import only the standard
library and the standard-library modules ``leg_platform.instance_layout`` and ``leg_platform.vulnerabilities.advisories``,
``cvss`` and ``lock`` from the root-owned checkout they live in. They never import Django and never run code of the
virtual environment as root.

Each tool acts on exactly one instance of the host (D-147): its identifier comes from the instance argument of the
template unit (``%i``) or from the operator's command line, is validated strictly and must be listed in the root-owned
registry (``instance_layout.REGISTRY``); a tool refuses to act on an instance whose checkout it does not belong to. All
paths and unit names come from ``instance_layout.Layout``; nothing is read from a file the service user can write.
"""

import contextlib
import os
import subprocess
import sys
from pathlib import Path

# The checkout this tool belongs to: ``<checkout>/scripts/server/server_common.py``.
APP = Path(__file__).resolve().parents[2]
if str(APP) not in sys.path and (APP / "leg_platform").is_dir():
    # Appended: the standard library always comes first (security review).
    sys.path.append(str(APP))

from leg_platform import instance_layout  # noqa: E402

SYSTEMCTL = "/usr/bin/systemctl"
LEG_MANAGE = "/usr/local/sbin/leg-manage"
COMMAND_TIMEOUT = 300


class Refused(Exception):
    """The instance named on the command line cannot be acted on (message without values read from files)."""


def instance_layout_for(argv, app=APP, registry=instance_layout.REGISTRY):
    """The layout of the instance named by the first argument: a valid identifier, listed in the root-owned registry,
    and the instance this checkout belongs to. Raises ``Refused``."""
    if not argv:
        raise Refused("Name the instance (for example: production).")
    try:
        layout = instance_layout.registered_layout(argv[0], registry)
    except instance_layout.InstanceError as error:
        raise Refused(str(error)) from None
    if Path(app).resolve() != Path(str(layout.app)).resolve():
        # The code of one instance never acts on another (it may be newer or older).
        raise Refused("This tool belongs to the checkout of another instance; run the tool of the named instance.")
    return layout


def resolve_or_exit(argv):
    try:
        return instance_layout_for(argv)
    except Refused as error:
        print(f"Refused: {error}", file=sys.stderr)
        raise SystemExit(2) from None


@contextlib.contextmanager
def run_lock(path):
    """Hold the run lock of one instance (non-blocking); yields False when another run holds it."""
    import fcntl  # POSIX only; the tests import this module on every platform

    path = Path(path)
    path.parent.mkdir(mode=0o751, exist_ok=True)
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


def site_packages(venv):
    """The one site-packages folder of the virtual environment."""
    found = list(Path(venv).glob("lib/python3*/site-packages"))
    if len(found) != 1:
        raise RuntimeError("The virtual environment has no single site-packages folder.")
    return str(found[0])


def remove_flag(path, layout=None):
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
        unit = layout.unit("leg-lock", "path") if layout is not None else "leg-lock@<instance>.path"
        print(f"The request flag {path} is a folder that could not be removed ({type(error).__name__}); "
              f"remove it by hand, then: systemctl reset-failed {unit}", file=sys.stderr)
        return False


def run(arguments, runner=subprocess.run, timeout=COMMAND_TIMEOUT):
    """Run a command without a shell; return its exit code (output goes to the journal)."""
    try:
        return runner(list(arguments), check=False, timeout=timeout).returncode
    except (OSError, subprocess.SubprocessError) as error:
        print(f"{arguments[0]} failed: {type(error).__name__}", file=sys.stderr)
        return 1


def leg_manage(layout, *arguments):
    """A ``leg-manage`` call for this instance (``leg-manage <instance> web ...``, runs as its service user)."""
    return [LEG_MANAGE, layout.identifier, "web", *arguments]


def record_event(layout, event, detail="", runner=subprocess.run):
    """One security event through the application of this instance: ``executed`` or ``released``."""
    arguments = leg_manage(layout, "security_lock_event", event)
    if detail:
        arguments += ["--detail", detail]
    return run(arguments, runner)
