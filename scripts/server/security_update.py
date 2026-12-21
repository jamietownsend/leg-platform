"""Automatic patch update with rollback of ONE instance (D-145 stage 1, D-147). Run as root by
``leg-security-update@<instance>.service`` (hourly timer of the instance; ``ExecStart=... %i``), or by hand:
``sudo systemctl start leg-security-update@<instance>.service``. Each instance has its own venv, attempts file and run
lock; the update of one never stops, starts or changes another.

It never trusts anything the application wrote: it reads the installed packages from the metadata of the venv itself
(system Python, no code of the venv runs for that) and asks OSV.dev itself. **No code of the venv runs as root**
(security review of #51, M-1): pip and every check run as the service user in a transient sandboxed unit; root only
copies, changes owners, renames and starts or stops units.

1. Severe advisories (``advisories.is_severe``; accepted false alarms of ``layout.accepted_file`` left out) of a package
   whose every severe advisory has a fix in the same release line: the target is the highest of those fixed versions
   (the lowest version that fixes all of them). Asked again at OSV.dev: a target that is itself severe is replaced by
   its own fix in the line (at most ``MAX_HOPS`` times), else nothing is installed for that package. A package with a
   severe advisory without such a fix is left to the mail and the lock of the application (stage 2).
2. A target that was tried before (``layout.attempts_file``) is not tried again: one attempt and one mail per target.
3. Build: enough free disk (``DISK_MARGIN``); copy the venv (``cp -a``) to ``venv.new``; give it to the service user;
   as the service user ``pip install --index-url https://pypi.org/simple/ --no-deps --only-binary=:all: <name>==<target>``
   for exactly the chosen packages (no pip configuration file, a wheel only: no build step runs code of the package)
   and ``pip check``; give it back to root; the installed versions are read back from the metadata; shebangs that pip
   wrote for the new path are set to the final path.
4. Check with the new venv as the service user: ``check --deploy --fail-level WARNING`` and the start lock
   ``migrate --check --database=default``.
5. Switch: record "in progress"; stop web, mail, importer and tasks; ``venv`` -> ``venv.prev``, ``venv.new`` -> ``venv``;
   start them; the login page must answer on the Unix socket of the instance's Gunicorn (``probe_login_page``). On any failure: stop, put the
   old venv back, start, probe again. A run that was killed in between is completed at the start of the next one.
6. While the portal is locked (12.6; checked again before every start) nothing is started; ``leg-unlock`` does that,
   and the new venv is kept (never a rollback to the vulnerable one).
7. One mail and one security event per package with a result (``security_update_report`` through
   ``leg-manage <instance>``).

Exit codes: 0 nothing to do or succeeded, 1 failed (old venv kept or restored), 3 another run (or leg-unlock) holds
the lock.
"""

import errno
import json
import os
import shutil
import stat
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parent))

import server_common  # noqa: E402

from leg_platform.vulnerabilities import advisories, lock  # noqa: E402

IN_PROGRESS = "_in_progress"
MAX_HOPS = 3
PROBE_SECONDS = 90
# Free space before the copy: twice the venv plus this margin (up to four copies exist for a moment, security review).
DISK_MARGIN = 512 * 1024 * 1024
INDEX_URL = "https://pypi.org/simple/"
CP = "/usr/bin/cp"
CHOWN = "/usr/bin/chown"
SYSTEMD_RUN = "/usr/bin/systemd-run"
# The results and step words that ``security_update_report`` accepts.
STEPS = ("disk", "copy", "install", "pip-check", "version", "check-deploy", "migrate-check", "switch", "login-page",
         "interrupted")


class UpdateFailed(Exception):
    """A step failed. ``step`` is a fixed word (never upstream text)."""

    def __init__(self, step):
        super().__init__(step)
        self.step = step


def plan(findings, accepted, packages):
    """{package: (installed, target, [advisory ids])} from the findings; packages with an unfixable severe advisory
    are left out (stage 2)."""
    by_package = {}
    for finding in findings:
        if not finding.severe or ({finding.advisory, *finding.aliases} & accepted):
            continue
        by_package.setdefault(finding.package, []).append(finding)
    chosen = {}
    for package, severe in sorted(by_package.items()):
        fixes = [f.line_fix for f in severe]
        if any(fix is None for fix in fixes):
            continue
        target = max(fixes, key=advisories.release)
        chosen[package] = (packages[package], target, sorted(f.advisory for f in severe))
    return chosen


