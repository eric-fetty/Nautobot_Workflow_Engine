"""Run history retention: the rules, the settings, the schedule, the job and the migration."""

import datetime as dt
import importlib
from io import StringIO
from unittest.mock import patch

from constance import config as constance_config
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.management import call_command
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from nautobot.core.testing import TransactionTestCase, run_job_for_testing
from nautobot.extras.models import Job, ObjectChange, ScheduledJob
from nautobot.extras.utils import refresh_job_model_from_job_class

from nautobot_workflow_engine import run_retention
from nautobot_workflow_engine.forms import WorkflowEngineSettingsForm
from nautobot_workflow_engine.jobs import WorkflowRunRetentionCleanup
from nautobot_workflow_engine.models import (
    MANAGED_BY_NAUTOBOT,
    AwxRun,
    RunRetentionRecord,
    Workflow,
    WorkflowRun,
    WorkflowRunObjectReference,
)
from nautobot_workflow_engine.run_retention import (
    PROTECTED_STATUSES,
    SCHEDULE_NAME,
    TERMINAL_STATUSES,
    RetentionPolicy,
    build_policy,
    current_policy,
    cutoff_for,
    eligible_runs,
    ensure_schedule,
    preview,
    preview_text,
    run_cleanup,
)
from nautobot_workflow_engine.settings_helpers import DEFAULTS, SETTING_KEYS, constance_key

User = get_user_model()
NOW = dt.datetime(2026, 6, 15, 12, 0, 0, tzinfo=dt.timezone.utc)
DAY = dt.timedelta(days=1)


def _workflow(key="ret-flow"):
    return Workflow.objects.create(
        key=key, name=key, enabled=True, raw_definition={"key": key}, managed_by=MANAGED_BY_NAUTOBOT
    )


def _run(workflow, user, status="success", ended=None, started=None, **fields):
    """A run that finished at ``ended`` (None leaves it unfinished) and started at ``started``."""
    run = WorkflowRun.objects.create(workflow=workflow, requested_by=user, status=status, inputs={}, **fields)
    # started is auto_now_add, so set the times with update() afterwards.
    started = started or (ended - dt.timedelta(minutes=1) if ended else NOW - 400 * DAY)
    WorkflowRun.objects.filter(pk=run.pk).update(started=started, finished=ended)
    run.refresh_from_db()
    return run


def _reset_retention_settings():
    """Constance caches outside the test transaction, so start and finish every test from the defaults."""
    for key in SETTING_KEYS:
        if key.startswith("run_retention_"):
            setattr(constance_config, constance_key(key), DEFAULTS[key])


class _Base:
    def setUp(self):
        super().setUp()
        _reset_retention_settings()
        self.addCleanup(_reset_retention_settings)
        self.user = User.objects.create(username="retention-user")
        self.workflow = _workflow()

    def policy(self, **overrides):
        values = {"enabled": True, "age": 30, "unit": "days", "statuses": TERMINAL_STATUSES, "keep_latest": 0}
        values.update(overrides)
        return build_policy(**values)

    def remaining(self):
        return set(WorkflowRun.objects.values_list("pk", flat=True))


