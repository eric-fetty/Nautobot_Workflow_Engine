"""Issues & Feedback PR 4: automatic issues, fingerprints, repeats, retention hold, kept excerpts and owners."""

import datetime as dt
import json

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import SimpleTestCase, TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from nautobot_workflow_engine import auto_report
from nautobot_workflow_engine.issues import VIEW_DEBUG_LOG, log_excerpt
from nautobot_workflow_engine.models import (
    IssueComment,
    IssueOccurrence,
    Workflow,
    WorkflowIssue,
    WorkflowOwnership,
    WorkflowRun,
)
from nautobot_workflow_engine.owners import OWNERS_PERMISSION, is_owner
from nautobot_workflow_engine.run_retention import build_policy, eligible_runs, preview, preview_text, run_cleanup
from nautobot_workflow_engine.settings_helpers import auto_report_enabled, auto_report_statuses, open_issue_hold
from nautobot_workflow_engine.tests.test_issues import API, LOG, _IssuesOn, grant, set_setting, workflow

User = get_user_model()


def results(message="VLAN 4100 is outside 1-4094", error_type="ValueError", step="create_vlan"):
    return {"main": {"results": {step: {"status": "failed", "error": message, "error_type": error_type}}}}


class FingerprintTestCase(SimpleTestCase):
    def test_changing_parts_are_ignored(self):
        one = auto_report.normalize_message(
            "Timeout after 30s talking to 10.0.0.1 at 2026-12-11T10:00:00Z id 0b6f1f8e-1111-4c2a-9d4e-123456789abc 'r1'"
        )
        two = auto_report.normalize_message(
            "Timeout  after 45s talking to 192.168.1.9 at 2027-01-02T03:04:05Z id 7c6f1f8e-2222-4c2a-9d4e-abcdefabcdef 'core-9'"
        )
        self.assertEqual(one, two)
        self.assertNotIn("10.0.0.1", one)

    def test_fingerprint_parts(self):
        base = auto_report.fingerprint("wf", "main", "step", "ValueError", "VLAN 4100 bad")
        self.assertEqual(base, auto_report.fingerprint("wf", "main", "step", "ValueError", "VLAN 12 bad"))
        self.assertNotEqual(base, auto_report.fingerprint("wf", "main", "step", "KeyError", "VLAN 12 bad"))
        self.assertNotEqual(base, auto_report.fingerprint("wf", "main", "other", "ValueError", "VLAN 12 bad"))
        self.assertEqual(len(base), 64)

    def test_long_and_hostile_input(self):
        self.assertLessEqual(len(auto_report.normalize_message("'" + "a" * 100_000)), 500)


class _AutoOn(_IssuesOn):
    @classmethod
    def setUpTestData(cls):
        cls.wf = workflow()
        cls.admin = User.objects.create(username="auto-admin", is_superuser=True)

    def setUp(self):
        super().setUp()
        set_setting("issues_auto_report_enabled", True)

    def failed_run(self, message="VLAN 4100 is outside 1-4094", status="failed", revision=None, **kw):
        # Not called fail(): unittest's assertions call self.fail() to raise.
        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            run = WorkflowRun.objects.create(
                workflow=self.wf,
                requested_by=self.admin,
                status=status,
                inputs={"site": "DAL1"},
                log=LOG,
                phase_results=results(message, **kw),
            )
        if revision is not None:
            WorkflowRun.objects.filter(pk=run.pk).update(revision_number=revision)
            run.revision_number = revision
        for callback in callbacks:
            callback()
        return run


