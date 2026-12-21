"""The host-level names of one instance on a server (D-147). Standard library only: imported by ``environment.py``
and by the root tools of ``scripts/server/`` (system Python, isolated mode, never Django).

Every instance on a host has a short identifier (for example ``stage``, ``production``). Every host-level name is
derived from it here, in one scheme: service user, code and venv folder, environment file, state, log, lock and backup
folders, maintenance page, unit names, database name and accounts. A host with one instance has one identifier; the
scheme is the same. ``docs/DEPLOYMENT.md`` (section 2.7, "Naming scheme") lists the names.

* The identifier is strict: a lowercase letter, then at most eleven lowercase letters or digits. No ``-``, ``_``,
  ``.``, ``/``: it cannot leave a folder, needs no systemd escaping (``%i`` equals ``%I``) and is no SQL wildcard. The
  names of ``RESERVED`` are refused (they collide with host-level names).
* The application takes its identifier from its environment file (``LEG_INSTANCE``, root-owned, 0600; D-147).
* The root tools take it from the instance argument of their template unit (``%i``) or from the operator's command
  line and accept it only when it is listed in the root-owned registry ``REGISTRY`` (``read_registry``): a regular
  file owned by root, not writable by group or others, in folders owned by root that group and others cannot write,
  opened without following a link. A file the service user can write is never a source.
"""

import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

IDENTIFIER = re.compile(r"[a-z][a-z0-9]{0,11}")
# Identifiers whose derived names collide with a host-level name of the scheme or with the single-instance names before
# D-147 (security review of #59, L-3): leg-platform-lock, leg-platform-backup (old lock and status folders),
# sites-available/leg-platform-default (the host's default server), /etc/leg-platform/instances (the registry),
# /opt/leg-platform/app and /opt/leg-platform/venv (the old code and venv, present during the conversion).
RESERVED = frozenset({"default", "lock", "backup", "instances", "app", "venv"})
REGISTRY = PurePosixPath("/etc/leg-platform/instances")
REGISTRY_MAX_BYTES = 4096
REGISTRY_MAX_ENTRIES = 16
SERVER_ROOT = PurePosixPath("/")


class InstanceError(Exception):
    """An identifier or the registry is not valid. The message never repeats a value read from a file."""


def validate_identifier(value):
    """The identifier itself, or ``InstanceError`` (wrong type, characters, length)."""
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise InstanceError(
            "An instance identifier is a lowercase letter followed by at most eleven lowercase letters or digits."
        )
    if value in RESERVED:
        raise InstanceError("This instance identifier is reserved: it collides with a name of the host.")
    return value


@dataclass(frozen=True)
class Layout:
    """All host-level names of the instance ``identifier``. ``root`` is ``/`` on a server; tests use a temporary
    folder (never taken from input)."""

    identifier: str
    root: PurePosixPath = SERVER_ROOT

    def __post_init__(self):
        validate_identifier(self.identifier)

    def _path(self, *parts):
        return Path(str(self.root)).joinpath(*parts)

    # Accounts and database (D-013: own service user, own database, own accounts) ------------------------------------

    @property
    def service_user(self):
        """Service user and its group (the same name)."""
        return f"leg-platform-{self.identifier}"

    @property
    def backup_user(self):
        """System user of the backup units; also the name of its read-only MariaDB account (``unix_socket``)."""
        return f"leg-backup-{self.identifier}"

    @property
    def database(self):
        """Database name and application account (``DB_NAME``, ``DB_USER``)."""
        return f"leg_platform_{self.identifier}"

    # Code, configuration ------------------------------------------------------------------------------------------

    @property
    def base(self):
        return self._path("opt", "leg-platform", self.identifier)

    @property
    def app(self):
        return self.base / "app"

    @property
    def venv(self):
        return self.base / "venv"

    @property
    def instance_static(self):
        return self.base / "instance-static"

    @property
    def environment_file(self):
        return self._path("etc", "leg-platform", f"{self.identifier}.env")

    # State, logs (systemd ``StateDirectory=``/``LogsDirectory=``) ----------------------------------------------------

    @property
    def state_name(self):
        """The argument of ``StateDirectory=``, ``LogsDirectory=`` and ``RuntimeDirectory=``."""
        return f"leg-platform-{self.identifier}"

    @property
    def state_directory(self):
        return self._path("var", "lib", self.state_name)

    @property
    def logs_directory(self):
        return self._path("var", "log", self.state_name)

    @property
    def address_directory_file(self):
        return self.state_directory / "address-directory.sqlite3"

    # The lock of the portal (D-145) --------------------------------------------------------------------------------

    @property
    def request_flag(self):
        """The empty file the application creates to ask for the lock (in its own state folder)."""
        return self.state_directory / "lock-request"

    @property
    def lock_directory(self):
        return self._path("var", "lib", f"leg-platform-lock-{self.identifier}")

    @property
    def lock_state(self):
        return self.lock_directory / "locked"

    @property
    def accepted_file(self):
        return self.lock_directory / "accepted-advisories"

    @property
    def run_lock(self):
        """Shared by the automatic update and ``leg-unlock`` of this instance."""
        return self.lock_directory / ".run.lock"

    # Web ----------------------------------------------------------------------------------------------------------

    @property
    def web_socket(self):
        """The Unix socket of Gunicorn (D-147, owner decision 2026-12-21: no TCP port). Created by the root socket unit
        ``leg-platform-web@<id>.socket`` as ``root:<socket_group>`` 0660: only nginx (a member of that group) and the
        probe of the automatic update (its own unit gets the group) can connect; another instance cannot."""
        return self._path("run", f"leg-platform-web-{self.identifier}.sock")

    @property
    def socket_group(self):
        """The group that may connect to ``web_socket``: nginx's user and nothing else of the host."""
        return f"leg-web-{self.identifier}"

    @property
    def web_root(self):
        return self._path("var", "www", f"leg-platform-{self.identifier}")

    @property
    def static_root(self):
        return self.web_root / "static"

    @property
    def maintenance_page(self):
        return self.web_root / "maintenance" / "leg-maintenance.html"

    # Backups (D-119) ------------------------------------------------------------------------------------------------

    @property
    def backup_directory(self):
        return self._path("var", "backups", f"leg-platform-{self.identifier}")

    @property
    def backup_status_file(self):
        return self._path("var", "lib", f"leg-platform-backup-{self.identifier}", "housekeeping-backup.json")

    # Automatic patch update (D-145) ----------------------------------------------------------------------------------

    @property
    def update_state_directory(self):
        return self._path("var", "lib", f"leg-security-update-{self.identifier}")

    @property
    def attempts_file(self):
        return self.update_state_directory / "attempts.json"

    # Units --------------------------------------------------------------------------------------------------------

    def unit(self, template, suffix="service"):
        return f"{template}@{self.identifier}.{suffix}"

    @property
    def stopped_units(self):
        """What the lock and the update stop. MariaDB, nginx, the backups and the other instance keep running. The socket
        unit first: a request on a listening socket would start the web service again (socket activation)."""
        return (self.unit("leg-platform-web", "socket"),) + tuple(self.unit(name) for name in (
            "leg-platform-web", "leg-platform-mail", "leg-platform-imports", "leg-platform-tasks"))

    @property
    def started_units(self):
        """What the unlock and the update start (the scheduled tasks run at the next tick of their timer)."""
        return (self.unit("leg-platform-web", "socket"),) + tuple(
            self.unit(name) for name in ("leg-platform-web", "leg-platform-mail", "leg-platform-imports"))


