"""The lock of the portal (D-145): the files that the application and the root tools share. Standard library only.

The paths belong to one instance of the host (D-147, ``leg_platform.instance_layout``): the application takes them from
``settings.INSTANCE_LAYOUT`` (``configured``), the root tools from the layout of the instance named by their unit.
Locking or unlocking one instance never touches the files of another.

Privilege separation:

* The application (service user) can only **ask** for the lock: it creates the empty file ``layout.request_flag`` in
  its own state folder. The root path unit ``leg-lock@<instance>.path`` sees it and starts
  ``leg-lock@<instance>.service``, which locks. The root side never reads the content of the flag; its existence is
  the only signal, and the only thing it can cause is the lock of this instance.
* The lock itself is ``layout.lock_state`` in a root-owned folder (``/var/lib/leg-platform-lock-<instance>``, root and
  the service group, mode 0751): the service user of the instance reads it (the first barrier of the web process,
  ``gate``) but neither creates nor removes it; others (nginx, the other instance) can only test a known name. The
  services do not start while it exists (``ConditionPathExists=!``), nginx answers 503 with the maintenance page.
* ``layout.accepted_file`` (same root folder, 0640) lists advisories that the operator declared false positives at the
  unlock (``leg-unlock <instance> --accept-advisory``); the check treats them as not severe. Only root writes it.
* Unlock only over SSH as root (``scripts/server/unlock.py``).
"""

import os
import re

ADVISORY_LINE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,99}$")


def configured():
    """The layout of this instance from the Django settings (imported only when called; the root tools never call
    it)."""
    from django.conf import settings

    return settings.INSTANCE_LAYOUT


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


def is_locked(state, request):
    """True while the portal is locked or a lock was asked for (the request flag counts at once). Fails closed: a
    path that is not given counts as locked."""
    if state is None or request is None:
        return True
    return _present(state) or _present(request)


def can_request(request):
    if request is None:
        return False
    folder = request.parent
    return folder.is_dir() and not folder.is_symlink() and os.access(folder, os.W_OK | os.X_OK)


def request_lock(request):
    """Create the empty request flag; True when it was created, False when it existed already.

    ``O_EXCL`` with ``O_NOFOLLOW``: never follows or overwrites a link; the content is empty (the root side reads none).
    """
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


def accepted_advisories(path):
    """The advisory IDs the operator accepted as false positives (root-owned file; unreadable or missing: none)."""
    if path is None:
        return frozenset()
    try:
        with open(path, encoding="utf-8") as handle:
            lines = handle.read(65536).splitlines()
    except (OSError, UnicodeDecodeError):
        return frozenset()
    return frozenset(line.strip() for line in lines if ADVISORY_LINE.fullmatch(line.strip()))


# The application side: the files of this instance (``configured``). Fail closed: no layout counts as locked.


def instance_is_locked():
    try:
        layout = configured()
        state, request = layout.lock_state, layout.request_flag
    except Exception:  # noqa: BLE001 - a missing or broken configuration counts as locked (D-147)
        return True
    return is_locked(state, request)


def instance_can_request():
    try:
        request = configured().request_flag
    except Exception:  # noqa: BLE001 - without a layout the lock cannot be asked for
        return False
    return can_request(request)


def instance_request_lock():
    try:
        request = configured().request_flag
    except Exception as error:  # noqa: BLE001
        raise LockUnavailable from error
    return request_lock(request)


def instance_accepted_advisories():
    try:
        path = configured().accepted_file
    except Exception:  # noqa: BLE001 - none accepted: the check stays strict
        return frozenset()
    return accepted_advisories(path)