def confirm_targets(chosen, accepted, finder):
    """Ask OSV.dev for each target; a target that is severe itself moves to its own fix in the line, at most
    ``MAX_HOPS`` times. Returns {package: (installed, target, advisories)} of the clean targets."""
    confirmed = {}
    for package, (installed, target, ids) in chosen.items():
        for _hop in range(MAX_HOPS):
            remaining = [
                f for f in finder({package: target})
                if f.severe and not ({f.advisory, *f.aliases} & accepted)
            ]
            if not remaining:
                confirmed[package] = (installed, target, ids)
                break
            fixes = [f.line_fix for f in remaining]
            if any(fix is None for fix in fixes):
                break
            target = max(fixes, key=advisories.release)
            if not advisories.same_line(installed, target):
                break
    return confirmed


def valid_target(package, installed, target):
    """The last gate before a value reaches pip: a strict package name and a plain later patch release."""
    return bool(advisories.PACKAGE_NAME.fullmatch(package) and advisories.same_line(installed, target))


def load_attempts(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_attempts(attempts, path):
    path = Path(path)
    temporary = path.with_name("." + path.name + ".tmp")
    temporary.write_text(json.dumps(attempts, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(temporary, path)


NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
IGNORED_XATTR_ERRORS = frozenset(
    code for code in (getattr(errno, name, None) for name in ("ENODATA", "ENOTSUP", "EOPNOTSUPP")) if code is not None
)


def fix_shebangs(venv_bin, built_prefix, final_prefix):
    """pip writes the interpreter path of the venv it runs in into new scripts: the built path becomes the final one.
    Only the first line, only an exact ``#!<built>/bin/python`` prefix. Reads bytes only; runs nothing; never follows
    a link (``O_NOFOLLOW``, security re-check L-A)."""
    old = f"#!{built_prefix}/bin/python".encode()
    new = f"#!{final_prefix}/bin/python".encode()
    for entry in Path(venv_bin).iterdir():
        if entry.is_symlink() or not entry.is_file():
            continue
        descriptor = os.open(entry, os.O_RDONLY | NOFOLLOW)
        with os.fdopen(descriptor, "rb") as handle:
            data = handle.read()
        first, newline, rest = data.partition(b"\n")
        if first.startswith(old):
            descriptor = os.open(entry, os.O_WRONLY | os.O_TRUNC | NOFOLLOW)
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(new + first[len(old):] + newline + rest)


def links_of(folder):
    """{relative path: link target} of every symbolic link below ``folder``."""
    found = {}
    for root, folders, files in os.walk(folder):
        for name in folders + files:
            path = os.path.join(root, name)
            if os.path.islink(path):
                found[os.path.relpath(path, folder)] = os.readlink(path)
    return found


def inspect_built(built, original):
    """What the service user left in the built venv, checked by root before it takes the venv back (security re-check
    L-A): no link that the original venv did not have with the same target (a link pointing into the venv itself is
    allowed), no hard link, no special file. Raises ``UpdateFailed("copy")``."""
    built = Path(built)
    allowed = links_of(original)
    # Where the links of the old venv really end (for example /usr/bin/python3.12): a new link may end there too.
    known_ends = {os.path.realpath(os.path.join(original, relative)) for relative in allowed}
    base_real = os.path.realpath(built)
    for root, folders, files in os.walk(built):
        for name in folders + files:
            path = os.path.join(root, name)
            relative = os.path.relpath(path, built)
            info = os.lstat(path)
            if stat.S_ISLNK(info.st_mode):
                target = os.readlink(path)
                if allowed.get(relative) == target:
                    continue
                # A new link: relative, without a ".." component (the kernel resolves ".." after each link of a
                # chain, path_resolution(7); security re-check L-D), and where it really ends (resolved by root, the
                # unit of the service user has ended) inside the venv or at an end of a link of the old venv.
                if os.path.isabs(target) or ".." in target.replace("\\", "/").split("/"):
                    raise UpdateFailed("copy")
                end = os.path.realpath(path)
                if os.path.commonpath([end, base_real]) != base_real and end not in known_ends:
                    raise UpdateFailed("copy")
            elif stat.S_ISREG(info.st_mode):
                if info.st_nlink > 1:
                    raise UpdateFailed("copy")
            elif not stat.S_ISDIR(info.st_mode):
                raise UpdateFailed("copy")


def tighten(built):
    """After the venv is root's again: no write for group and others, no setuid or setgid bit, no POSIX ACL (removed
    through the extended attributes, no tool needed); links are left alone (security re-check L-A)."""
    acls = ("system.posix_acl_access", "system.posix_acl_default")
    for root, folders, files in os.walk(built):
        for name in [*folders, *files, None]:
            path = root if name is None else os.path.join(root, name)
            if name is not None and name in folders:
                continue  # a folder is handled as ``root`` of its own walk step
            info = os.lstat(path)
            if stat.S_ISLNK(info.st_mode):
                continue
            os.chmod(path, stat.S_IMODE(info.st_mode) & ~0o6022)
            for attribute in acls if hasattr(os, "removexattr") else ():
                try:
                    os.removexattr(path, attribute, follow_symlinks=False)
                except OSError as error:
                    # No ACL there, or no ACL support: fine. Anything else stops the update (security re-check).
                    if error.errno not in IGNORED_XATTR_ERRORS:
                        raise UpdateFailed("copy") from error


def folder_size(path):
    total = 0
    for root, _folders, files in os.walk(path):
        for name in files:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                pass
    return total


def sandboxed(layout, arguments, writable=None, environment_file=True, socket_group=False):
    """A command as the service user of the instance in a transient unit (like ``leg-manage <instance> web``): never
    as root, never as the service user of another instance."""
    command = [
        SYSTEMD_RUN, "--quiet", "--wait", "--collect", "--pipe",
        f"--uid={layout.service_user}", f"--gid={layout.service_user}",
        f"--property=WorkingDirectory={layout.app.as_posix()}",
        "--property=NoNewPrivileges=yes", "--property=ProtectSystem=strict",
        "--property=ProtectHome=yes", "--property=PrivateTmp=yes",
        # No bind() on IP ports: a sandbox of one instance never takes the Gunicorn port of another (security review
        # of #59, M-1; systemd.resource-control(5)). Outgoing connections (OSV.dev, PyPI, the probe) are connect().
        "--property=SocketBindDeny=any",
        "--setenv=PYTHONDONTWRITEBYTECODE=1",
    ]
    if environment_file:
        command += [f"--property=EnvironmentFile={layout.environment_file.as_posix()}",
                    f"--property=StateDirectory={layout.state_name}", "--property=StateDirectoryMode=0700"]
    if writable:
        command.append(f"--property=ReadWritePaths={writable}")
    if socket_group:
        # Only the probe may connect to the Unix socket of this instance's Gunicorn (D-147): its group, nothing more.
        command.append(f"--property=SupplementaryGroups={layout.socket_group}")
    return command + list(arguments)


def as_service_user(layout, python, arguments, socket_group=False):
    """A manage.py call with ``python`` as the service user of the instance."""
    return sandboxed(layout, [str(python), "manage.py", *arguments], socket_group=socket_group)


def pip_as_service_user(layout, python, venv, arguments):
    """pip of the new venv as the service user, writable only there; no configuration file, no proxy settings."""
    return sandboxed(
        layout,
        ["/usr/bin/env", "-i", f"PIP_CONFIG_FILE={os.devnull}", "PATH=/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE=1",
         str(python), "-I", "-m", "pip", *arguments],
        writable=str(venv), environment_file=False,
    )


class Updater:
    def __init__(self, layout, runner=subprocess.run, finder=None, sleep=time.sleep, free_space=None):
        self.layout = layout
        self.runner = runner
        self.finder = finder or advisories.find
        self.sleep = sleep
        self.venv = Path(layout.venv)
        self.new = self.venv.with_name(self.venv.name + ".new")
        self.previous = self.venv.with_name(self.venv.name + ".prev")
        self.failed = self.venv.with_name(self.venv.name + ".failed")
        self.attempts_file = Path(layout.attempts_file)
        self.accepted_file = Path(layout.accepted_file)
        self.state = Path(layout.lock_state)
        self.free_space = free_space or (lambda path: shutil.disk_usage(path).free)

    def run(self, arguments):
        return server_common.run(arguments, self.runner)

    def must(self, arguments, step):
        if self.run(arguments) != 0:
            raise UpdateFailed(step)

    def locked(self):
        return os.path.lexists(self.state)

    # The steps -------------------------------------------------------------------------------------------------------

    def build(self, targets):
        for package, (installed, target, _ids) in targets.items():
            if not valid_target(package, installed, target):
                raise UpdateFailed("version")
        if os.path.lexists(self.new):
            shutil.rmtree(self.new)
        if self.free_space(self.venv.parent) < 2 * folder_size(self.venv) + DISK_MARGIN:
            raise UpdateFailed("disk")
        self.must([CP, "-a", "--", str(self.venv), str(self.new)], "copy")
        user = self.layout.service_user
        self.must([CHOWN, "-R", "--no-dereference", f"{user}:{user}", "--", str(self.new)], "copy")
        python = self.new / "bin" / "python"
        pins = [f"{package}=={target}" for package, (_installed, target, _ids) in sorted(targets.items())]
        self.must(
            pip_as_service_user(self.layout, python, self.new, [
                "install", "--isolated", "--no-input", "--disable-pip-version-check", "--no-cache-dir",
                "--index-url", INDEX_URL, "--no-deps", "--only-binary=:all:", "--", *pins,
            ]),
            "install",
        )
        self.must(pip_as_service_user(self.layout, python, self.new, ["check"]), "pip-check")
        inspect_built(self.new, self.venv)
        self.must([CHOWN, "-R", "--no-dereference", "root:root", "--", str(self.new)], "copy")
        tighten(self.new)
        installed = advisories.installed_packages([server_common.site_packages(self.new)])
        for package, (_installed, target, _ids) in targets.items():
            if installed.get(package) != target:
                raise UpdateFailed("version")
        fix_shebangs(self.new / "bin", self.new, self.venv)

    def check(self):
        python = self.new / "bin" / "python"
        self.must(as_service_user(self.layout, python, ["check", "--deploy", "--fail-level", "WARNING"]),
                  "check-deploy")
        self.must(as_service_user(self.layout, python, ["migrate", "--check", "--database=default"]), "migrate-check")

    def probe(self):
        python = self.venv / "bin" / "python"
        deadline = PROBE_SECONDS
        while deadline > 0:
            if self.run(as_service_user(self.layout, python, ["probe_login_page"], socket_group=True)) == 0:
                return True
            self.sleep(10)
            deadline -= 10
        return False

    def stop(self):
        self.run([server_common.SYSTEMCTL, "stop", *self.layout.stopped_units])

    def start_and_probe(self):
        """Start and probe unless the portal is locked now (then nothing starts; counted as fine)."""
        if self.locked():
            return True
        return self.run([server_common.SYSTEMCTL, "start", *self.layout.started_units]) == 0 and self.probe()

    def switch(self):
        if os.path.lexists(self.previous):
            shutil.rmtree(self.previous)
        os.rename(self.venv, self.previous)
        os.rename(self.new, self.venv)

    def roll_back(self):
        """Old venv back, start, probe. True when it runs again (or the portal is locked)."""
        try:
            self.stop()
            if os.path.lexists(self.failed):
                shutil.rmtree(self.failed)
            os.rename(self.venv, self.failed)
            os.rename(self.previous, self.venv)
        except OSError:
            return False
        return self.start_and_probe()

    def update(self, targets, attempts):
        """Returns (result, step): succeeded, installed-locked, failed (old venv kept), rolled-back or rollback-failed."""
        try:
            self.build(targets)
            self.check()
        except UpdateFailed as failure:
            shutil.rmtree(self.new, ignore_errors=True)
            return "failed", failure.step
        except (OSError, RuntimeError):
            shutil.rmtree(self.new, ignore_errors=True)
            return "failed", "copy"
        attempts[IN_PROGRESS] = {"targets": {p: list(t) for p, t in targets.items()}}
        save_attempts(attempts, self.attempts_file)
        if not self.locked():
            self.stop()
        try:
            self.switch()
            attempts[IN_PROGRESS]["phase"] = "switched"
            save_attempts(attempts, self.attempts_file)
        except OSError:
            # Nothing was renamed, or only the first rename: put the old venv back where it belongs.
            if not os.path.lexists(self.venv) and os.path.lexists(self.previous):
                os.rename(self.previous, self.venv)
            self.start_and_probe()
            return "failed", "switch"
        if self.locked():
            # Never back to the vulnerable venv while locked: leg-unlock starts the new one (security review L-2).
            return "installed-locked", ""
        if self.start_and_probe():
            return ("installed-locked", "") if self.locked() else ("succeeded", "")
        if self.locked():
            return "installed-locked", ""
        return ("rolled-back" if self.roll_back() else "rollback-failed"), "login-page"

    def recover(self, attempts):
        """Complete a run that was killed during the switch or the rollback (security review L-1)."""
        record = attempts.get(IN_PROGRESS)
        if not isinstance(record, dict):
            return None
        targets = {p: tuple(t) for p, t in (record.get("targets") or {}).items() if isinstance(t, list) and len(t) == 3}
        if not os.path.lexists(self.venv):
            # Killed between the two renames, or during the rollback: the old venv back.
            try:
                for candidate in (self.previous, self.failed):
                    if os.path.lexists(candidate):
                        os.rename(candidate, self.venv)
                        break
            except OSError:
                pass
            if not os.path.lexists(self.venv):
                result = "rollback-failed"
            else:
                result = "rolled-back" if self.start_and_probe() else "rollback-failed"
        elif record.get("phase") == "switched" or (
            # Killed between the switch and saving its phase: the new venv is live (security re-check).
            os.path.lexists(self.previous) and not os.path.lexists(self.new)
        ):
            # The fix is installed: probe it; only a failing probe rolls back (security re-check L-C).
            if self.locked():
                result = "installed-locked"
            elif self.start_and_probe():
                result = "installed-locked" if self.locked() else "succeeded"
            else:
                result = "rolled-back" if self.roll_back() else "rollback-failed"
        else:
            # Killed before the switch: the old venv is in place, nothing changed.
            shutil.rmtree(self.new, ignore_errors=True)
            self.start_and_probe()
            result = "failed"
        attempts.pop(IN_PROGRESS, None)
        self.finish(attempts, targets, result, "interrupted")
        return result

    def finish(self, attempts, targets, result, step):
        now = datetime.now(timezone.utc).isoformat()
        for package, (_installed, target, _ids) in targets.items():
            attempts[f"{package}=={target}"] = {"result": result, "step": step, "at": now}
        attempts.pop(IN_PROGRESS, None)
        save_attempts(attempts, self.attempts_file)
        self.report(targets, result, step)

    def report(self, targets, result, step):
        for package, (installed, target, ids) in sorted(targets.items()):
            arguments = server_common.leg_manage(self.layout, "security_update_report", result, package, installed,
                                                 target, *ids)
            if step:
                arguments += ["--step", step]
            self.run(arguments)

    def main(self, packages=None):
        attempts = load_attempts(self.attempts_file)
        recovered = self.recover(attempts)
        if recovered is not None:
            print(f"Completed an interrupted run: {recovered}.")
            return 0 if recovered in ("succeeded", "installed-locked") else 1
        packages = packages if packages is not None else advisories.installed_packages(
            [server_common.site_packages(self.venv)]
        )
        accepted = set(lock.accepted_advisories(self.accepted_file))
        try:
            findings = self.finder(packages)
            targets = confirm_targets(plan(findings, accepted, packages), accepted, self.finder)
        except advisories.CheckError as error:
            # The hourly check of the application mails a lasting failure (D-145).
            print(f"No update: {error}")
            return 0
        targets = {p: t for p, t in targets.items() if f"{p}=={t[1]}" not in attempts}
        if not targets:
            print("No update needed.")
            return 0
        result, step = self.update(targets, attempts)
        self.finish(attempts, targets, result, step)
        print(f"Update {result}" + (f" at {step}" if step else "") + ": "
              + ", ".join(f"{p} {t[0]} -> {t[1]}" for p, t in sorted(targets.items())))
        return 0 if result in ("succeeded", "installed-locked") else 1


def main(argv):
    layout = server_common.resolve_or_exit(argv)
    Path(layout.update_state_directory).mkdir(mode=0o700, exist_ok=True)
    with server_common.run_lock(layout.run_lock) as held:
        if not held:
            print(f"Another update run or leg-unlock of {layout.identifier} is active.")
            return 3
        return Updater(layout).main()


if __name__ == "__main__":
    server_common.require_root()
    raise SystemExit(main(sys.argv[1:]))
