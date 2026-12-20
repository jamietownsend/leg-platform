"""The import page and the import error log (D-121): superusers only for the log, one action per block, the errors open
until a later success of the same source, the notice of import errors (no reason text in the mail), and the progress of
a running import (last progress, stall warning after ten minutes, no percentage without a known total)."""

import tempfile
import zipfile
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.contrib.auth.models import Permission
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from leg_platform import log_menu
from leg_platform.accounts import mail_queue
from leg_platform.accounts.models import LogNotificationSettings, MailJob
from leg_platform.accounts.tests.helpers import VerifiedClient, create_active_user
from leg_platform.addresses import importer, jobs, status
from leg_platform.addresses.progress import Progress, count_rows
from leg_platform.addresses.models import ImportLogEntry, ImportRequest

ZURICH = ZoneInfo("Europe/Zurich")
NOW = datetime(2026, 10, 26, 10, 0, tzinfo=ZURICH)
TOKEN = "11111111-2222-3333-4444-555555555555"
REASON = "Missing EGID column."
SENDER = "leg_platform.accounts.emails._deliver"


class ImportLogBase(TestCase):
    databases = {"default", "addresses"}

    def setUp(self):
        self.superuser = create_active_user("import.superuser@example.org")
        self.superuser.set_privileges(is_staff=True, is_superuser=True)
        self.staff = create_active_user("import.staff@example.org")
        self.staff.set_privileges(is_staff=True, is_superuser=False)
        self.staff.user_permissions.add(Permission.objects.get(codename="request_directory_import"))

    def client_for(self, user):
        client = VerifiedClient()
        client.force_login(user)
        return client

    def failed_run(self, source=ImportRequest.Source.ADDRESS, reason=REASON):
        """A failed run of ``source`` through the job functions (the claim is ours: the row carries the token)."""
        ImportRequest.objects.update_or_create(pk=1, defaults={
            "claim_token": TOKEN, "state": ImportRequest.State.RUNNING, "source": source,
            "started_at": NOW, "heartbeat_at": NOW, "phase": "downloading",
        })
        claimed = SimpleNamespace(source=source, token=TOKEN, manual=True)
        jobs.record_failure(claimed, importer.ImportFailure(reason))
        return claimed

    def successful_run(self, source=ImportRequest.Source.ADDRESS):
        ImportRequest.objects.update_or_create(pk=1, defaults={
            "claim_token": TOKEN, "state": ImportRequest.State.RUNNING, "source": source, "started_at": NOW,
            "heartbeat_at": NOW,
        })
        claimed = SimpleNamespace(source=source, token=TOKEN, manual=True)
        jobs.record_success(claimed, 3)