class PolicyTestCase(_Base, TestCase):
    """Settings are read and normalised safely."""

    def test_off_by_default(self):
        self.assertFalse(DEFAULTS["run_retention_enabled"])
        self.assertFalse(current_policy().enabled)

    def test_protected_statuses_can_never_be_selected(self):
        policy = build_policy(statuses=["running", "pending", "pending_approval", "scheduled", "failed", "bogus"])
        self.assertEqual(policy.statuses, ("failed",))
        self.assertEqual(set(PROTECTED_STATUSES) & set(TERMINAL_STATUSES), set())

    def test_bad_values_fall_back(self):
        policy = build_policy(age="abc", unit="fortnights", keep_latest=-5)
        self.assertEqual((policy.age, policy.unit, policy.keep_latest), (365, "days", 0))

    def test_cutoff_by_unit(self):
        self.assertEqual(cutoff_for(NOW, 30, "days"), NOW - 30 * DAY)
        self.assertEqual(cutoff_for(NOW, 2, "weeks"), NOW - 14 * DAY)
        # Calendar months: one month before Mar 31 is Feb 28.
        march = dt.datetime(2026, 3, 31, 9, 0, tzinfo=dt.timezone.utc)
        self.assertEqual(cutoff_for(march, 1, "months"), dt.datetime(2026, 2, 28, 9, 0, tzinfo=dt.timezone.utc))
        self.assertEqual(cutoff_for(NOW, 6, "months"), dt.datetime(2025, 12, 15, 12, 0, tzinfo=dt.timezone.utc))

    def test_cutoff_is_never_less_than_a_week(self):
        self.assertEqual(cutoff_for(NOW, 1, "days"), NOW - 7 * DAY)
        self.assertEqual(cutoff_for(NOW, 6, "days"), NOW - 7 * DAY)
        self.assertEqual(cutoff_for(NOW, 7, "days"), NOW - 7 * DAY)
        self.assertEqual(cutoff_for(NOW, 1, "months"), dt.datetime(2026, 5, 15, 12, 0, tzinfo=dt.timezone.utc))

    def test_settings_are_read_from_the_settings_page_values(self):
        try:
            constance_config.nautobot_workflow_engine__run_retention_enabled = True
            constance_config.nautobot_workflow_engine__run_retention_age = 3
            constance_config.nautobot_workflow_engine__run_retention_unit = "months"
            constance_config.nautobot_workflow_engine__run_retention_statuses = ["failed", "running"]
            constance_config.nautobot_workflow_engine__run_retention_keep_latest = 4
            self.assertEqual(
                current_policy(),
                RetentionPolicy(enabled=True, age=3, unit="months", statuses=("failed",), keep_latest=4),
            )
        finally:
            for key in SETTING_KEYS:
                if key.startswith("run_retention_"):
                    setattr(constance_config, constance_key(key), DEFAULTS[key])