class SwitchTestCase(_AutoOn, TestCase):
    def test_off_by_default_and_needs_issues(self):
        set_setting("issues_auto_report_enabled", False)
        self.assertFalse(auto_report_enabled())
        self.failed_run()
        self.assertFalse(WorkflowIssue.objects.exists())
        set_setting("issues_auto_report_enabled", True)
        set_setting("issues_enabled", False)
        self.assertFalse(auto_report_enabled())
        self.failed_run()
        self.assertFalse(WorkflowIssue.objects.exists())

    def test_statuses(self):
        self.assertEqual(auto_report_statuses(), ("failed", "partial"))
        set_setting("issues_auto_report_statuses", ["failed"])
        self.failed_run(status="partial")
        self.assertFalse(WorkflowIssue.objects.exists())
        self.failed_run(status="failed")
        self.assertEqual(WorkflowIssue.objects.count(), 1)

    def test_status_change_reports_once(self):
        with self.captureOnCommitCallbacks(execute=True):
            run = WorkflowRun.objects.create(
                workflow=self.wf, requested_by=self.admin, status="running", inputs={}, log=LOG, phase_results=results()
            )
        self.assertFalse(WorkflowIssue.objects.exists())
        with self.captureOnCommitCallbacks(execute=True):
            run.status = "failed"
            run.save(update_fields=["status"])
        with self.captureOnCommitCallbacks(execute=True):
            run.save()  # no change: no second repeat
        self.assertEqual(auto_report.report_failure(run.pk), None)  # already counted
        issue = WorkflowIssue.objects.get()
        self.assertEqual(issue.occurrence_count, 1)

    def test_never_raises(self):
        self.assertIsNone(auto_report.report_failure("00000000-0000-0000-0000-000000000000"))
        self.assertIsNone(auto_report.report_failure("not-a-uuid"))


class GroupingTestCase(_AutoOn, TestCase):
    def test_new_issue(self):
        run = self.failed_run()
        issue = WorkflowIssue.objects.get()
        self.assertEqual(issue.kind, "auto_failure")
        self.assertIsNone(issue.reporter)
        self.assertEqual(issue.title, "Step 'create_vlan' failed: ValueError")
        self.assertEqual(issue.error_type, "ValueError")
        self.assertEqual(issue.step_name, "create_vlan")
        self.assertEqual((issue.first_run, issue.last_run), (run, run))
        self.assertEqual(issue.occurrences.count(), 1)

    def test_storm_makes_one_issue(self):
        runs = [self.failed_run(f"VLAN {4100 + index} is outside 1-4094") for index in range(60)]
        issue = WorkflowIssue.objects.get()
        self.assertEqual(issue.occurrence_count, 60)
        self.assertEqual(issue.last_run, runs[-1])
        self.assertEqual(issue.first_run, runs[0])
        self.assertEqual(issue.occurrences.count(), IssueOccurrence.MAX_OCCURRENCES_KEPT)

    def test_different_failure_new_issue(self):
        self.failed_run()
        self.failed_run(error_type="KeyError")
        self.assertEqual(WorkflowIssue.objects.count(), 2)

    def test_regression_reopens(self):
        self.failed_run(revision=3)
        issue = WorkflowIssue.objects.get()
        WorkflowIssue.objects.filter(pk=issue.pk).update(
            status="resolved", fixed_in_revision=4, resolved_at=timezone.now(), resolved_by=self.admin
        )
        self.failed_run(revision=3)  # older revision: counted, still resolved
        issue.refresh_from_db()
        self.assertEqual((issue.status, issue.occurrence_count), ("resolved", 2))
        self.failed_run(revision=5)
        issue.refresh_from_db()
        self.assertEqual(issue.status, "new")
        self.assertIsNone(issue.resolved_at)
        self.assertIsNone(issue.resolved_by)
        self.assertEqual(issue.occurrence_count, 3)
        self.assertTrue(
            IssueComment.objects.filter(
                issue=issue, kind="system", body__startswith="Reopened as a regression"
            ).exists()
        )
        self.assertEqual(WorkflowIssue.objects.count(), 1)

    def test_regression_without_fixed_revision(self):
        self.failed_run()
        WorkflowIssue.objects.update(status="resolved")
        self.failed_run()
        self.assertEqual(WorkflowIssue.objects.get().status, "new")

    def test_wont_fix_only_counts(self):
        self.failed_run()
        WorkflowIssue.objects.update(status="wont_fix")
        self.failed_run()
        issue = WorkflowIssue.objects.get()
        self.assertEqual((issue.status, issue.occurrence_count), ("wont_fix", 2))

    def test_duplicate_passes_to_original(self):
        self.failed_run()
        dup = WorkflowIssue.objects.get()
        original = WorkflowIssue.objects.create(workflow=self.wf, kind="problem", title="Original")
        WorkflowIssue.objects.filter(pk=dup.pk).update(status="duplicate", duplicate_of=original)
        self.failed_run()
        original.refresh_from_db()
        self.assertEqual(original.occurrence_count, 2)
        self.assertEqual(WorkflowIssue.objects.count(), 2)

    def test_run_without_failed_step_uses_last_error(self):
        with self.captureOnCommitCallbacks(execute=True):
            WorkflowRun.objects.create(
                workflow=self.wf,
                requested_by=self.admin,
                status="failed",
                inputs={},
                log="ERROR: Device 7 unreachable",
                phase_results={},
            )
        issue = WorkflowIssue.objects.get()
        self.assertEqual(issue.step_name, "")
        self.assertIn("unreachable", issue.description)

    def test_secrets_redacted_in_description(self):
        self.failed_run("login failed password=hunter2")
        self.assertNotIn("hunter2", WorkflowIssue.objects.get().description)