class ImportLogAccessTests(ImportLogBase):
    def test_superuser_sees_the_import_log_section_as_text(self):
        self.failed_run()
        response = self.client_for(self.superuser).get(reverse("admin:addresses_importrequest_changelist"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="import-log-table"')
        self.assertContains(response, 'class="import-log-reason"')

        section = response.content.decode("utf-8")
        section = section[section.index('id="import-log"'):]
        self.assertEqual(section.count('class="import-log-time"'), 1)  # one line per entry
        self.assertNotIn("<h3", section)
        self.assertEqual(ImportLogEntry.objects.count(), 1)

    def test_the_old_log_url_redirects_to_the_section_for_superusers(self):
        # Review item 10: the Location is the import page and its section, and the section is there.
        self.failed_run()
        response = self.client_for(self.superuser).get(reverse("admin:addresses_importrequest_log"))
        target = reverse("admin:addresses_importrequest_changelist") + "#import-log"
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], target)
        page = self.client_for(self.superuser).get(reverse("admin:addresses_importrequest_changelist"))
        self.assertIn('id="import-log"', page.content.decode())

    def test_staff_with_the_directory_right_is_refused_on_the_log_and_its_download(self):
        self.failed_run()
        client = self.client_for(self.staff)
        self.assertEqual(client.get(reverse("admin:addresses_importrequest_log")).status_code, 403)
        for source in ("all", "address", "plant", "transformer"):
            with self.subTest(source=source):
                url = reverse("admin:addresses_importrequest_log_download", kwargs={"source": source})
                self.assertEqual(client.get(url).status_code, 403)

    def test_the_download_is_text_and_redacted_for_the_superuser(self):
        self.failed_run(reason=REASON)
        url = reverse("admin:addresses_importrequest_log_download", kwargs={"source": "all"})
        response = self.client_for(self.superuser).get(url)
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/plain", response["Content-Type"])
        lines = b"".join(response.streaming_content).decode("utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(len(lines[0].split("	")), 4)

    def test_the_import_log_section_is_for_the_superuser_only(self):
        self.failed_run()
        self.assertContains(self.client_for(self.superuser).get(reverse("admin:addresses_importrequest_changelist")), 'id="import-log"')
        self.assertNotContains(self.client_for(self.staff).get(reverse("admin:addresses_importrequest_changelist")), 'id="import-log"')


class ImportErrorStateTests(ImportLogBase):
    def test_a_failed_run_opens_an_error_with_source_and_fixed_reason(self):
        self.failed_run()
        entry = ImportLogEntry.objects.get()
        self.assertEqual(entry.source, ImportRequest.Source.ADDRESS)
        self.assertEqual(entry.reason, REASON)
        self.assertIsNone(entry.cleared_at)

    def test_a_later_success_of_the_same_source_clears_only_that_source(self):
        self.failed_run(ImportRequest.Source.ADDRESS)
        self.failed_run(ImportRequest.Source.PLANT, reason=REASON)
        self.successful_run(ImportRequest.Source.ADDRESS)
        self.assertIsNotNone(ImportLogEntry.objects.get(source=ImportRequest.Source.ADDRESS).cleared_at)
        self.assertIsNone(ImportLogEntry.objects.get(source=ImportRequest.Source.PLANT).cleared_at)


class ImportReasonTranslationTests(TestCase):
    """Every stored reason is translated by the dynamic ``gettext(row.reason)`` of the log page (``admin.py``): the msgids
    cannot be found by makemessages and must stay in the catalogues (locale notes, D-101)."""

    def test_every_storable_reason_has_a_translation_in_every_language(self):
        from django.utils import translation

        reasons = (
            set(jobs.SAFE_FAILURES) | set(jobs.PLANT_FAILURES) | set(jobs.TRANSFORMER_FAILURES)
            | {jobs.UNEXPECTED_FAILURE, *jobs.INTERRUPTIONS, jobs.UNCHANGED_TEXT}
        )
        for language in ("de-ch", "fr", "it"):
            with translation.override(language):
                missing = sorted(text for text in reasons if translation.gettext(text) == text)
            self.assertEqual(missing, [], language)


class ImportNoticeTests(ImportLogBase):
    def setUp(self):
        super().setUp()
        LogNotificationSettings.objects.update_or_create(pk=1, defaults={
            "enabled": True, "email": "notice.target@example.org",
        })

    def test_an_import_error_queues_one_mail_without_the_reason(self):
        self.failed_run()
        self.assertEqual(log_menu.notify_log_events(NOW), 1)
        with patch(SENDER) as deliver:
            done, failed = mail_queue.process_pending()
        self.assertEqual((done, failed), (1, 0))
        address, subject, body = deliver.call_args.args
        self.assertEqual(address, "notice.target@example.org")
        self.assertIn("| error |", body)
        self.assertNotIn(REASON, body)
        self.assertNotIn("Missing", body)
        self.assertNotIn("EGID", body)

    def test_no_mail_when_disabled_or_when_the_error_tick_is_off(self):
        self.failed_run()
        LogNotificationSettings.objects.filter(pk=1).update(enabled=False)
        self.assertEqual(log_menu.notify_log_events(NOW), 0)
        LogNotificationSettings.objects.filter(pk=1).update(
            enabled=True, notify_error=False,
        )
        self.assertEqual(log_menu.notify_log_events(NOW + timedelta(hours=2)), 0)
        self.assertFalse(MailJob.objects.filter(kind=MailJob.Kind.LOG_NOTIFICATION).exists())

    def test_one_mail_per_source_and_hour(self):
        self.failed_run()
        self.assertEqual(log_menu.notify_log_events(NOW), 1)
        self.failed_run()
        self.assertEqual(log_menu.notify_log_events(NOW + timedelta(minutes=5)), 0)
        self.assertEqual(log_menu.suppressed_counts(), {"import": 1})


class ImportPageLayoutTests(ImportLogBase):
    def test_one_start_button_per_source_plus_update_all(self):
        response = self.client_for(self.staff).get(reverse("admin:addresses_importrequest_changelist"))
        html = response.content.decode("utf-8")
        self.assertEqual(html.count('class="import-start"'), 3)
        self.assertEqual(html.count('id="import-start-all"'), 1)
        # Only the forms of the start buttons post; the page has no other action.
        self.assertEqual(html.count('method="post"'), 4 + html.count('id="logout-form"'))
        self.assertEqual(html.count('<table class="import-table'), 1)


class ImportProgressTests(ImportLogBase):
    """The progress of a running import (D-121, D-132 amendment 2026-12-19): the step in words, the count of a step that
    counts, and the stall rule: a step with a count warns after ten minutes without a change of it; a step without one
    is alive while the heartbeat is fresh and warns only after an hour; a dead job is "Interrupted"."""

    def job(self, phase, progress_at, *, phase_at=None, step=None, **fields):
        units = {}
        if phase_at is not None:
            units["phase_at"] = phase_at.isoformat()
        if step is not None:
            units["step"] = step
        values = {
            "source": ImportRequest.Source.ADDRESS, "phase": phase, "progress_at": progress_at, "started_at": NOW,
            "progress_units": units or None, "bytes_done": None, "bytes_total": None,
        }
        values.update(fields)
        return SimpleNamespace(state=ImportRequest.State.RUNNING, **values)

    def test_a_step_with_a_count_warns_after_ten_minutes_without_a_change_with_a_fake_clock(self):
        job = self.job("pruning", NOW, phase_at=NOW, step=[900, 3000])
        quiet = status.progress_lines(job, ImportRequest.Source.ADDRESS, NOW + timedelta(minutes=9))
        self.assertEqual(quiet["stall"], "")
        late = status.progress_lines(job, ImportRequest.Source.ADDRESS, NOW + timedelta(minutes=11))
        self.assertEqual(late["stall"], "Keine Bewegung seit 11 Minuten.")

    def test_a_step_without_a_count_is_not_called_stalled_while_it_is_alive(self):
        """2026-12-19 on stage: after the switch the page said "No movement for 11 minutes." for 25 minutes while the
        worker deleted the old generation and finished the file. A step without a count shows its time instead."""
        long_ago = NOW - timedelta(minutes=30)
        job = self.job("finishing", long_ago, phase_at=NOW)
        lines = status.progress_lines(job, ImportRequest.Source.ADDRESS, NOW + timedelta(minutes=25))
        self.assertEqual(lines["stall"], "")
        self.assertEqual(lines["activity"], "Dieser Schritt läuft seit 25 Minuten.")
        self.assertEqual(lines["phase"], "Der Import wird abgeschlossen")
        self.assertIsNone(lines["percent"])
        self.assertEqual((lines["measure"], lines["remaining"]), ("", ""))
        one = status.progress_lines(job, ImportRequest.Source.ADDRESS, NOW + timedelta(seconds=90))
        self.assertEqual(one["activity"], "Dieser Schritt läuft seit 1 Minute.")
        early = status.progress_lines(job, ImportRequest.Source.ADDRESS, NOW + timedelta(seconds=30))
        self.assertEqual(early["activity"], "")

    def test_a_counting_step_without_its_first_count_warns_after_ten_minutes(self):
        """A download whose first bytes never come, or a deletion whose first batch never ends, is a counting step: "No
        movement" after ten minutes from the start of the step, not the hour of a step that never counts."""
        for source, phase in (
            (ImportRequest.Source.ADDRESS, "downloading"), (ImportRequest.Source.ADDRESS, "pruning"),
            (ImportRequest.Source.PLANT, "clearing"), (ImportRequest.Source.TRANSFORMER, "scanning"),
        ):
            with self.subTest(source=source, phase=phase):
                job = self.job(phase, NOW, phase_at=NOW, source=source)
                quiet = status.progress_lines(job, source, NOW + timedelta(minutes=9))
                self.assertEqual((quiet["stall"], quiet["measure"]), ("", ""))
                self.assertEqual(quiet["activity"], "Dieser Schritt läuft seit 9 Minuten.")
                late = status.progress_lines(job, source, NOW + timedelta(minutes=11))
                self.assertEqual(late["stall"], "Keine Bewegung seit 11 Minuten.")
                self.assertEqual(late["activity"], "")

    def test_a_step_that_never_counts_keeps_the_hour(self):
        for phase in ("checking", "publishing", "finishing"):
            with self.subTest(phase=phase):
                job = self.job(phase, NOW, phase_at=NOW)
                lines = status.progress_lines(job, ImportRequest.Source.ADDRESS, NOW + timedelta(minutes=30))
                self.assertEqual(lines["stall"], "")
                self.assertEqual(lines["activity"], "Dieser Schritt läuft seit 30 Minuten.")

    def test_a_step_without_a_count_still_warns_after_an_hour(self):
        job = self.job("finishing", NOW, phase_at=NOW)
        lines = status.progress_lines(job, ImportRequest.Source.ADDRESS, NOW + timedelta(minutes=61))
        self.assertIn("61", lines["stall"])
        self.assertIn("Import-Dienst", lines["stall"])
        self.assertEqual(lines["activity"], "")

    def test_a_row_without_the_start_of_the_step_uses_the_last_progress(self):
        job = self.job("publishing", NOW)
        lines = status.progress_lines(job, ImportRequest.Source.ADDRESS, NOW + timedelta(minutes=5))
        self.assertEqual(lines["activity"], "Dieser Schritt läuft seit 5 Minuten.")

    def test_the_deletion_of_the_old_generation_shows_its_count(self):
        job = self.job("pruning", NOW, phase_at=NOW - timedelta(minutes=4), step=[1_650_000, 3_300_000])
        lines = status.progress_lines(job, ImportRequest.Source.ADDRESS, NOW)
        self.assertEqual(lines["phase"], "Die bisherigen Daten werden gelöscht")
        self.assertEqual(lines["measure"], "1’650’000 von 3’300’000 Zeilen gelöscht")
        self.assertEqual(lines["percent"], 50)
        self.assertEqual(lines["remaining"], "Noch etwa 4 Minuten in diesem Schritt.")
        self.assertEqual((lines["activity"], lines["stall"]), ("", ""))

    def test_a_dead_job_is_interrupted_and_not_stalled(self):
        """The heartbeat decides whether the job lives (D-133, about 90 s): a dead one says so in its own words."""
        dead = timezone.now() - jobs.HEARTBEAT_STALE_AFTER - timedelta(seconds=5)
        ImportRequest.objects.update_or_create(pk=1, defaults={
            "claim_token": TOKEN, "state": ImportRequest.State.RUNNING, "source": ImportRequest.Source.ADDRESS,
            "started_at": dead - timedelta(minutes=20), "heartbeat_at": dead, "phase": "finishing",
            "progress_at": dead - timedelta(minutes=15),
        })
        payload = status.build()["sources"][0]
        self.assertEqual(payload["state"], "interrupted")
        self.assertEqual(payload["error"], status.reason_text(jobs.LEASE_EXPIRED))
        self.assertEqual((payload["phase"], payload["stall"], payload["activity"]), ("", "", ""))
        self.assertIsNone(payload["percent"])

    def test_an_unknown_total_shows_the_count_and_no_percent_or_remaining_time(self):
        now = timezone.now()
        ImportRequest.objects.update_or_create(pk=1, defaults={
            "claim_token": TOKEN, "state": ImportRequest.State.RUNNING, "source": ImportRequest.Source.ADDRESS,
            "started_at": now, "heartbeat_at": now, "phase": "importing", "rows_done": 7, "progress_at": now,
            "progress_units": {"phase_at": (now - timedelta(minutes=5)).isoformat(), "step": [7, None]},
        })
        payload = status.build()["sources"][0]
        self.assertEqual(payload["state"], "running")
        self.assertEqual(payload["measure"], "7 Zeilen gelesen")
        self.assertIsNone(payload["percent"])
        self.assertIsNone(payload["remaining_seconds"])

    def test_the_status_holds_the_step_and_the_percent_of_the_download(self):
        last = timezone.now()
        ImportRequest.objects.update_or_create(pk=1, defaults={
            "claim_token": TOKEN, "state": ImportRequest.State.RUNNING, "source": ImportRequest.Source.ADDRESS,
            "started_at": last, "heartbeat_at": last, "phase": "downloading",
            "bytes_done": 50 * 1024 * 1024, "bytes_total": 200 * 1024 * 1024, "rows_done": 0, "progress_at": last,
        })
        payload = status.build()["sources"][0]
        self.assertEqual(payload["percent"], 25)
        self.assertEqual(payload["phase"], "Die offizielle Datei wird heruntergeladen")
        self.assertEqual(payload["measure"], "50.0 von 200.0 MB")

    def test_the_page_shows_the_step_its_count_and_its_bar(self):
        now = timezone.now()
        ImportRequest.objects.update_or_create(pk=1, defaults={
            "claim_token": TOKEN, "state": ImportRequest.State.RUNNING, "source": ImportRequest.Source.ADDRESS,
            "started_at": now - timedelta(minutes=20), "heartbeat_at": now, "phase": "pruning", "progress_at": now,
            "progress_units": {"phase_at": (now - timedelta(minutes=2)).isoformat(), "step": [900, 3600]},
        })
        response = self.client_for(self.staff).get(reverse("admin:addresses_importrequest_changelist"))
        html = response.content.decode("utf-8")
        self.assertIn('data-field="phase">Die bisherigen Daten werden gelöscht</span>', html)
        self.assertIn('data-field="measure">900 von 3’600 Zeilen gelöscht</span>', html)
        self.assertIn('<progress max="100" value="25" data-field="bar"', html)
        self.assertIn('data-poll-seconds="3"', html)  # the script asks every 3 s while it runs
        self.assertIn("Fortschritt des aktuellen Schritts", html)
        self.assertIn('data-field="activity" hidden></span>', html)
        self.assertNotIn("Keine Bewegung", html)

    def test_the_page_of_a_step_without_a_count_shows_its_time_and_no_bar(self):
        now = timezone.now()
        ImportRequest.objects.update_or_create(pk=1, defaults={
            "claim_token": TOKEN, "state": ImportRequest.State.RUNNING, "source": ImportRequest.Source.ADDRESS,
            "started_at": now - timedelta(minutes=40), "heartbeat_at": now, "phase": "finishing",
            "progress_at": now - timedelta(minutes=25),
            "progress_units": {"phase_at": (now - timedelta(minutes=12, seconds=5)).isoformat()},
        })
        response = self.client_for(self.staff).get(reverse("admin:addresses_importrequest_changelist"))
        html = response.content.decode("utf-8")
        self.assertIn('data-field="phase">Der Import wird abgeschlossen</span>', html)
        self.assertIn('data-field="activity">Dieser Schritt läuft seit 12 Minuten.</span>', html)
        self.assertIn('class="import-line" data-field="progress" hidden>', html)
        self.assertNotIn("Keine Bewegung", html)


class StepLabelTests(TestCase):
    """Every step of ``progress.PHASES`` has words; a source says a step in its own words where it differs."""

    def test_every_step_has_words(self):
        from leg_platform.addresses import progress

        for phase in progress.PHASES:
            self.assertTrue(status.phase_label(ImportRequest.Source.ADDRESS, phase), phase)
            self.assertLessEqual(len(phase), 16)  # ``ImportRequest.phase``
        self.assertEqual(status.phase_label(ImportRequest.Source.ADDRESS, "unknown"), "")

    def test_the_sources_name_their_own_steps(self):
        self.assertEqual(status.phase_label(ImportRequest.Source.PLANT, "importing"), "Die Anlagen werden importiert")
        self.assertEqual(
            status.phase_label(ImportRequest.Source.TRANSFORMER, "scanning"), "Die Kartenkacheln werden gelesen",
        )
        # The key of the map tiles before 2026-12-19, in old rows of the import log.
        self.assertEqual(
            status.phase_label(ImportRequest.Source.TRANSFORMER, "downloading"), "Die Kartenkacheln werden gelesen",
        )
        self.assertEqual(
            status.phase_label(ImportRequest.Source.TRANSFORMER, "publishing"), "Die Trafostationen werden gespeichert",
        )


class CountProgressTests(TestCase):
    """The counts of a step (D-122, D-132 amendment 2026-12-19): x of y with a known total, x alone without one."""

    def job(self, source, phase, **fields):
        values = {"state": ImportRequest.State.RUNNING, "source": source, "phase": phase, "progress_at": None,
                  "started_at": None, "rows_done": None, "rows_total": None, "progress_units": None,
                  "bytes_done": None, "bytes_total": None}
        values.update(fields)
        return SimpleNamespace(**values)

    def test_rows_with_a_known_total_show_both_numbers(self):
        job = self.job(ImportRequest.Source.ADDRESS, "importing", progress_units={"step": [5, 20]})
        self.assertEqual(status.progress_lines(job, ImportRequest.Source.ADDRESS, NOW)["measure"], "5 von 20 Zeilen gelesen")

    def test_rows_without_a_total_show_the_count_only(self):
        job = self.job(ImportRequest.Source.PLANT, "importing", progress_units={"step": [7, None]})
        lines = status.progress_lines(job, ImportRequest.Source.PLANT, NOW)
        self.assertEqual(lines["measure"], "7 Zeilen gelesen")
        self.assertEqual(lines["phase"], "Die Anlagen werden importiert")

    def test_the_lookup_step_counts_places(self):
        job = self.job(ImportRequest.Source.ADDRESS, "lookup", progress_units={"step": [1200, 4000]})
        lines = status.progress_lines(job, ImportRequest.Source.ADDRESS, NOW)
        self.assertEqual(lines["measure"], "1’200 von 4’000 Orten")
        self.assertEqual(lines["percent"], 30)

    def test_the_map_tiles_count_the_buildings_of_all_municipalities(self):
        units = {"done": {"351": 3, "352": 1}, "total": {"351": 10, "352": 6}}
        job = self.job(ImportRequest.Source.TRANSFORMER, "scanning", progress_units=units)
        lines = status.progress_lines(job, ImportRequest.Source.TRANSFORMER, NOW)
        self.assertEqual(lines["measure"], "4 von 16 Gebäuden")
        self.assertEqual(lines["percent"], 25)
        self.assertEqual(lines["phase"], "Die Kartenkacheln werden gelesen")

    def test_a_step_of_another_source_is_not_shown(self):
        job = self.job(ImportRequest.Source.PLANT, "importing", progress_units={"step": [7, None]})
        lines = status.progress_lines(job, ImportRequest.Source.ADDRESS, NOW)
        self.assertEqual((lines["phase"], lines["measure"]), ("", ""))

    def test_the_progress_object_keeps_the_start_and_the_count_of_the_step(self):
        progress = Progress()
        self.assertIsNone(progress.units())
        progress.phase("pruning")
        progress.step(0, 3000)
        progress.step(900, 3000)
        units = progress.units()
        self.assertEqual(units["step"], [900, 3000])
        self.assertEqual(units["phase_at"], progress.phase_started_at.isoformat())
        progress.phase("finishing")
        self.assertNotIn("step", progress.units())

    def test_the_progress_object_counts_buildings_and_builds_the_units(self):
        progress = Progress()
        self.assertIsNone(progress.units())
        progress.set_buildings_total({"8000": 10})
        progress.add_buildings({"8000": 3})
        progress.add_buildings({"8000": 2})
        self.assertEqual(progress.units(), {"done": {"8000": 5}, "total": {"8000": 10}})

    def test_the_rows_of_a_csv_member_are_counted_once_and_not_beyond_the_limit(self):
        with tempfile.TemporaryDirectory() as folder:
            archive = Path(folder) / "archive.zip"
            with zipfile.ZipFile(archive, "w") as zipped:
                zipped.writestr("data.csv", "EGID;ADR\n1;a\n2;b\n3;c")
            self.assertEqual(count_rows(archive, "data.csv", 10), 3)
            self.assertIsNone(count_rows(archive, "data.csv", 2))
            self.assertIsNone(count_rows(archive, "missing.csv", 10))


class NumberFormatTests(TestCase):
    """Design review 6: one number format everywhere (DESIGN section 8): the Swiss thousands separator and one decimal
    for megabytes."""

    def test_counts_use_the_typographic_apostrophe(self):
        self.assertEqual(status.count_text(341981), "341’981")
        self.assertEqual(status.count_text(1203456), "1’203’456")

    def test_megabytes_have_one_decimal_and_the_separator(self):
        self.assertEqual(status.megabytes_text(int(1269.9 * 1024 * 1024)), "1’269.9")
        self.assertEqual(status.megabytes_text(100 * 1024 * 1024), "100.0")
        self.assertEqual(status.megabytes_text(None), "")