class CleanupRulesTestCase(_Base, TestCase):
    """What a cleanup deletes and keeps."""

    def test_nothing_is_deleted_while_disabled(self):
        old = _run(self.workflow, self.user, "success", NOW - 400 * DAY)
        result = run_cleanup(self.policy(enabled=False), now=NOW)
        self.assertEqual(result["removed"], 0)
        self.assertIn(old.pk, self.remaining())
        self.assertEqual(RunRetentionRecord.objects.count(), 0)

    def test_dry_run_counts_but_deletes_nothing_even_when_disabled(self):
        _run(self.workflow, self.user, "success", NOW - 400 * DAY)
        _run(self.workflow, self.user, "failed", NOW - 100 * DAY)
        for enabled in (True, False):
            result = run_cleanup(self.policy(enabled=enabled), dry_run=True, now=NOW)
            self.assertEqual(result["removed"], 2)
            self.assertEqual(result["by_status"], {"success": 1, "failed": 1})
            self.assertEqual(WorkflowRun.objects.count(), 2)
        self.assertEqual(RunRetentionRecord.objects.count(), 0)

    def test_age_boundary_keeps_the_run_exactly_at_the_cutoff(self):
        cutoff = cutoff_for(NOW, 30, "days")
        just_older = _run(self.workflow, self.user, "success", cutoff - dt.timedelta(seconds=1))
        exactly = _run(self.workflow, self.user, "success", cutoff)
        just_newer = _run(self.workflow, self.user, "success", cutoff + dt.timedelta(seconds=1))
        run_cleanup(self.policy(), now=NOW)
        self.assertEqual(self.remaining(), {exactly.pk, just_newer.pk})
        self.assertNotIn(just_older.pk, self.remaining())

    def test_minimum_age_boundary(self):
        # A one day setting is raised to seven days.
        six = _run(self.workflow, self.user, "success", NOW - 6 * DAY)
        eight = _run(self.workflow, self.user, "success", NOW - 8 * DAY)
        run_cleanup(self.policy(age=1), now=NOW)
        self.assertEqual(self.remaining(), {six.pk})
        self.assertNotIn(eight.pk, self.remaining())

    def test_a_run_without_a_finish_time_is_aged_from_its_start(self):
        old = _run(self.workflow, self.user, "failed", ended=None, started=NOW - 90 * DAY)
        recent = _run(self.workflow, self.user, "failed", ended=None, started=NOW - 2 * DAY)
        run_cleanup(self.policy(), now=NOW)
        self.assertEqual(self.remaining(), {recent.pk})
        self.assertNotIn(old.pk, self.remaining())

    def test_running_and_waiting_runs_are_never_deleted(self):
        protected = [
            _run(self.workflow, self.user, status, ended=None, started=NOW - 900 * DAY) for status in PROTECTED_STATUSES
        ]
        # Even with a finish time long ago, and even if a policy lists them directly.
        protected += [_run(self.workflow, self.user, status, NOW - 900 * DAY) for status in PROTECTED_STATUSES]
        hostile = RetentionPolicy(enabled=True, age=30, unit="days", statuses=tuple(PROTECTED_STATUSES), keep_latest=0)
        self.assertEqual(eligible_runs(hostile, NOW).count(), 0)
        run_cleanup(hostile, now=NOW)
        run_cleanup(self.policy(), now=NOW)
        self.assertEqual(self.remaining(), {run.pk for run in protected})

    def test_only_the_chosen_statuses_are_deleted(self):
        runs = {status: _run(self.workflow, self.user, status, NOW - 100 * DAY) for status in TERMINAL_STATUSES}
        run_cleanup(self.policy(statuses=["success", "canceled"]), now=NOW)
        self.assertEqual(self.remaining(), {runs[s].pk for s in ("failed", "partial", "blocked")})

    def test_no_statuses_deletes_nothing(self):
        _run(self.workflow, self.user, "success", NOW - 100 * DAY)
        messages = []
        result = run_cleanup(self.policy(statuses=[]), now=NOW, log=messages.append)
        self.assertEqual(result["removed"], 0)
        self.assertEqual(WorkflowRun.objects.count(), 1)
        self.assertTrue(messages)

    def test_keep_the_newest_runs_of_each_workflow(self):
        other = _workflow("ret-other")
        mine = [_run(self.workflow, self.user, "success", NOW - (100 + n) * DAY) for n in range(5)]  # newest first
        theirs = [_run(other, self.user, "success", NOW - (100 + n) * DAY) for n in range(2)]
        run_cleanup(self.policy(keep_latest=2), now=NOW)
        # Two newest of the first workflow stay; the second workflow has only two, so both stay.
        self.assertEqual(self.remaining(), {mine[0].pk, mine[1].pk, theirs[0].pk, theirs[1].pk})

    def test_keep_newest_counts_runs_of_any_status(self):
        # The newest two runs are a running one and a failed one; the failed one is not in the cleanup's statuses
        # but still takes up one of the kept places, so the old success is deleted.
        running = _run(self.workflow, self.user, "running", ended=None, started=NOW - 2 * DAY)
        failed = _run(self.workflow, self.user, "failed", NOW - 90 * DAY)
        success = _run(self.workflow, self.user, "success", NOW - 120 * DAY)
        run_cleanup(self.policy(keep_latest=2, statuses=["success"]), now=NOW)
        self.assertEqual(self.remaining(), {running.pk, failed.pk})
        self.assertNotIn(success.pk, self.remaining())

    def test_keep_newest_zero_is_off(self):
        _run(self.workflow, self.user, "success", NOW - 100 * DAY)
        run_cleanup(self.policy(keep_latest=0), now=NOW)
        self.assertEqual(WorkflowRun.objects.count(), 0)

    def test_related_records_go_with_the_run_and_the_workflow_stays(self):
        run = _run(self.workflow, self.user, "success", NOW - 100 * DAY)
        WorkflowRunObjectReference.objects.create(
            workflow_run=run,
            content_type=ContentType.objects.get_for_model(User),
            object_id=self.user.pk,
            input_key="target",
        )
        AwxRun.objects.create(workflow_run=run, template_id=1)
        run_cleanup(self.policy(), now=NOW)
        self.assertEqual(WorkflowRunObjectReference.objects.count(), 0)
        self.assertEqual(AwxRun.objects.count(), 0)
        self.assertTrue(Workflow.objects.filter(pk=self.workflow.pk).exists())

    def test_large_cleanups_run_in_batches(self):
        for n in range(5):
            _run(self.workflow, self.user, "success", NOW - (100 + n) * DAY)
        with patch.object(run_retention, "BATCH_SIZE", 2):
            result = run_cleanup(self.policy(), now=NOW)
        self.assertEqual(result["removed"], 5)
        self.assertEqual(WorkflowRun.objects.count(), 0)

    def test_a_cleanup_leaves_a_record_with_the_counts(self):
        _run(self.workflow, self.user, "success", NOW - 100 * DAY)
        _run(self.workflow, self.user, "success", NOW - 120 * DAY)
        _run(self.workflow, self.user, "failed", NOW - 110 * DAY)
        _run(self.workflow, self.user, "success", NOW - 1 * DAY)
        messages = []
        result = run_cleanup(self.policy(), trigger="manual", now=NOW, log=messages.append)
        self.assertEqual(result["removed"], 3)
        record = RunRetentionRecord.objects.get()
        self.assertEqual(record.runs_removed, 3)
        self.assertEqual(record.by_status, {"success": 2, "failed": 1})
        self.assertEqual(record.trigger, "manual")
        self.assertEqual(record.cutoff, NOW - 30 * DAY)
        self.assertEqual(record.oldest_removed, NOW - 120 * DAY)
        self.assertEqual(record.newest_removed, NOW - 100 * DAY)
        self.assertEqual(record.policy["age"], 30)
        self.assertTrue(any("Removed 3 workflow runs" in message for message in messages))
        self.assertTrue(any("from workflow ret-flow" in message for message in messages))

    def test_no_record_when_nothing_matched(self):
        _run(self.workflow, self.user, "success", NOW - 1 * DAY)
        result = run_cleanup(self.policy(), now=NOW)
        self.assertEqual(result["removed"], 0)
        self.assertEqual(RunRetentionRecord.objects.count(), 0)

    def test_preview_matches_what_a_cleanup_removes(self):
        _run(self.workflow, self.user, "success", NOW - 100 * DAY)
        _run(self.workflow, self.user, "canceled", NOW - 200 * DAY)
        _run(self.workflow, self.user, "success", NOW - 3 * DAY)
        summary = preview(self.policy(), now=NOW)
        self.assertEqual(summary["total"], 2)
        self.assertEqual(summary["by_status"], {"success": 1, "canceled": 1})
        self.assertIn("2 runs finished before 2026-05-16 would be deleted", preview_text(summary))
        self.assertEqual(run_cleanup(self.policy(), now=NOW)["removed"], 2)
        self.assertIn("nothing would be deleted", preview_text(preview(self.policy(), now=NOW)))


