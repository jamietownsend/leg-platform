"""Location and settings of the address directory SQLite file (D-075); imports no model, so ``settings.py`` can use it.

Connections are read-only (``PRAGMA query_only``) unless the process called ``mark_writer`` (the
worker, operator commands, ``migrate``). This guards against code mistakes, not against a
compromised web process (same service user).

A marker also applies to a directory connection the calling thread already opened read-only: it is closed, and the next
query opens a writable one. ``run_scheduled_tasks`` runs every task in one process, and a task before
``scheduled_address_import`` reads the directory (``fill_transformer_circuits``); without the close, that read-only
connection stayed open and the daily import failed with "attempt to write a readonly database" (found on the stage
rehearsal, 2026-12-01).
"""

import os
import stat
import threading
from contextlib import contextmanager
from ctypes import ArgumentError
from pathlib import Path

from django.db import OperationalError
from django.db.backends.signals import connection_created

DIRECTORY_ALIAS = "addresses"
ENGINE = "leg_platform.addresses.sqlite"
# Seconds a connection waits for a lock held by another connection.
BUSY_TIMEOUT_SECONDS = 20

_writer = False
# A web process stays read-only, except for the one thread that runs an import (D-090): the flag is
# thread-local, and Django opens one connection per thread, so only that thread's connection writes.
_thread = threading.local()


def _close_read_only_connection():
    """Close the read-only directory connection of the calling thread, if one is open (see the module docstring).

    Django keeps one connection per alias and thread, so only the calling thread's connection is concerned; another
    thread keeps its read-only connection. Inside an open transaction on the directory the connection cannot be closed
    without breaking that transaction: a code mistake, refused before anything changes.
    """
    connection = getattr(_thread, "read_only_connection", None)
    if connection is None:
        return
    if connection.connection is not None and connection.in_atomic_block:
        raise RuntimeError(
            "The address directory connection is read-only and inside a transaction; declare the writer before it."
        )
    _thread.read_only_connection = None
    connection.close()


def mark_writer():
    """Declare that this process may write the directory, from now on.

    Best called before the first directory connection; a read-only connection the calling thread already opened is
    closed, so the next query opens a writable one (raises RuntimeError inside a transaction on the directory).
    """
    global _writer
    _close_read_only_connection()
    _writer = True


def mark_thread_writer():
    """Declare that the calling thread (the housekeeping thread of the button, D-119) may write the directory.

    Best called before the thread's first directory connection (an open read-only one is closed, as for
    ``mark_writer``), and ``unmark_thread_writer`` (with a close of the thread's connections) when the thread ends.
    """
    _close_read_only_connection()
    _thread.writer = True


def unmark_thread_writer():
    _thread.writer = False


def is_writer():
    return _writer or getattr(_thread, "writer", False) is True


def reset_marker(path):
    """A failed or in-progress schema rebuild makes only the directory unavailable."""
    return Path(str(path) + ".reset")


@contextmanager
def rebuilding_directory():
    """Only setup's thread may open the directory while its reset marker exists."""
    previous = getattr(_thread, "rebuilding", False)
    _thread.rebuilding = True
    try:
        yield
    finally:
        _thread.rebuilding = previous


def is_rebuilding():
    return getattr(_thread, "rebuilding", False)


_windows_api = None
_windows_api_lock = threading.Lock()


def _windows():
    """The ``LockFileEx`` / ``UnlockFileEx`` prototypes, defined ONCE on a private ``WinDLL`` (the shared ``windll``
    objects are cached per process: setting ``argtypes`` on them per call raced between threads)."""
    global _windows_api
    with _windows_api_lock:
        if _windows_api is None:
            import ctypes
            from ctypes import wintypes

            class Overlapped(ctypes.Structure):
                _fields_ = [
                    ("Internal", ctypes.c_size_t), ("InternalHigh", ctypes.c_size_t), ("Offset", wintypes.DWORD),
                    ("OffsetHigh", wintypes.DWORD), ("hEvent", wintypes.HANDLE),
                ]

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.LockFileEx.argtypes = [
                wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                ctypes.POINTER(Overlapped),
            ]
            kernel32.LockFileEx.restype = wintypes.BOOL
            kernel32.UnlockFileEx.argtypes = [
                wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(Overlapped),
            ]
            kernel32.UnlockFileEx.restype = wintypes.BOOL
            _windows_api = (kernel32, Overlapped)
    return _windows_api


def _lock_shared_windows(handle):
    """A shared, nonblocking lock of the first byte (``LockFileEx``; ``msvcrt.locking`` has no shared mode).
    Conflicts with the exclusive ``msvcrt.locking`` lock of the reset; raises OSError when that is held."""
    import ctypes

    kernel32, overlapped = _windows()
    fail_immediately = 0x1
    if not kernel32.LockFileEx(handle, fail_immediately, 0, 1, 0, ctypes.byref(overlapped())):
        raise OSError("The directory opening lock is held.")


