"""The automatic patch update with rollback (D-145, stage 1; ``scripts/server/security_update.py``): the choice of the
target (same release line, all severe advisories fixed, re-asked at OSV.dev), one attempt per target, only the chosen
packages installed (wheel only, no dependencies, PyPI only) and never by root, the checks, the switch, the rollback,
the recovery of an interrupted run, the lock and the report. No command runs: the runner and the finder are recorded
stand-ins; the venv is a temporary folder."""

import json
import os
import shutil
import stat
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase, mock, skipUnless

from django.core import mail
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase as DjangoTestCase

from leg_platform import instance_layout
from leg_platform.accounts.models import LogNotificationSettings, SecurityEvent
from leg_platform.tests.test_server_scripts import load
from leg_platform.vulnerabilities import advisories

security_update = load("security_update")
server_common = security_update.server_common


def finding(package="django", installed="6.1.4", advisory="GHSA-aaaa-bbbb-cccc", score=9.8, fixed=("6.1.5",)):
    return advisories.Finding(package=package, installed=installed, advisory=advisory, aliases=("CVE-2026-0001",),
                              score=score, vector="", confidentiality_high=True, fixed=fixed)


class PlanTests(TestCase):
    PACKAGES = {"django": "6.1.4", "requests": "2.32.0"}

    def test_the_highest_line_fix_of_all_severe_advisories(self):
        chosen = security_update.plan(
            [finding(fixed=("6.1.5",)), finding(advisory="GHSA-2", fixed=("6.1.7", "6.2.1")),
             finding(advisory="GHSA-low", score=4.0, fixed=("6.1.9",))],
            set(), self.PACKAGES,
        )
        self.assertEqual(chosen, {"django": ("6.1.4", "6.1.7", ["GHSA-2", "GHSA-aaaa-bbbb-cccc"])})

    def test_no_update_when_one_severe_advisory_has_no_fix_in_the_line(self):
        chosen = security_update.plan([finding(), finding(advisory="GHSA-2", fixed=("6.2.0",))], set(), self.PACKAGES)
        self.assertEqual(chosen, {})

    def test_below_severe_and_accepted_are_never_installed(self):
        self.assertEqual(security_update.plan([finding(score=6.9)], set(), self.PACKAGES), {})
        self.assertEqual(security_update.plan([finding()], {"CVE-2026-0001"}, self.PACKAGES), {})

    def test_malicious_fixed_values_never_become_a_target(self):
        for value in ("--index-url=x", "1.0 @ file:///x", "-r/etc/x", "../x", "6.1.5\n", "6.1.5rc1", "6.1.5+x"):
            with self.subTest(value=value):
                self.assertEqual(security_update.plan([finding(fixed=(value,))], set(), self.PACKAGES), {})
        self.assertFalse(security_update.valid_target("-r/etc/x", "6.1.4", "6.1.5"))
        self.assertFalse(security_update.valid_target("django", "6.1.4", "6.1.5\n"))

    def test_a_target_that_is_severe_itself_moves_to_its_own_fix(self):
        def finder(packages):
            version = packages["django"]
            return [finding(installed=version, advisory="GHSA-new", fixed=("6.1.6",))] if version == "6.1.5" else []

        confirmed = security_update.confirm_targets({"django": ("6.1.4", "6.1.5", ["A"])}, set(), finder)
        self.assertEqual(confirmed, {"django": ("6.1.4", "6.1.6", ["A"])})

    def test_a_target_without_a_clean_fix_is_dropped(self):
        def finder(packages):
            return [finding(installed=packages["django"], advisory="GHSA-new", fixed=())]

        self.assertEqual(security_update.confirm_targets({"django": ("6.1.4", "6.1.5", ["A"])}, set(), finder), {})


class Runner:
    """Records the commands; ``fail`` maps a word of the command line to an exit code (or a list of codes)."""

    def __init__(self, test, fail=None, on_call=None, install_version=None):
        self.test = test
        self.calls = []
        self.fail = fail or {}
        self.on_call = on_call
        self.install_version = install_version

    def __call__(self, arguments, check=False, timeout=None):
        arguments = list(arguments)
        self.calls.append(arguments)
        if self.on_call:
            self.on_call(arguments)
        if arguments[0] == security_update.CP:
            shutil.copytree(arguments[-2], arguments[-1], symlinks=True)
        if "pip" in arguments and "install" in arguments:
            python = next(a for a in arguments if a.endswith("/bin/python") or a.endswith("\\bin\\python"))
            version = self.install_version or arguments[-1].split("==")[1]
            self.test.write_metadata(Path(python).parent.parent, "django", version)
        for word, code in self.fail.items():
            if word in arguments:
                if isinstance(code, list):
                    return SimpleNamespace(returncode=code.pop(0) if code else 0)
                return SimpleNamespace(returncode=code)
        return SimpleNamespace(returncode=0)

    def joined(self):
        return [" ".join(call) for call in self.calls]