class ScheduleTestCase(_Base, TestCase):
    """The daily schedule follows the setting."""

    def setUp(self):
        super().setUp()
        refresh_job_model_from_job_class(Job, WorkflowRunRetentionCleanup)
        # A database kept between test runs may already hold the schedule from a migrate.
        ScheduledJob.objects.filter(name=SCHEDULE_NAME).delete()

    def test_nothing_is_scheduled_while_off(self):
        self.assertFalse(ensure_schedule(False))
        self.assertFalse(ScheduledJob.objects.filter(name=SCHEDULE_NAME).exists())

    def test_turning_on_creates_the_schedule_and_off_switches_it_off(self):
        self.assertTrue(ensure_schedule(True))
        scheduled = ScheduledJob.objects.get(name=SCHEDULE_NAME)
        self.assertTrue(scheduled.enabled)
        self.assertEqual(scheduled.job_model.job_class_name, "WorkflowRunRetentionCleanup")
        self.assertTrue(ensure_schedule(False))
        self.assertFalse(ScheduledJob.objects.get(name=SCHEDULE_NAME).enabled)
        self.assertFalse(ensure_schedule(False))

    def test_a_time_chosen_by_an_admin_is_kept(self):
        ensure_schedule(True)
        ScheduledJob.objects.filter(name=SCHEDULE_NAME).update(crontab="0 5 * * 1")
        ensure_schedule(False)
        ensure_schedule(True)
        self.assertEqual(ScheduledJob.objects.get(name=SCHEDULE_NAME).crontab, "0 5 * * 1")
        self.assertEqual(ScheduledJob.objects.filter(name=SCHEDULE_NAME).count(), 1)