class SnapshotTestCase(_AutoOn, TestCase):
    def test_deleted_run_leaves_excerpt(self):
        run = self.failed_run()
        issue = WorkflowIssue.objects.get()
        run.delete()
        issue.refresh_from_db()
        self.assertIsNone(issue.last_run_id)
        self.assertTrue(issue.log_excerpt_snapshot)
        self.assertNotIn("hunter2", issue.log_excerpt_snapshot)
        self.assertIn("create_vlan", str(log_excerpt(issue, self.admin)))

    def test_queryset_delete_also_snapshots(self):
        self.failed_run()
        WorkflowRun.objects.all().delete()
        self.assertTrue(WorkflowIssue.objects.get().log_excerpt_snapshot)


class RetentionHoldTestCase(_AutoOn, TestCase):
    def age(self, run, days):
        stamp = timezone.now() - dt.timedelta(days=days)
        WorkflowRun.objects.filter(pk=run.pk).update(started=stamp, finished=stamp)

    def test_open_issue_runs_kept_with_cap(self):
        held = self.failed_run()
        loose = WorkflowRun.objects.create(workflow=self.wf, requested_by=self.admin, status="success", inputs={})
        self.age(held, 100)
        self.age(loose, 100)
        policy = build_policy(enabled=True, age=30, unit="days", statuses=["success", "failed"])
        self.assertEqual(open_issue_hold(), (True, 0))  # 0 = kept with no limit
        self.assertEqual(set(eligible_runs(policy).values_list("pk", flat=True)), {loose.pk})
        result = preview(policy)
        self.assertEqual(result["held"], 1)
        self.assertIn("kept because open issues point to it", preview_text(result))
        set_setting("retention_open_issue_hold_days", 60)  # older than the cap: no longer held
        self.assertEqual(set(eligible_runs(policy).values_list("pk", flat=True)), {loose.pk, held.pk})

    def test_closed_issue_or_switch_off_not_held(self):
        held = self.failed_run()
        self.age(held, 100)
        policy = build_policy(enabled=True, age=30, unit="days", statuses=["failed"])
        set_setting("retention_keep_open_issue_runs", False)
        self.assertEqual(eligible_runs(policy).count(), 1)
        set_setting("retention_keep_open_issue_runs", True)
        WorkflowIssue.objects.update(status="resolved")
        self.assertEqual(eligible_runs(policy).count(), 1)

    def test_cleanup_logs_and_keeps(self):
        held = self.failed_run()
        self.age(held, 100)
        messages = []
        result = run_cleanup(
            build_policy(enabled=True, age=30, unit="days", statuses=["failed"]), log=messages.append, trigger="manual"
        )
        self.assertEqual(result["removed"], 0)
        self.assertTrue(WorkflowRun.objects.filter(pk=held.pk).exists())
        self.assertTrue(any("open issues point to" in message for message in messages))


