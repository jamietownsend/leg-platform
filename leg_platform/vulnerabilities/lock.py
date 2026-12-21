"""The lock of the portal (D-145): the files that the application and the root tools share. Standard library only.

Privilege separation:

* The application (service user) can only **ask** for the lock: it creates the empty file ``REQUEST_FLAG`` in its own
  state folder. The root path unit ``leg-lock.path`` sees it and starts ``leg-lock.service``, which locks. The root
  side never reads the content of the flag; its existence is the only signal, and the only thing it can cause is the
  lock.
* The lock itself is ``LOCK_STATE`` in a root-owned folder (``/var/lib/leg-platform-lock``, mode 0755): the service user
  can read it (the first barrier of the web process, ``gate``) but neither create nor remove it. The services do not
  start while it exists (``ConditionPathExists=!``), nginx answers 503 with the maintenance page.
* ``ACCEPTED_FILE`` (same root folder) lists advisories that the operator declared false positives at the unlock
  (``leg-unlock --accept-advisory``); the check treats them as not severe. Only root writes it.
* Unlock only over SSH as root (``scripts/server/unlock.py``).
"""

import os
import re
from pathlib import Path

REQUEST_FLAG = Path("/var/lib/leg-platform/lock-request")
LOCK_DIRECTORY = Path("/var/lib/leg-platform-lock")
LOCK_STATE = LOCK_DIRECTORY / "locked"
ACCEPTED_FILE = LOCK_DIRECTORY / "accepted-advisories"
ADVISORY_LINE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,99}$")


class LockUnavailable(Exception):
    """The lock is not set up on this server (the folder of the request flag is missing or not writable)."""


def _present(path):
    """Whether ``path`` exists (a link counts). Fails closed: a path that cannot be checked (for example a lock folder
    the service user may not read) counts as present (security review)."""
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True
    return True


def is_locked(state=None, request=None):
    """True while the portal is locked or a lock was asked for (the request flag counts at once)."""
    state = state or LOCK_STATE
    request = request or REQUEST_FLAG
    return _present(state) or _present(request)


def can_request(request=None):
    request = request or REQUEST_FLAG
    folder = request.parent
    return folder.is_dir() and not folder.is_symlink() and os.access(folder, os.W_OK | os.X_OK)


def request_lock(request=None):
    """Create the empty request flag; True when it was created, False when it existed already.

    ``O_EXCL`` with ``O_NOFOLLOW``: never follows or overwrites a link; the content is empty (the root side reads none).
    """
    request = request or REQUEST_FLAG
    if not can_request(request):
        raise LockUnavailable
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(request, flags, 0o600)
    except FileExistsError:
        return False
    except OSError as error:
        raise LockUnavailable from error
    os.close(descriptor)
    return True


def accepted_advisories(path=None):
    """The advisory IDs the operator accepted as false positives (root-owned file; unreadable or missing: none)."""
    path = path or ACCEPTED_FILE
    try:
        with open(path, encoding="utf-8") as handle:
            lines = handle.read(65536).splitlines()
    except (OSError, UnicodeDecodeError):
        return frozenset()
    return frozenset(line.strip() for line in lines if ADVISORY_LINE.fullmatch(line.strip()))