class SettingsPageTestCase(_Base, TestCase):
    """The Settings page and its preview."""

    url = reverse("plugins:nautobot_workflow_engine:config")
    preview_url = reverse("plugins:nautobot_workflow_engine:retention_preview")

    def setUp(self):
        super().setUp()
        self.admin = User.objects.create(username="retention-admin", is_superuser=True, is_staff=True)
        self.client.force_login(self.admin)
        refresh_job_model_from_job_class(Job, WorkflowRunRetentionCleanup)

    def tearDown(self):
        for key in SETTING_KEYS:
            setattr(constance_config, constance_key(key), DEFAULTS[key])
        super().tearDown()

    def _data(self, **overrides):
        data = WorkflowEngineSettingsForm.initial_from_settings()
        data["show_disabled"] = "on" if data["show_disabled"] else ""
        data["run_retention_enabled"] = "on" if data["run_retention_enabled"] else ""
        data.update(overrides)
        return data

    def test_the_page_has_the_cleanup_settings_and_they_start_off(self):
        response = self.client.get(self.url)
        self.assertContains(response, "Run history cleanup")
        self.assertContains(response, 'name="run_retention_enabled"')
        self.assertNotContains(response, 'name="run_retention_enabled" checked')
        self.assertFalse(current_policy().enabled)
        self.assertContains(response, "nothing would be deleted")

    def test_saving_turns_it_on_and_schedules_it(self):
        response = self.client.post(
            self.url,
            self._data(
                run_retention_enabled="on",
                run_retention_age=2,
                run_retention_unit="weeks",
                run_retention_statuses=["success", "failed"],
                run_retention_keep_latest=3,
            ),
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            current_policy(),
            RetentionPolicy(enabled=True, age=2, unit="weeks", statuses=("success", "failed"), keep_latest=3),
        )
        self.assertTrue(ScheduledJob.objects.get(name=SCHEDULE_NAME).enabled)
        self.client.post(self.url, self._data(run_retention_enabled=""))
        self.assertFalse(current_policy().enabled)
        self.assertFalse(ScheduledJob.objects.get(name=SCHEDULE_NAME).enabled)

    def test_the_minimum_age_is_enforced_for_every_unit(self):
        for age, unit, valid in (
            (6, "days", False),
            (7, "days", True),
            (1, "weeks", True),
            (1, "months", True),
            (0, "days", False),
            (4000, "days", False),
        ):
            form = WorkflowEngineSettingsForm(
                self._data(run_retention_enabled="on", run_retention_age=age, run_retention_unit=unit)
            )
            self.assertEqual("run_retention_age" not in form.errors, valid, (age, unit, form.errors))

    def test_running_and_pending_statuses_cannot_be_posted(self):
        for status in PROTECTED_STATUSES:
            form = WorkflowEngineSettingsForm(self._data(run_retention_statuses=["success", status]))
            self.assertIn("run_retention_statuses", form.errors, status)

    def test_keep_newest_is_limited(self):
        form = WorkflowEngineSettingsForm(self._data(run_retention_keep_latest=100000))
        self.assertIn("run_retention_keep_latest", form.errors)

    def test_preview_uses_the_values_in_the_query_and_deletes_nothing(self):
        _run(self.workflow, self.user, "success", timezone.now() - 100 * DAY)
        _run(self.workflow, self.user, "failed", timezone.now() - 100 * DAY)
        _run(self.workflow, self.user, "running", ended=None, started=timezone.now() - 100 * DAY)
        response = self.client.get(
            self.preview_url, {"age": 30, "unit": "days", "statuses": ["", "success", "running"], "keep_latest": 0}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["total"], 1)
        none = self.client.get(self.preview_url, {"age": 30, "unit": "days", "statuses": [""]})
        self.assertEqual(none.json()["total"], 0)
        self.assertEqual(WorkflowRun.objects.count(), 3)

    def test_preview_is_for_administrators_only(self):
        self.client.force_login(User.objects.create(username="retention-viewer"))
        self.assertNotEqual(self.client.get(self.preview_url).status_code, 200)

    def test_the_page_shows_the_last_cleanup(self):
        _run(self.workflow, self.user, "success", timezone.now() - 100 * DAY)
        run_cleanup(self.policy())
        self.assertContains(self.client.get(self.url), "deleted 1 run.")