class OwnersTestCase(_IssuesOn, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.wf = workflow()
        cls.other = workflow("other-flow")
        cls.admin = User.objects.create(username="own-admin", is_superuser=True)
        cls.editor = User.objects.create(username="own-editor")
        cls.owner = User.objects.create(username="own-owner")
        cls.member = User.objects.create(username="own-member")
        cls.team = Group.objects.create(name="netops")
        cls.member.groups.add(cls.team)
        grant(cls.editor, ["view", "change"], [Workflow])
        for user in (cls.owner, cls.member):
            grant(user, ["view"], [Workflow])
        cls.owned_run = WorkflowRun.objects.create(
            workflow=cls.wf, requested_by=cls.admin, status="failed", inputs={}, log=LOG
        )
        cls.other_run = WorkflowRun.objects.create(
            workflow=cls.other, requested_by=cls.admin, status="failed", inputs={}, log=LOG
        )

    def api(self, user):
        client = APIClient()
        client.force_authenticate(user)
        return client

    def put(self, user, owners, key="provision-vlan"):
        return self.api(user).put(
            f"{API}/workflows/{key}/owners/", data=json.dumps({"owners": owners}), content_type="application/json"
        )

    def test_put_and_get(self):
        response = self.put(
            self.editor,
            [
                {"type": "user", "name": "own-owner", "role": "owner"},
                {"type": "group", "name": "netops", "role": "backup"},
            ],
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(
            [(row["type"], row["name"], row["role"]) for row in response.json()["owners"]],
            [("group", "netops", "backup"), ("user", "own-owner", "owner")],
        )
        got = self.api(self.owner).get(f"{API}/workflows/provision-vlan/owners/")
        self.assertEqual(len(got.json()["owners"]), 2)

    def test_put_needs_change(self):
        self.assertEqual(self.put(self.owner, []).status_code, 403)

    def test_bad_entries(self):
        self.assertEqual(self.put(self.editor, [{"type": "user", "name": "nobody"}]).status_code, 400)
        self.assertEqual(self.put(self.editor, [{"type": "robot", "name": "x"}]).status_code, 400)
        self.assertEqual(
            self.put(self.editor, [{"type": "user", "name": "own-owner", "role": "boss"}]).status_code, 400
        )

    def test_owners_read_debug_logs_of_their_workflow_only(self):
        self.assertFalse(self.owner.has_perm(VIEW_DEBUG_LOG, self.owned_run))
        self.put(self.editor, [{"type": "user", "name": "own-owner"}, {"type": "group", "name": "netops"}])
        for user in (self.owner, self.member):
            fresh = User.objects.get(pk=user.pk)
            self.assertTrue(fresh.has_perm(VIEW_DEBUG_LOG, self.owned_run))
            self.assertFalse(fresh.has_perm(VIEW_DEBUG_LOG, self.other_run))
            self.assertTrue(is_owner(fresh, self.wf))
        issue = WorkflowIssue.objects.create(workflow=self.wf, kind="problem", title="Seen by owners")
        WorkflowIssue.objects.create(workflow=self.other, kind="problem", title="Not theirs")
        visible = WorkflowIssue.objects.restrict(User.objects.get(pk=self.owner.pk), "view")
        self.assertEqual(list(visible), [issue])

    def test_removing_owners_removes_access(self):
        self.put(self.editor, [{"type": "user", "name": "own-owner"}])
        with self.captureOnCommitCallbacks(execute=True):
            self.put(self.editor, [])
        from nautobot.users.models import ObjectPermission

        permission = ObjectPermission.objects.get(name=OWNERS_PERMISSION)
        self.assertFalse(permission.users.exists())
        self.assertFalse(User.objects.get(pk=self.owner.pk).has_perm(VIEW_DEBUG_LOG, self.owned_run))

    def test_user_or_group_not_both(self):
        from django.db import IntegrityError, transaction

        with self.assertRaises(IntegrityError), transaction.atomic():
            WorkflowOwnership.objects.create(workflow=self.wf, user=self.owner, group=self.team)

    def test_builder_shows_owners(self):
        self.put(self.editor, [{"type": "user", "name": "own-owner"}])
        from nautobot_workflow_engine.views import _owner_config

        config = _owner_config(self.editor, self.wf)
        self.assertTrue(config["owners_can_change"])
        self.assertEqual(config["owners"][0]["name"], "own-owner")
        self.assertFalse(_owner_config(self.owner, self.wf)["owners_can_change"])
        self.assertEqual(_owner_config(self.owner, None)["owners_url"], "")
