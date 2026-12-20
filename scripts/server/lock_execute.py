"""Lock the portal (D-145). Run as root by ``leg-lock.service`` when the request flag of the application appears
(``leg-lock.path``), or by hand: ``sudo systemctl start leg-lock.service``.

1. Write the root-owned lock state (``lock.LOCK_STATE``) unless it exists. From now on the services do not start
   (``ConditionPathExists=!``), nginx answers 503 with the maintenance page and the web process refuses every request.
2. Stop web, mail worker, import worker and the scheduled tasks. MariaDB keeps running (backups).
3. Remove the request flag of the application. Its content is never read: its existence is the only signal, and the
   only thing it can cause is this lock.
4. Record the security event ``security_lock_executed`` through ``leg-manage`` (the database still runs).

The lock mail was sent by the application before it wrote the request flag (owner decision 2026-12-20).
"""

import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parent))

import server_common  # noqa: E402

from leg_platform.vulnerabilities import lock  # noqa: E402


def write_state(path, cause, now=None):
    """Create the lock state atomically (temporary file, then rename); False when it exists already."""
    path = Path(path)
    if os.path.lexists(path):
        return False
    now = now or datetime.now(timezone.utc)
    temporary = path.with_name("." + path.name + ".tmp")
    if os.path.lexists(temporary):
        os.unlink(temporary)
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o644)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        json.dump({"locked_at": now.isoformat(), "cause": cause}, handle)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)
    return True


def main(argv=None, runner=subprocess.run, state=None, request=None):
    state = Path(state or lock.LOCK_STATE)
    request = Path(request or lock.REQUEST_FLAG)
    cause = "application request" if os.path.lexists(request) else "root"
    try:
        created = write_state(state, cause)
    except OSError as error:
        # The services are stopped all the same (security review L-5); the lock state is reported missing.
        print(f"The lock state could not be written ({type(error).__name__}).", file=sys.stderr)
        created = False
    stopped = server_common.run([server_common.SYSTEMCTL, "stop", *server_common.STOPPED_UNITS], runner)
    server_common.remove_flag(request)
    if created:
        server_common.record_event("executed", runner=runner)
    print(f"Portal locked ({cause}); services stopped: {'yes' if stopped == 0 else 'NO, exit code %d' % stopped}.")
    return 0 if stopped == 0 and os.path.lexists(state) else 1


if __name__ == "__main__":
    server_common.require_root()
    raise SystemExit(main(sys.argv[1:]))