def _unlock_shared_windows(handle):
    import ctypes

    kernel32, overlapped = _windows()
    if not kernel32.UnlockFileEx(handle, 0, 1, 0, ctypes.byref(overlapped())):
        raise OSError("The directory opening lock could not be released.")


def _open_lock_file(path):
    """The descriptor of the private, regular lock file next to the directory file (created when missing).

    Windows has no ``O_NOFOLLOW``: the symbolic-link check before ``os.open`` is not atomic there (the folder of the
    directory file is private to the service account, D-075); POSIX opens with ``O_NOFOLLOW``."""
    lock = Path(str(path) + ".open-lock")
    if lock.is_symlink():
        raise OSError("The directory opening lock is a symbolic link.")
    descriptor = os.open(lock, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError("The directory opening lock is not a private regular file.")
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def _take_lock_windows(descriptor, shared):
    import msvcrt

    try:
        if shared:
            _lock_shared_windows(msvcrt.get_osfhandle(descriptor))
        else:
            msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
    except (ValueError, ArgumentError, ImportError) as error:
        # A failure of the lock call itself is the same refusal as a held lock, never an unhandled 500.
        raise OSError("The directory opening lock could not be taken.") from error


def _take_lock_posix(descriptor, shared):
    import fcntl

    # A lock file that was created with another mode (or by hand) is brought back to the private mode.
    os.fchmod(descriptor, 0o600)
    fcntl.flock(descriptor, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)


def _release_lock_windows(descriptor, shared):
    import msvcrt

    if shared:
        _unlock_shared_windows(msvcrt.get_osfhandle(descriptor))
    else:
        msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)


def _release_lock_posix(descriptor):
    import fcntl

    fcntl.flock(descriptor, fcntl.LOCK_UN)


def _take_lock(descriptor, shared):
    """Takes the lock without waiting; raises OSError when it is held or cannot be taken."""
    if os.name == "nt":
        _take_lock_windows(descriptor, shared)
    else:
        _take_lock_posix(descriptor, shared)


def _release_lock(descriptor, shared):
    """Releases the lock. A failure is a database error, not a raw OSError out of ``cursor.execute`` (the lookups catch
    ``DatabaseError``); the operating system drops the lock when the descriptor is closed."""
    try:
        if os.name == "nt":
            _release_lock_windows(descriptor, shared)
        else:
            _release_lock_posix(descriptor)
    except (OSError, ValueError, ArgumentError) as error:
        raise OperationalError("The address directory lock could not be released.") from error


@contextmanager
def directory_open_guard(path, *, shared=False):
    """An OS mutex for connection opening/SQL execution versus reset, not reader lifetime.

    Exclusive by default (the reset, setup). ``shared=True`` is for readers (connection opening, one SQL execution):
    any number of readers hold it at the same time, none while a reset holds it and the reset gets it only when no
    reader holds it, so two lookups in parallel do not make each other fail.
    Nonblocking: contention makes the optional directory unavailable, never delays startup.
    SQL execution holds it through parameter consumption, including a lazy generator.
    The lock is released explicitly and, after a killed process, by the operating system when the descriptor is closed.
    Keep the empty lock file in place so concurrent callers always lock the same inode.
    """
    descriptor = _open_lock_file(path)
    try:
        _take_lock(descriptor, shared)
        try:
            yield
        finally:
            _release_lock(descriptor, shared)
    finally:
        os.close(descriptor)


def directory_database(path):
    """The ``DATABASES`` entry of the directory file at ``path`` (an absolute path)."""
    return {
        "ENGINE": ENGINE,
        "NAME": path,
        "OPTIONS": {
            "timeout": BUSY_TIMEOUT_SECONDS,
            # Take the write lock when a write transaction starts instead of failing on upgrade.
            "transaction_mode": "IMMEDIATE",
            # WAL + NORMAL: readers and writer do not block each other; a power loss can lose the
            # last commits but never corrupt the file.
            "init_command": (
                "PRAGMA journal_mode = WAL; "
                "PRAGMA synchronous = NORMAL; "
                f"PRAGMA busy_timeout = {BUSY_TIMEOUT_SECONDS * 1000}"
            ),
        },
    }


def _make_connection_read_only(sender, connection, **kwargs):
    if connection.alias != DIRECTORY_ALIAS:
        return
    if is_writer():
        _thread.read_only_connection = None
        return
    connection.connection.execute("PRAGMA query_only = ON")
    # Remembered for this thread, so that a later ``mark_writer`` can close it (Django opens connections per thread).
    _thread.read_only_connection = connection


connection_created.connect(_make_connection_read_only, dispatch_uid="addresses-read-only")