class UpdaterBase(TestCase):
    """The instance ``stage`` below a temporary folder (D-147); ``self.folder`` is its code folder, where the venv
    and its siblings (``venv.new``, ``venv.prev``, ``venv.failed``) live."""

    def setUp(self):
        top = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, top, True)
        self.layout = instance_layout.layout("stage", root=top)
        self.other = instance_layout.layout("production", root=top)
        self.folder = self.layout.base
        self.venv = self.layout.venv
        (self.venv / "bin").mkdir(parents=True)
        self.write_metadata(self.venv, "django", "6.1.4")
        self.layout.update_state_directory.mkdir(parents=True)
        self.layout.lock_directory.mkdir(parents=True)
        self.attempts = self.layout.attempts_file
        self.state = self.layout.lock_state
        self.accepted = self.layout.accepted_file

    def write_metadata(self, venv, name, version):
        site = Path(venv) / "lib" / "python3.12" / "site-packages"
        for old in site.glob(f"{name}-*.dist-info") if site.exists() else []:
            shutil.rmtree(old)
        info = site / f"{name}-{version}.dist-info"
        info.mkdir(parents=True, exist_ok=True)
        (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n", encoding="utf-8")

    def updater(self, runner, findings=None, free_space=None):
        findings = findings if findings is not None else [finding()]

        def finder(packages):
            return [f for f in findings if packages.get(f.package) == f.installed]

        return security_update.Updater(
            self.layout, runner=runner, finder=finder, sleep=lambda seconds: None,
            free_space=free_space or (lambda path: 10**12),
        )

    def installed(self, venv=None):
        return advisories.installed_packages([server_common.site_packages(venv or self.venv)])


class UpdaterTests(UpdaterBase):
    def test_success_installs_only_the_target_as_the_service_user_and_reports(self):
        runner = Runner(self)
        self.assertEqual(self.updater(runner).main(), 0)
        self.assertEqual(self.installed()["django"], "6.1.5")
        self.assertEqual(self.installed(self.folder / "venv.prev")["django"], "6.1.4")
        install = next(call for call in runner.calls if "pip" in call and "install" in call)
        self.assertEqual(install[-1], "django==6.1.5")
        self.assertEqual(install[-2], "--")
        for flag in ("--no-deps", "--only-binary=:all:", "--isolated", "--no-cache-dir", "-I"):
            self.assertIn(flag, install)
        self.assertEqual(install[install.index("--index-url") + 1], "https://pypi.org/simple/")
        self.assertIn("PIP_CONFIG_FILE=" + __import__("os").devnull, install)
        self.assertNotIn("--upgrade", install)
        joined = runner.joined()
        self.assertTrue(any("check --deploy --fail-level WARNING" in line for line in joined))
        self.assertTrue(any("migrate --check --database=default" in line for line in joined))
        self.assertTrue(any("probe_login_page" in line for line in joined))
        self.assertTrue(any("security_update_report succeeded django 6.1.4 6.1.5 GHSA-aaaa-bbbb-cccc" in line
                            for line in joined))
        attempts = json.loads(self.attempts.read_text())
        self.assertEqual(attempts["django==6.1.5"]["result"], "succeeded")
        self.assertNotIn(security_update.IN_PROGRESS, attempts)

    def test_no_code_of_the_new_venv_runs_as_root(self):
        """Security review of #51, M-1: every command that runs the new venv's Python is a sandboxed unit of the
        service user; root runs only cp, chown, systemctl and systemd-run itself."""
        runner = Runner(self)
        self.updater(runner).main()
        for call in runner.calls:
            uses_python = any(part.endswith("/bin/python") or part.endswith("\\bin\\python") for part in call)
            if uses_python:
                self.assertEqual(call[0], security_update.SYSTEMD_RUN, call)
                self.assertIn("--uid=leg-platform-stage", call)
            else:
                self.assertIn(call[0], (security_update.CP, security_update.CHOWN, server_common.SYSTEMCTL,
                                        server_common.LEG_MANAGE), call)
        chowns = [call for call in runner.calls if call[0] == security_update.CHOWN]
        self.assertIn("leg-platform-stage:leg-platform-stage", chowns[0])
        self.assertIn("root:root", chowns[1])
        install_index = next(i for i, call in enumerate(runner.calls) if "install" in call and "pip" in call)
        check_index = next(i for i, call in enumerate(runner.calls) if "check" in call and "pip" in call)
        root_index = runner.calls.index(chowns[1])
        self.assertLess(install_index, root_index)
        self.assertLess(check_index, root_index)

    def test_a_target_is_tried_once(self):
        self.updater(Runner(self, fail={"check": 1})).main()
        runner = Runner(self)
        self.assertEqual(self.updater(runner).main(), 0)
        self.assertEqual(runner.calls, [])

    def test_a_failed_check_keeps_the_old_venv_and_never_stops_a_service(self):
        runner = Runner(self, fail={"migrate": 1})
        self.assertEqual(self.updater(runner).main(), 1)
        self.assertEqual(self.installed()["django"], "6.1.4")
        self.assertFalse((self.folder / "venv.new").exists())
        self.assertFalse(any(call[:2] == [server_common.SYSTEMCTL, "stop"] for call in runner.calls))
        self.assertTrue(any("--step migrate-check" in line for line in runner.joined()))

    def test_a_failed_install_reports_the_step(self):
        runner = Runner(self, fail={"--only-binary=:all:": 1})
        self.assertEqual(self.updater(runner).main(), 1)
        self.assertTrue(any("security_update_report failed" in line and "--step install" in line
                            for line in runner.joined()))

    def test_a_version_mismatch_fails(self):
        runner = Runner(self, install_version="6.1.6")
        self.assertEqual(self.updater(runner).main(), 1)
        self.assertEqual(self.installed()["django"], "6.1.4")
        self.assertTrue(any("--step version" in line for line in runner.joined()))

    def test_too_little_disk_space_runs_nothing(self):
        runner = Runner(self)
        self.assertEqual(self.updater(runner, free_space=lambda path: 1).main(), 1)
        self.assertFalse(any(call[0] == security_update.CP for call in runner.calls))
        self.assertTrue(any("--step disk" in line for line in runner.joined()))

    def test_no_login_page_rolls_back(self):
        # The probe of the new venv fails every time; after the rollback the old one answers.
        runner = Runner(self, fail={"probe_login_page": [1] * 9 + [0]})
        self.assertEqual(self.updater(runner).main(), 1)
        self.assertEqual(self.installed()["django"], "6.1.4")
        self.assertEqual(self.installed(self.folder / "venv.failed")["django"], "6.1.5")
        self.assertTrue(any("security_update_report rolled-back" in line for line in runner.joined()))

    def test_a_failed_rollback_is_reported(self):
        runner = Runner(self, fail={"probe_login_page": 1})
        self.assertEqual(self.updater(runner).main(), 1)
        self.assertTrue(any("security_update_report rollback-failed" in line for line in runner.joined()))

    def test_a_rename_error_in_the_switch_keeps_the_old_venv(self):
        runner = Runner(self)
        real_rename = security_update.os.rename
        calls = []

        def rename(source, target):
            calls.append(target)
            if len(calls) == 2:
                raise OSError("busy")
            return real_rename(source, target)

        with mock.patch.object(security_update.os, "rename", side_effect=rename):
            self.assertEqual(self.updater(runner).main(), 1)
        self.assertEqual(self.installed()["django"], "6.1.4")
        self.assertTrue(any("--step switch" in line for line in runner.joined()))

    def test_while_locked_it_installs_but_starts_nothing(self):
        self.state.write_text("{}", encoding="utf-8")
        runner = Runner(self)
        self.assertEqual(self.updater(runner).main(), 0)
        self.assertEqual(self.installed()["django"], "6.1.5")
        self.assertFalse(any(call[0] == server_common.SYSTEMCTL for call in runner.calls))
        self.assertTrue(any("installed-locked" in line for line in runner.joined()))

    def test_a_lock_that_appears_during_the_run_keeps_the_new_venv(self):
        """Security review of #51, L-2: no rollback to the vulnerable venv while locked, nothing started."""
        def on_call(arguments):
            if arguments[:2] == [server_common.SYSTEMCTL, "stop"]:
                self.state.write_text("{}", encoding="utf-8")

        runner = Runner(self, on_call=on_call)
        self.assertEqual(self.updater(runner).main(), 0)
        self.assertEqual(self.installed()["django"], "6.1.5")
        self.assertFalse(any(call[:2] == [server_common.SYSTEMCTL, "start"] for call in runner.calls))
        self.assertTrue(any("installed-locked" in line for line in runner.joined()))

    def test_nothing_to_do_runs_nothing(self):
        runner = Runner(self)
        self.assertEqual(self.updater(runner, findings=[finding(score=5.0)]).main(), 0)
        self.assertEqual(runner.calls, [])

    def test_a_failed_check_of_osv_runs_nothing(self):
        def broken(packages):
            raise advisories.CheckError("down")

        runner = Runner(self)
        updater = security_update.Updater(self.layout, runner=runner, finder=broken)
        self.assertEqual(updater.main(), 0)
        self.assertEqual(runner.calls, [])

    def test_shebangs_of_the_built_venv_point_to_the_final_path(self):
        built, final = self.folder / "venv.new", self.folder / "venv"
        (built / "bin").mkdir(parents=True)
        script = built / "bin" / "django-admin"
        script.write_bytes(f"#!{built}/bin/python3\nimport x\n".encode())
        other = built / "bin" / "other"
        other.write_bytes(b"#!/usr/bin/env python3\n")
        security_update.fix_shebangs(built / "bin", built, final)
        self.assertEqual(script.read_bytes(), f"#!{final}/bin/python3\nimport x\n".encode())
        self.assertEqual(other.read_bytes(), b"#!/usr/bin/env python3\n")


class BuiltVenvTests(UpdaterBase):
    """Security re-check L-A: what the service user left in the built venv is checked before root takes it back."""

    def built(self):
        built = self.folder / "venv.new"
        shutil.copytree(self.venv, built, symlinks=True)
        return built

    @skipUnless(hasattr(os, "symlink") and os.name == "posix", "symbolic links need POSIX")
    def test_a_link_out_of_the_venv_is_refused(self):
        built = self.built()
        os.symlink("/etc/shadow", built / "bin" / "evil")
        with self.assertRaises(security_update.UpdateFailed) as caught:
            security_update.inspect_built(built, self.venv)
        self.assertEqual(caught.exception.step, "copy")

    @skipUnless(hasattr(os, "symlink") and os.name == "posix", "symbolic links need POSIX")
    def test_links_of_the_original_and_inside_the_venv_are_allowed(self):
        os.symlink("/usr/bin/python3", self.venv / "bin" / "python3")
        built = self.built()
        os.symlink("python3", built / "bin" / "python")
        security_update.inspect_built(built, self.venv)

    @skipUnless(hasattr(os, "symlink") and os.name == "posix", "symbolic links need POSIX")
    def test_a_chain_through_a_dot_link_with_dot_dot_is_refused(self):
        """Security re-check L-D: the text looks inside, the kernel resolves ".." after each link."""
        built = self.built()
        lib = built / "lib"
        os.symlink(".", lib / "c")
        os.symlink("c/c/c/c/c/../../../../../../outside.pth", lib / "x")
        with self.assertRaises(security_update.UpdateFailed):
            security_update.inspect_built(built, self.venv)

    @skipUnless(hasattr(os, "symlink") and os.name == "posix", "symbolic links need POSIX")
    def test_a_new_link_with_dot_dot_is_refused_also_inside(self):
        built = self.built()
        os.symlink("../bin", built / "lib" / "up")
        with self.assertRaises(security_update.UpdateFailed):
            security_update.inspect_built(built, self.venv)

    @skipUnless(hasattr(os, "symlink") and os.name == "posix", "symbolic links need POSIX")
    def test_a_dot_link_alone_stays_inside(self):
        built = self.built()
        os.symlink(".", built / "lib" / "c")
        security_update.inspect_built(built, self.venv)

    def test_acl_errors_other_than_no_acl_stop_the_update(self):
        built = self.built()
        import errno

        def refused(path, attribute, follow_symlinks=False):
            raise OSError(errno.EACCES, "denied")

        def none(path, attribute, follow_symlinks=False):
            raise OSError(getattr(errno, "ENODATA", errno.ENOENT), "no data")

        with mock.patch.object(security_update.os, "removexattr", side_effect=refused, create=True):
            with self.assertRaises(security_update.UpdateFailed):
                security_update.tighten(built)
        if getattr(errno, "ENODATA", None) is not None:
            with mock.patch.object(security_update.os, "removexattr", side_effect=none, create=True):
                security_update.tighten(built)

    @skipUnless(hasattr(os, "link") and os.name == "posix", "hard links need POSIX")
    def test_a_hard_link_is_refused(self):
        built = self.built()
        outside = self.folder / "outside.txt"
        outside.write_text("x", encoding="utf-8")
        os.link(outside, built / "bin" / "linked")
        with self.assertRaises(security_update.UpdateFailed):
            security_update.inspect_built(built, self.venv)

    @skipUnless(os.name == "posix", "POSIX modes")
    def test_write_bits_for_others_and_setuid_are_removed(self):
        built = self.built()
        script = built / "bin" / "tool"
        script.write_text("x", encoding="utf-8")
        os.chmod(script, 0o4777)
        security_update.tighten(built)
        self.assertEqual(stat.S_IMODE(os.lstat(script).st_mode), 0o755)

    @skipUnless(hasattr(os, "symlink") and os.name == "posix", "symbolic links need POSIX")
    def test_shebang_fixing_never_follows_a_link(self):
        built = self.folder / "venv.new"
        (built / "bin").mkdir(parents=True)
        target = self.folder / "target"
        content = f"#!{built}/bin/python".encode() + b"\n"
        target.write_bytes(content)
        os.symlink(target, built / "bin" / "linked")
        security_update.fix_shebangs(built / "bin", built, self.venv)
        self.assertEqual(target.read_bytes(), content)


class RecoveryTests(UpdaterBase):
    """Security review of #51, L-1: a run killed during the switch is completed by the next one."""

    def interrupted(self):
        targets = {"django": ["6.1.4", "6.1.5", ["GHSA-aaaa-bbbb-cccc"]]}
        self.attempts.write_text(json.dumps({security_update.IN_PROGRESS: {"targets": targets}}), encoding="utf-8")

    def test_a_missing_venv_is_restored_from_the_previous_one(self):
        self.interrupted()
        security_update.os.rename(self.venv, self.folder / "venv.prev")
        (self.folder / "venv.new").mkdir()
        runner = Runner(self)
        self.assertEqual(self.updater(runner).main(), 1)
        self.assertEqual(self.installed()["django"], "6.1.4")
        joined = runner.joined()
        self.assertTrue(any("security_update_report rolled-back" in line and "--step interrupted" in line
                            for line in joined))
        attempts = json.loads(self.attempts.read_text())
        self.assertNotIn(security_update.IN_PROGRESS, attempts)
        self.assertEqual(attempts["django==6.1.5"]["step"], "interrupted")

    def test_after_the_switch_the_installed_fix_is_probed_not_rolled_back(self):
        """Security re-check L-C."""
        targets = {"django": ["6.1.4", "6.1.5", ["GHSA-aaaa-bbbb-cccc"]]}
        self.attempts.write_text(json.dumps({security_update.IN_PROGRESS: {"targets": targets, "phase": "switched"}}),
                                 encoding="utf-8")
        shutil.copytree(self.venv, self.folder / "venv.prev")
        self.write_metadata(self.venv, "django", "6.1.5")
        runner = Runner(self)
        self.assertEqual(self.updater(runner).main(), 0)
        self.assertEqual(self.installed()["django"], "6.1.5")
        self.assertTrue(any("security_update_report succeeded" in line for line in runner.joined()))

    def test_killed_before_the_phase_was_saved_counts_as_switched(self):
        """Security re-check: venv.prev there and venv.new gone means the switch happened."""
        self.interrupted()
        shutil.copytree(self.venv, self.folder / "venv.prev")
        self.write_metadata(self.venv, "django", "6.1.5")
        runner = Runner(self)
        self.assertEqual(self.updater(runner).main(), 0)
        self.assertEqual(self.installed()["django"], "6.1.5")
        self.assertTrue(any("security_update_report succeeded" in line for line in runner.joined()))

    def test_after_the_switch_a_failing_probe_rolls_back(self):
        targets = {"django": ["6.1.4", "6.1.5", ["GHSA-aaaa-bbbb-cccc"]]}
        self.attempts.write_text(json.dumps({security_update.IN_PROGRESS: {"targets": targets, "phase": "switched"}}),
                                 encoding="utf-8")
        shutil.copytree(self.venv, self.folder / "venv.prev")
        self.write_metadata(self.venv, "django", "6.1.5")
        runner = Runner(self, fail={"probe_login_page": [1] * 9 + [0]})
        self.assertEqual(self.updater(runner).main(), 1)
        self.assertEqual(self.installed()["django"], "6.1.4")
        self.assertTrue(any("security_update_report rolled-back" in line for line in runner.joined()))

    def test_before_the_switch_the_old_venv_stays(self):
        targets = {"django": ["6.1.4", "6.1.5", ["GHSA-aaaa-bbbb-cccc"]]}
        self.attempts.write_text(json.dumps({security_update.IN_PROGRESS: {"targets": targets}}), encoding="utf-8")
        (self.folder / "venv.new").mkdir()
        runner = Runner(self)
        self.assertEqual(self.updater(runner).main(), 1)
        self.assertFalse((self.folder / "venv.new").exists())
        self.assertTrue(any("security_update_report failed" in line for line in runner.joined()))

    def test_nothing_left_to_restore_is_reported(self):
        self.interrupted()
        shutil.rmtree(self.venv)
        runner = Runner(self)
        self.assertEqual(self.updater(runner).main(), 1)
        self.assertTrue(any("security_update_report rollback-failed" in line for line in runner.joined()))


class ReportCommandTests(DjangoTestCase):
    def setUp(self):
        LogNotificationSettings.objects.update_or_create(pk=1, defaults={"email": "security.admin@example.org"})

    def test_success_is_recorded_and_mailed(self):
        call_command("security_update_report", "succeeded", "django", "6.1.4", "6.1.5", "GHSA-aaaa-bbbb-cccc")
        event = SecurityEvent.objects.get(event=SecurityEvent.Event.SECURITY_UPDATE_SUCCEEDED)
        self.assertTrue(event.long_retention)
        self.assertEqual(len(mail.outbox), 1)
        for text in ("django", "6.1.4", "6.1.5", "GHSA-aaaa-bbbb-cccc"):
            self.assertIn(text, mail.outbox[0].body)

    def test_every_step_has_words_in_the_mail(self):
        from leg_platform.accounts.management.commands import security_update_report

        for step in security_update_report.STEPS:
            if not step:
                continue
            with self.subTest(step=step):
                mail.outbox.clear()
                call_command("security_update_report", "failed", "django", "6.1.4", "6.1.5", "GHSA-a", "--step", step)
                self.assertNotIn(f"({step})", mail.outbox[0].body)
                self.assertNotIn(f": {step}.", mail.outbox[0].body)

    def test_a_failure_is_recorded(self):
        call_command("security_update_report", "failed", "django", "6.1.4", "6.1.5", "GHSA-a", "--step", "install")
        self.assertTrue(SecurityEvent.objects.filter(event=SecurityEvent.Event.SECURITY_UPDATE_FAILED).exists())
        self.assertEqual(len(mail.outbox), 1)

    def test_arguments_outside_the_patterns_are_refused(self):
        for arguments in (
            ("succeeded", "Django;rm", "6.1.4", "6.1.5", "GHSA-a"),
            ("succeeded", "django", "6.1.4", "6.2.0", "GHSA-a"),
            ("succeeded", "django", "6.1.4", "6.1.5", "../x"),
            ("succeeded", "django\n", "6.1.4", "6.1.5", "GHSA-a"),
            ("succeeded", "django", "6.1.4", "6.1.5", "GHSA-a\n"),
        ):
            with self.subTest(arguments=arguments), self.assertRaises(CommandError):
                call_command("security_update_report", *arguments)
        self.assertFalse(SecurityEvent.objects.exists())

    def test_an_unknown_result_or_step_is_refused(self):
        with self.assertRaises(CommandError):
            call_command("security_update_report", "great", "django", "6.1.4", "6.1.5", "GHSA-a")
        with self.assertRaises(CommandError):
            call_command("security_update_report", "failed", "django", "6.1.4", "6.1.5", "GHSA-a", "--step", "x")


class ProbeTests(TestCase):
    def test_200_passes_and_anything_else_fails(self):
        from leg_platform.accounts.management.commands import probe_login_page

        for status, ok in ((200, True), (302, False), (500, False)):
            connection = mock.Mock()
            connection.getresponse.return_value = SimpleNamespace(status=status)
            with self.subTest(status=status), mock.patch.object(
                probe_login_page, "UnixHTTPConnection", return_value=connection
            ):
                if ok:
                    call_command("probe_login_page")
                else:
                    with self.assertRaises(CommandError):
                        call_command("probe_login_page")
                headers = connection.request.call_args.kwargs["headers"]
                self.assertEqual(headers["X-Forwarded-Proto"], "https")
                self.assertEqual(connection.request.call_args.args[0], "GET")

    def test_the_socket_is_the_one_of_this_instance(self):
        # D-147 (owner decision 2026-12-21): a Unix socket per instance, never a TCP port.
        from django.test import override_settings

        from leg_platform import instance_layout
        from leg_platform.accounts.management.commands import probe_login_page

        layout = instance_layout.layout("stage")
        connection = mock.Mock()
        connection.getresponse.return_value = SimpleNamespace(status=200)
        with override_settings(INSTANCE_LAYOUT=layout), mock.patch.object(
            probe_login_page, "UnixHTTPConnection", return_value=connection
        ) as opened:
            call_command("probe_login_page")
        self.assertEqual(opened.call_args.args[0], layout.web_socket)
        self.assertEqual(layout.web_socket.as_posix(), "/run/leg-platform-web-stage.sock")

    def test_a_missing_socket_fails(self):
        from leg_platform.accounts.management.commands import probe_login_page

        connection = probe_login_page.UnixHTTPConnection("/nonexistent/leg-platform-web-x.sock")
        if not hasattr(probe_login_page.socket, "AF_UNIX"):
            self.skipTest("no AF_UNIX on this platform")
        with self.assertRaises(OSError):
            connection.connect()


class OneInstanceUpdateTests(UpdaterBase):
    """D-147: the update of one instance acts on its own venv, attempts file, units, service user, environment file and
    state folder only; the other instance is never named."""

    def test_the_update_names_only_its_own_instance(self):
        runner = Runner(self)
        self.assertEqual(self.updater(runner).main(), 0)
        for call in runner.calls:
            self.assertFalse(any("production" in str(word) for word in call), call)
        joined = runner.joined()
        self.assertTrue(any("leg-platform-web@stage.service" in line for line in joined))
        sandboxed = [call for call in runner.calls if call[0] == security_update.SYSTEMD_RUN]
        self.assertTrue(sandboxed)
        probes = [call for call in sandboxed if "probe_login_page" in call]
        self.assertTrue(probes)
        for call in sandboxed:
            # Only the probe gets the group of the socket of this instance (D-147).
            self.assertEqual("--property=SupplementaryGroups=leg-web-stage" in call, call in probes, call)
        for call in sandboxed:
            self.assertIn("--uid=leg-platform-stage", call)
            # Security review of #59, M-1: no sandbox may bind an IP port (the Gunicorn port of another instance).
            self.assertIn("--property=SocketBindDeny=any", call)
            self.assertIn(f"--property=WorkingDirectory={self.layout.app.as_posix()}", call)
        with_env = [call for call in sandboxed if any(part.startswith("--property=EnvironmentFile=") for part in call)]
        for call in with_env:
            self.assertIn(f"--property=EnvironmentFile={self.layout.environment_file.as_posix()}", call)
            self.assertIn("--property=StateDirectory=leg-platform-stage", call)
            self.assertIn("--property=StateDirectoryMode=0700", call)
        reports = [call for call in runner.calls if "security_update_report" in call]
        self.assertEqual(reports[0][:3], [server_common.LEG_MANAGE, "stage", "web"])
        self.assertTrue(self.attempts.exists())
        self.assertFalse(self.other.attempts_file.exists())
        self.assertFalse(self.other.venv.exists())

    def test_the_lock_of_the_other_instance_does_not_hold_this_update(self):
        self.other.lock_directory.mkdir(parents=True)
        self.other.lock_state.write_text("{}", encoding="utf-8")
        runner = Runner(self)
        self.assertEqual(self.updater(runner).main(), 0)
        self.assertTrue(any(call[:2] == [server_common.SYSTEMCTL, "start"] for call in runner.calls))

    def test_the_main_entry_refuses_an_unregistered_or_invalid_instance(self):
        for argv in ([], ["../etc"], ["nosuchinstance"]):
            with self.subTest(argv=argv), self.assertRaises(SystemExit) as raised:
                security_update.main(argv)
            self.assertEqual(raised.exception.code, 2)

