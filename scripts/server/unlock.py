"""Unlock the portal (D-145): ``sudo leg-unlock`` over SSH, after the update. The only way back; the application cannot.

1. Ask OSV.dev again for every installed package of the virtual environment (read from its package metadata with the
   system Python; no code of the environment runs as root). While a package has a severe advisory (the rule of
   ``advisories.is_severe``), refuse.
2. A false alarm: ``--accept-advisory <ID>`` (repeatable) names the advisory; it is written to the root-owned list
   ``lock.ACCEPTED_FILE``, which the hourly check also reads (the advisory is then neither mailed as severe nor locks
   again). Only an advisory that is severe now can be accepted.
3. OSV.dev cannot be reached: refused, unless ``--without-check`` (the operator takes the responsibility; recorded).
4. Remove the request flag and the lock state, start web, mail worker and import worker (the setup runs first if it is
   not active), record ``security_lock_released``.

Exit codes: 0 unlocked (or not locked), 1 refused (severe advisory), 2 refused (check failed, request flag not
removable, or wrong use), 3 refused (unexpected error of the check). The portal stays locked on every refusal.
"""

import argparse
import os
import subprocess
import sys
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parent))

import server_common  # noqa: E402

from leg_platform.vulnerabilities import advisories, lock  # noqa: E402


def parse(argv):
    parser = argparse.ArgumentParser(prog="leg-unlock", description="Unlock the portal after the update (D-145).")
    parser.add_argument(
        "--accept-advisory", action="append", default=[], metavar="ID",
        help="Accept this severe advisory as a false alarm (repeatable). Recorded in the root-owned list.",
    )
    parser.add_argument(
        "--without-check", action="store_true",
        help="Unlock although OSV.dev cannot be reached. Only after you checked the advisories yourself.",
    )
    return parser.parse_args(argv)


def remaining_severe(findings, accepted):
    return [f for f in findings if f.severe and not ({f.advisory, *f.aliases} & accepted)]


def write_accepted(path, ids):
    """Add ``ids`` to the root-owned list (atomic rewrite, mode 0644: the service user reads it)."""
    path = Path(path)
    current = set(lock.accepted_advisories(path))
    combined = sorted(current | set(ids))
    temporary = path.with_name("." + path.name + ".tmp")
    if os.path.lexists(temporary):
        os.unlink(temporary)
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o644)
    if hasattr(os, "fchmod"):
        os.fchmod(descriptor, 0o644)  # whatever the umask of sudo is (security review)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write("".join(f"{advisory}\n" for advisory in combined))
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def main(argv=None, runner=subprocess.run, finder=None, packages=None, state=None, request=None, accepted_file=None):
    options = parse(argv or [])
    state = Path(state or lock.LOCK_STATE)
    request = Path(request or lock.REQUEST_FLAG)
    accepted_file = Path(accepted_file or lock.ACCEPTED_FILE)
    for advisory in options.accept_advisory:
        if not lock.ADVISORY_LINE.fullmatch(advisory):
            print(f"Not an advisory identifier: {advisory!r}", file=sys.stderr)
            return 2
    if not os.path.lexists(state) and not os.path.lexists(request):
        print("The portal is not locked.")
        return 0
    detail = ""
    if options.without_check:
        print("WARNING: unlocking without the check of the advisories (--without-check).")
        detail = "without-check"
    else:
        try:
            installed = packages if packages is not None else advisories.installed_packages(
                [server_common.site_packages()]
            )
            findings = (finder or advisories.find)(installed)
        except (advisories.CheckError, RuntimeError) as error:
            print(f"Refused: the check could not run ({error}). Try again, or see --without-check.", file=sys.stderr)
            return 2
        except Exception as error:  # noqa: BLE001 - never "severe" for an unexpected error (security review L-1)
            print(f"Refused: the check failed unexpectedly ({type(error).__name__}). The portal stays locked; "
                  "try again, or see --without-check.", file=sys.stderr)
            return 3
        accepted_now = set(options.accept_advisory)
        severe_ids = {name for f in findings if f.severe for name in (f.advisory, *f.aliases)}
        unknown = accepted_now - severe_ids
        if unknown:
            print("Refused: not a severe advisory of an installed package now: " + ", ".join(sorted(unknown)),
                  file=sys.stderr)
            return 2
        remaining = remaining_severe(findings, set(lock.accepted_advisories(accepted_file)) | accepted_now)
        if remaining:
            print("Refused: an installed package still has a severe vulnerability. Install the update first.",
                  file=sys.stderr)
            for f in remaining:
                print(f"  {f.package} {f.installed}: {f.advisory} (CVSS {f.score}; fix in this line: "
                      f"{f.line_fix or 'none'})", file=sys.stderr)
            print("A false alarm: leg-unlock --accept-advisory <ID> (docs/DEPLOYMENT.md, section 12.6).",
                  file=sys.stderr)
            return 1
        if accepted_now:
            write_accepted(accepted_file, accepted_now)
            detail = "accepted-advisories"
            print("Accepted as false alarm: " + ", ".join(sorted(accepted_now)))
    if not server_common.remove_flag(request):
        return 2
    try:
        os.unlink(state)
    except FileNotFoundError:
        pass
    started = server_common.run([server_common.SYSTEMCTL, "start", *server_common.STARTED_UNITS], runner)
    server_common.record_event("released", detail, runner=runner)
    if started != 0:
        print("Unlocked, but the services did not start (exit code %d). See: systemctl status leg-platform-web"
              % started, file=sys.stderr)
        return 1
    print("Unlocked; web, mail and import services started. The scheduled tasks run at the next timer tick.")
    return 0


def locked_main(argv):
    with server_common.run_lock() as held:
        if not held:
            print("Refused: the automatic update is running. Try again in a few minutes.", file=sys.stderr)
            return 2
        return main(argv)


if __name__ == "__main__":
    server_common.require_root()
    raise SystemExit(locked_main(sys.argv[1:]))
