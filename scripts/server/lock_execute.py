"""Lock ONE instance of the portal (D-145, D-147). Run as root by ``leg-lock@<instance>.service`` (``ExecStart=... %i``)
when the request flag of that instance appears (``leg-lock@<instance>.path``), or by hand:
``sudo systemctl start leg-lock@<instance>.service``.

1. Write the root-owned lock state of the instance (``layout.lock_state``) unless it exists. From now on its services do
   not start (``ConditionPathExists=!``), nginx answers 503 with its maintenance page and its web process refuses every
   request.
2. Stop its web, mail worker, import worker and scheduled tasks. MariaDB, nginx, the backups and every other instance
   keep running.
3. Remove its request flag. Its content is never read: its existence is the only signal, and the only thing it can
   cause is this lock.
4. Record the security event ``security_lock_executed`` through ``leg-manage <instance>`` (the database still runs).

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


def write_state(path, cause, now=None):
    """Create the lock state atomically (temporary file, then rename); False when it exists already. Mode 0640: the
    group of the file is the service group of the instance (``Group=`` of the unit), others only test the name."""
    path = Path(path)
    if os.path.lexists(path):
        return False
    now = now or datetime.now(timezone.utc)
    temporary = path.with_name("." + path.name + ".tmp")
    if os.path.lexists(temporary):
        os.unlink(temporary)
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o640)
    if hasattr(os, "fchmod"):
        os.fchmod(descriptor, 0o640)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        json.dump({"locked_at": now.isoformat(), "cause": cause}, handle)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)
    return True


def main(layout, runner=subprocess.run):
    state = Path(layout.lock_state)
    request = Path(layout.request_flag)
    cause = "application request" if os.path.lexists(request) else "root"
    try:
        created = write_state(state, cause)
    except OSError as error:
        # The services are stopped all the same (security review L-5); the lock state is reported missing.
        print(f"The lock state could not be written ({type(error).__name__}).", file=sys.stderr)
        created = False
    stopped = server_common.run([server_common.SYSTEMCTL, "stop", *layout.stopped_units], runner)
    server_common.remove_flag(request, layout)
    if created:
        server_common.record_event(layout, "executed", runner=runner)
    print(f"Portal {layout.identifier} locked ({cause}); services stopped: "
          f"{'yes' if stopped == 0 else 'NO, exit code %d' % stopped}.")
    return 0 if stopped == 0 and os.path.lexists(state) else 1


if __name__ == "__main__":
    server_common.require_root()
    raise SystemExit(main(server_common.resolve_or_exit(sys.argv[1:])))