def layout(identifier, root=SERVER_ROOT):
    return Layout(identifier, PurePosixPath(root) if not isinstance(root, PurePosixPath) else root)


def _check_trusted(info, what, expected_uid):
    """Owned by ``expected_uid`` (root on a server), not writable by group or others (pure; tested on every OS)."""
    if info.st_uid != expected_uid:
        raise InstanceError(f"The {what} of the instance registry is not owned by root.")
    if stat.S_IMODE(info.st_mode) & 0o022:
        raise InstanceError(f"The {what} of the instance registry is writable by group or others.")


def parse_registry(text):
    """The identifiers of the registry text: one per line, ``#`` starts a comment line, blank lines ignored."""
    found = []
    for line in text.splitlines():
        entry = line.strip()
        if not entry or entry.startswith("#"):
            continue
        try:
            validate_identifier(entry)
        except InstanceError:
            raise InstanceError("The instance registry has a line that is not an instance identifier.") from None
        if entry in found:
            raise InstanceError("The instance registry names an instance twice.")
        found.append(entry)
    if len(found) > REGISTRY_MAX_ENTRIES:
        raise InstanceError("The instance registry has too many entries.")
    return tuple(found)


def read_registry(path=REGISTRY, expected_uid=0, check_folders=True):
    """The registered identifiers. Refuses a link, a file that is not regular, a file or folder not owned by
    ``expected_uid`` or writable by group or others, and an oversized or malformed file."""
    path = Path(str(path))
    if check_folders:
        for folder in reversed(path.parents):
            try:
                info = os.lstat(folder)
            except OSError:
                raise InstanceError("A folder of the instance registry cannot be read.") from None
            if not stat.S_ISDIR(info.st_mode):
                raise InstanceError("A folder of the instance registry is not a folder (or is a link).")
            _check_trusted(info, "folder", expected_uid)
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        raise InstanceError("The instance registry cannot be opened (missing, or a link).") from None
    try:
        # Checked on the descriptor before anything is read (a folder opens on POSIX but cannot be read).
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise InstanceError("The instance registry is not a regular file.")
        _check_trusted(info, "file", expected_uid)
        data = os.read(descriptor, REGISTRY_MAX_BYTES + 1)
    except OSError:
        raise InstanceError("The instance registry cannot be read.") from None
    finally:
        os.close(descriptor)
    if len(data) > REGISTRY_MAX_BYTES:
        raise InstanceError("The instance registry is too large.")
    try:
        text = data.decode("ascii")
    except UnicodeDecodeError:
        raise InstanceError("The instance registry is not plain ASCII.") from None
    return parse_registry(text)


def registered_layout(identifier, registry=REGISTRY, root=SERVER_ROOT, expected_uid=0, check_folders=True):
    """The layout of ``identifier`` when it is valid and listed in the root-owned registry; ``InstanceError``
    otherwise."""
    validate_identifier(identifier)
    if identifier not in read_registry(registry, expected_uid, check_folders):
        raise InstanceError("This instance is not listed in the instance registry.")
    return layout(identifier, root)