class RetentionJobTestCase(TransactionTestCase):
    """The shipped Nautobot Job, run end to end with its change log."""

    def setUp(self):
        super().setUp()
        # TransactionTestCase truncates tables between tests, Job rows included.
        refresh_job_model_from_job_class(Job, WorkflowRunRetentionCleanup)
        Job.objects.filter(job_class_name="WorkflowRunRetentionCleanup").update(enabled=True)
        self.user = User.objects.create(username="retention-job", is_superuser=True)
        self.workflow = _workflow()
        self.old = _run(self.workflow, self.user, "success", timezone.now() - 400 * DAY)
        self.recent = _run(self.workflow, self.user, "success", timezone.now() - 2 * DAY)
        self.running = _run(self.workflow, self.user, "running", ended=None, started=timezone.now() - 400 * DAY)

    def tearDown(self):
        for key in SETTING_KEYS:
            setattr(constance_config, constance_key(key), DEFAULTS[key])
        super().tearDown()

    def _run_job(self, **job_kwargs):
        job_model = Job.objects.get(job_class_name="WorkflowRunRetentionCleanup")
        return run_job_for_testing(job_model, username=self.user.username, job_kwargs=job_kwargs)

    def _enable(self):
        constance_config.nautobot_workflow_engine__run_retention_enabled = True
        constance_config.nautobot_workflow_engine__run_retention_age = 90
        constance_config.nautobot_workflow_engine__run_retention_statuses = ["success", "failed"]

    def test_disabled_job_deletes_nothing(self):
        result = self._run_job()
        self.assertEqual(result.status, "SUCCESS", result.result)
        self.assertEqual(WorkflowRun.objects.count(), 3)
        self.assertEqual(RunRetentionRecord.objects.count(), 0)

    def test_dry_run_deletes_nothing(self):
        self._enable()
        result = self._run_job(dry_run=True)
        self.assertEqual(result.status, "SUCCESS", result.result)
        self.assertEqual(WorkflowRun.objects.count(), 3)
        self.assertIn("Would delete 1", str(result.result))

    def test_enabled_job_deletes_old_finished_runs_and_logs_it(self):
        self._enable()
        result = self._run_job()
        self.assertEqual(result.status, "SUCCESS", result.result)
        self.assertEqual(set(WorkflowRun.objects.values_list("pk", flat=True)), {self.recent.pk, self.running.pk})
        record = RunRetentionRecord.objects.get()
        self.assertEqual(record.runs_removed, 1)
        self.assertEqual(record.trigger, "manual")
        self.assertTrue(result.job_log_entries.filter(message__contains="Removed 1 workflow runs").exists())
        # The change log keeps the count.
        change = ObjectChange.objects.get(changed_object_type__model="runretentionrecord")
        self.assertEqual(change.changed_object_id, record.pk)
        self.assertEqual(change.object_data["runs_removed"], 1)


class MigrationTestCase(TestCase):
    """Migration 0020 adds the summary table, and backwards removes it again."""

    app = "nautobot_workflow_engine"
    table = "nautobot_workflow_engine_runretentionrecord"

    def test_migration_depends_only_on_the_previous_one(self):
        migration = importlib.import_module(f"{self.app}.migrations.0020_runretentionrecord").Migration
        self.assertEqual(migration.dependencies, [(self.app, "0019_workflowrun_freeze_fields")])

    def test_migrations_match_the_models(self):
        out = StringIO()
        call_command("makemigrations", self.app, "--check", "--dry-run", stdout=out)

    def test_migration_is_reversible(self):
        if not connection.features.can_rollback_ddl:
            self.skipTest("This database can't roll back schema changes, so the test would leave them behind.")
        loader = MigrationExecutor(connection).loader
        migration = loader.get_migration(self.app, "0020_runretentionrecord")
        before = loader.project_state((self.app, "0019_workflowrun_freeze_fields"))
        after = loader.project_state((self.app, "0020_runretentionrecord"))
        with connection.schema_editor() as editor:
            migration.unapply(after, editor)
            self.assertNotIn(self.table, connection.introspection.table_names())
            migration.apply(before, editor)
            self.assertIn(self.table, connection.introspection.table_names())
