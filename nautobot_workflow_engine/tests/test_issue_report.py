"""Issues & Feedback phase 1, PR 3: the Report a problem form, server-side evidence and log excerpts."""

import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from rest_framework.test import APIClient

from nautobot_workflow_engine import issue_evidence
from nautobot_workflow_engine.default_permissions import REPORT_ISSUES, ensure_issue_permissions
from nautobot_workflow_engine.issues import log_excerpt
from nautobot_workflow_engine.models import Workflow, WorkflowIssue, WorkflowRun
from nautobot_workflow_engine.settings_helpers import (
    DEFAULTS,
    SETTING_KEYS,
    SETTING_META,
    issue_reports_per_hour,
)
from nautobot_workflow_engine.tests.test_issues import API, LOG, _IssuesOn, grant, set_setting, workflow

User = get_user_model()
REPORT = "plugins:nautobot_workflow_engine:workflowissue_report"
SECRET_LINE = "[main] Action 'create_vlan' failed: VLAN 4100 is outside 1-4094 password=hunter2"


class LogRangeTestCase(SimpleTestCase):
    """Which lines of the log explain a failure."""

    LINES = [f"line {n}" for n in range(1, 31)]

    def text(self, *lines):
        return "\n".join(lines)

    def test_a_failed_step_runs_from_its_start_to_the_end_of_its_traceback(self):
        found = issue_evidence.log_range(LOG, 200, phase="main", step="create_vlan")
        self.assertEqual(found, (1, 7))
        self.assertIn("ValueError", LOG.splitlines()[found[1] - 1])

    def test_the_block_stops_before_the_next_step_starts(self):
        log = self.text(
            "[main] Starting action 'a' (nautobot)",
            "[main] Action 'a' failed: boom",
            "ValueError: boom",
            "[main] Starting action 'b' (nautobot)",
            "[main] Action 'b' ended success",
        )
        # Lines before are added up to the limit, so the block ends where the next step starts.
        self.assertEqual(issue_evidence.log_range(log, 200, phase="main", step="a"), (1, 3))

    def test_it_uses_the_last_start_when_a_step_name_repeats(self):
        log = self.text(
            "[main] Starting action 'a' (nautobot)",
            "[main] Starting action 'a' (nautobot)",
            "[main] Action 'a' failed: boom",
        )
        self.assertEqual(issue_evidence.log_range(log, 200, phase="main", step="a"), (1, 3))

    def test_a_long_block_keeps_its_end_where_the_failure_is(self):
        log = self.text(*(["[main] Starting action 'a' (nautobot)"] + [f"noise {n}" for n in range(400)]))
        first, last = issue_evidence.log_range(log, 200, phase="main", step="a")
        self.assertEqual((first, last), (202, 401))
        self.assertEqual(last - first + 1, 200)

    def test_lines_before_fill_the_limit(self):
        log = self.text(*(self.LINES + ["[main] Starting action 'a' (nautobot)", "ValueError: boom"]))
        self.assertEqual(issue_evidence.log_range(log, 10, phase="main", step="a"), (23, 32))

    def test_without_a_failed_step_the_last_error_block_is_used(self):
        log = self.text(
            "[pre] ok", "ERROR: first", "later", "ERROR: second", "Traceback (most recent call last):", "KeyError: 'x'"
        )
        self.assertEqual(issue_evidence.log_range(log, 3), (4, 6))
        # With room to spare, lines before the block are added too.
        self.assertEqual(issue_evidence.log_range(log, 200), (1, 6))

    def test_a_step_that_failed_before_it_started_is_found_by_its_failure_line(self):
        log = self.text(
            "[main] Executing 1 action(s)", "[main] Action 'a' failed while evaluating when: bad", "[main] done"
        )
        self.assertEqual(issue_evidence.log_range(log, 200, phase="main", step="a"), (1, 3))

    def test_nothing_to_point_at(self):
        self.assertIsNone(issue_evidence.log_range("", 200))
        self.assertIsNone(issue_evidence.log_range("all fine\nstill fine", 200))
        self.assertIsNone(issue_evidence.log_range(LOG, 0, phase="main", step="create_vlan"))

    def test_the_exception_class_comes_from_the_traceback(self):
        self.assertEqual(issue_evidence.error_type_from_log(LOG, 1, 7), "ValueError")
        self.assertEqual(issue_evidence.error_type_from_log("KeyError", 1, 1), "KeyError")
        self.assertEqual(issue_evidence.error_type_from_log("plain words", 1, 1), "")


class FailingStepTestCase(SimpleTestCase):
    """The first failed step, in run order."""

    class _Run:
        def __init__(self, results):
            self.phase_results = results

    def test_the_first_failed_step_in_phase_order(self):
        run = self._Run(
            {
                "post": {"results": {"notify": {"status": "failed", "error": "late"}}},
                "main": {"results": {"ok": {"status": "success"}, "bad": {"status": "failed", "error": "x"}}},
            }
        )
        self.assertEqual(issue_evidence.failing_step(run)[:2], ("main", "bad"))

    def test_nothing_failed(self):
        self.assertIsNone(issue_evidence.failing_step(self._Run({"main": {"results": {"a": {"status": "skipped"}}}})))
        self.assertIsNone(issue_evidence.failing_step(self._Run(None)))

    def test_inputs_are_redacted_and_capped(self):
        run = type("R", (), {"inputs": {"site": "DAL1", "api_token": "abc", "note": "x" * 40_000, "tail": "y"}})()
        shown = issue_evidence.redacted_inputs(run)
        self.assertEqual(shown["api_token"], "[REDACTED]")
        self.assertIn("_left_out", shown)
        self.assertLessEqual(len(json.dumps(shown)), issue_evidence.MAX_INPUTS_BYTES + 200)


class SettingTestCase(SimpleTestCase):
    """The per-person limit is a setting on the Issues card."""

    def test_default_and_meta(self):
        self.assertEqual(DEFAULTS["issues_user_reports_per_hour"], 10)
        self.assertEqual(SETTING_META["issues_user_reports_per_hour"][2], "issues")
        self.assertIn("issues_user_reports_per_hour", SETTING_KEYS)

    def test_the_value_is_kept_between_zero_and_the_maximum(self):
        with patch("nautobot_workflow_engine.settings_helpers.get_setting", return_value="-4"):
            self.assertEqual(issue_reports_per_hour(), 0)
        with patch("nautobot_workflow_engine.settings_helpers.get_setting", return_value="junk"):
            self.assertEqual(issue_reports_per_hour(), 10)


class _ReportersMixin(_IssuesOn):
    """A failed run and three people: one who can only report, one who can also read Debug Logs, and an outsider."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.wf = workflow()
        cls.admin = User.objects.create(username="rep-admin", is_superuser=True, is_staff=True)
        cls.reporter = User.objects.create(username="rep-plain")
        cls.reader = User.objects.create(username="rep-reader")
        cls.outsider = User.objects.create(username="rep-outsider")
        for user in (cls.reporter, cls.reader):
            grant(user, ["view", "run"], [WorkflowRun, Workflow])
        grant(cls.reader, ["view_debug_log"], [WorkflowRun])
        cls.failed_run = WorkflowRun.objects.create(
            workflow=cls.wf,
            requested_by=cls.admin,
            inputs={"site": "DAL1", "api_token": "s3cret-token"},
            status="failed",
            log=LOG,
            phase_results={
                "main": {"results": {"create_vlan": {"status": "failed", "error": "VLAN 4100 is outside 1-4094"}}}
            },
        )

    def setUp(self):
        super().setUp()
        ensure_issue_permissions(force=True)
        from nautobot.users.models import ObjectPermission

        permission = ObjectPermission.objects.get(name=REPORT_ISSUES)
        permission.users.add(self.reporter, self.reader)

    def post(self, user, data, **extra):
        self.client.force_login(user)
        return self.client.post(reverse(REPORT), data, **extra)

    def report(self, **extra):
        data = {"kind": "problem", "title": "VLAN step fails", "actual": "Run failed", "run": str(self.failed_run.pk)}
        data.update(extra)
        return data


class CaptureTestCase(_ReportersMixin, TestCase):
    """The server takes the evidence from the run, and the log is read only by people who may see it."""

    def test_a_plain_reporter_gets_a_pointer_and_no_log_content(self):
        fields = issue_evidence.capture(self.failed_run, self.reporter)
        self.assertEqual((fields["phase"], fields["step_name"]), ("main", "create_vlan"))
        self.assertEqual((fields["log_source"], fields["log_first_line"], fields["log_last_line"]), ("debug", 1, 7))
        self.assertNotIn("error_type", fields)
        self.assertEqual(fields["inputs"]["api_token"], "[REDACTED]")
        self.assertNotIn("hunter2", json.dumps(fields, default=str))
        self.assertNotIn("Traceback", json.dumps(fields, default=str))

    def test_a_reader_also_gets_the_exception_class(self):
        self.assertEqual(issue_evidence.capture(self.failed_run, self.reader)["error_type"], "ValueError")

    def test_a_run_that_did_not_fail_has_no_pointer(self):
        ok = WorkflowRun.objects.create(
            workflow=self.wf, requested_by=self.admin, status="success", log="all fine", inputs={}
        )
        fields = issue_evidence.capture(ok, self.reader)
        self.assertNotIn("log_source", fields)
        self.assertNotIn("step_name", fields)

    def test_lines_setting_zero_turns_the_pointer_off(self):
        set_setting("issues_log_excerpt_lines", 0)
        self.assertNotIn("log_source", issue_evidence.capture(self.failed_run, self.reader))

    def test_the_line_cap_follows_the_setting(self):
        set_setting("issues_log_excerpt_lines", 3)
        fields = issue_evidence.capture(self.failed_run, self.reader)
        self.assertEqual((fields["log_first_line"], fields["log_last_line"]), (5, 7))


class ReportFormTestCase(_ReportersMixin, TestCase):
    """The page, who may use it, and what a report stores."""

    def test_off_means_404(self):
        set_setting("issues_enabled", False)
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(reverse(REPORT)).status_code, 404)
        self.assertEqual(self.post(self.admin, self.report()).status_code, 404)

    def test_needs_the_report_permission(self):
        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(reverse(REPORT)).status_code, 403)
        self.assertEqual(self.post(self.outsider, self.report()).status_code, 403)
        self.assertEqual(WorkflowIssue.objects.count(), 0)

    def test_the_form_for_a_run_says_what_is_sent_and_hides_log_lines_from_a_plain_reporter(self):
        self.client.force_login(self.reporter)
        page = self.client.get(f"{reverse(REPORT)}?run={self.failed_run.pk}").content.decode()
        self.assertIn("What is sent with your report", page)
        self.assertIn("create_vlan", page)
        self.assertIn("View debug logs", page)
        self.assertNotIn("hunter2", page)
        self.assertNotIn("Traceback", page)
        self.assertNotIn("nwe-report-lines", page)

    def test_the_form_shows_redacted_log_lines_to_someone_who_may_read_them(self):
        self.client.force_login(self.reader)
        page = self.client.get(f"{reverse(REPORT)}?run={self.failed_run.pk}").content.decode()
        self.assertIn("nwe-report-lines", page)
        self.assertIn("Traceback (most recent call last)", page)
        self.assertNotIn("hunter2", page)
        self.assertIn("password=[REDACTED]", page)

    def test_a_run_you_cannot_see_is_a_404(self):
        outsider_run = WorkflowRun.objects.create(workflow=self.wf, requested_by=self.admin, status="failed", inputs={})
        grant(self.outsider, [], [WorkflowRun])  # no view action
        from nautobot.users.models import ObjectPermission

        ObjectPermission.objects.get(name=REPORT_ISSUES).users.add(self.outsider)
        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(f"{reverse(REPORT)}?run={outsider_run.pk}").status_code, 404)
        response = self.post(self.outsider, self.report(run=str(outsider_run.pk)))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(WorkflowIssue.objects.count(), 0)

    def test_a_report_about_a_run_stores_server_side_evidence_and_ignores_forged_fields(self):
        response = self.post(
            self.reporter,
            self.report(
                description="It worked yesterday. password=hunter2",
                inputs='{"site": "FORGED"}',
                step_name="forged",
                error_type="Forged",
                log_first_line="99",
                log_last_line="100",
                log_excerpt_snapshot="stolen log text",
                phase="post",
                reporter=str(self.admin.pk),
                status="resolved",
            ),
        )
        issue = WorkflowIssue.objects.get()
        self.assertRedirects(response, issue.get_absolute_url(), fetch_redirect_response=False)
        self.assertEqual(issue.reporter, self.reporter)
        self.assertEqual(issue.status, "new")
        self.assertEqual(issue.kind, "problem")
        self.assertEqual((issue.workflow, issue.first_run, issue.last_run), (self.wf, self.failed_run, self.failed_run))
        self.assertEqual((issue.phase, issue.step_name), ("main", "create_vlan"))
        self.assertEqual((issue.log_source, issue.log_first_line, issue.log_last_line), ("debug", 1, 7))
        self.assertEqual(issue.error_type, "")
        self.assertEqual(issue.log_excerpt_snapshot, "")
        self.assertEqual(issue.inputs["site"], "DAL1")
        self.assertEqual(issue.inputs["api_token"], "[REDACTED]")
        self.assertNotIn("hunter2", issue.description)
        self.assertIn("password=[REDACTED]", issue.description)

    def test_a_reader_report_keeps_the_exception_class(self):
        self.post(self.reader, self.report())
        self.assertEqual(WorkflowIssue.objects.get().error_type, "ValueError")

    def test_the_reporter_sees_their_report_but_not_the_log_lines(self):
        self.post(self.reporter, self.report())
        issue = WorkflowIssue.objects.get()
        self.client.force_login(self.reporter)
        page = self.client.get(issue.get_absolute_url()).content.decode()
        self.assertIn("VLAN step fails", page)
        self.assertNotIn("Traceback", page)
        self.assertNotIn("hunter2", page)
        self.assertEqual(log_excerpt(issue, self.reporter)["shown"], False)
        self.client.force_login(self.reader)
        grant(self.reader, ["view"], [WorkflowIssue])
        shown = log_excerpt(issue, self.reader)
        self.assertTrue(shown["shown"])
        self.assertIn("Traceback", shown["text"])
        self.assertNotIn("hunter2", shown["text"])

    def test_a_workflow_report_has_no_run_evidence(self):
        self.post(self.reporter, {"kind": "question", "title": "How do I?", "workflow": str(self.wf.pk)})
        issue = WorkflowIssue.objects.get()
        self.assertEqual(issue.workflow, self.wf)
        self.assertIsNone(issue.first_run)
        self.assertEqual(issue.log_source, "")
        self.assertEqual(issue.inputs, {})

    def test_the_launch_link_prefills_the_workflow(self):
        self.client.force_login(self.reporter)
        page = self.client.get(f"{reverse(REPORT)}?workflow={self.wf.key}").content.decode()
        self.assertIn(self.wf.name, page)
        self.assertEqual(self.client.get(f"{reverse(REPORT)}?workflow=nope").status_code, 404)

    def test_feature_requests_can_be_turned_off(self):
        set_setting("issues_allow_feature_requests", False)
        response = self.post(self.reporter, {"kind": "feature_request", "title": "More"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(WorkflowIssue.objects.count(), 0)
        self.assertNotIn("feature_request", self.client.get(reverse(REPORT)).content.decode())

    def test_a_feature_request_is_accepted(self):
        self.post(self.reporter, {"kind": "feature_request", "title": "Add a dry run", "description": "Please"})
        self.assertEqual(WorkflowIssue.objects.get().kind, "feature_request")

    def test_a_title_is_required_and_the_form_says_so(self):
        response = self.post(self.reporter, {"kind": "problem", "title": ""})
        self.assertEqual(response.status_code, 400)
        self.assertContains(response, "This field is required", status_code=400)

    def test_the_hourly_limit_stops_the_next_report_politely(self):
        set_setting("issues_user_reports_per_hour", 2)
        for number in range(2):
            self.assertEqual(self.post(self.reporter, self.report(title=f"One {number}")).status_code, 302)
        response = self.post(self.reporter, self.report(title="Three"))
        self.assertContains(response, "which is the limit", status_code=400)
        self.assertEqual(WorkflowIssue.objects.count(), 2)
        # Someone else is not affected.
        self.assertEqual(self.post(self.reader, self.report()).status_code, 302)

    def test_zero_means_no_limit(self):
        set_setting("issues_user_reports_per_hour", 0)
        for number in range(12):
            self.post(self.reporter, self.report(title=f"Report {number}"))
        self.assertEqual(WorkflowIssue.objects.count(), 12)


class EntryPointsTestCase(_ReportersMixin, TestCase):
    """Launch and run pages offer the link only to people who can report, and only while the feature is on."""

    def launch(self, user):
        self.client.force_login(user)
        return self.client.get(reverse("plugins:nautobot_workflow_engine:workflow_launch", kwargs={"key": self.wf.key}))

    def run_page(self, user):
        self.client.force_login(user)
        return self.client.get(
            reverse("plugins:nautobot_workflow_engine:workflow_run", kwargs={"pk": self.failed_run.pk})
        )

    def test_links_for_a_reporter(self):
        self.assertContains(self.launch(self.reporter), f"{reverse(REPORT)}?workflow={self.wf.key}")
        self.assertContains(self.run_page(self.reporter), f"{reverse(REPORT)}?run={self.failed_run.pk}")

    def test_no_links_without_the_permission(self):
        grant(self.outsider, ["view", "run"], [WorkflowRun, Workflow])
        self.assertNotContains(self.launch(self.outsider), "nwe-report-problem")
        self.assertNotContains(self.run_page(self.outsider), "nwe-report-run-problem")

    def test_no_links_while_the_feature_is_off(self):
        set_setting("issues_enabled", False)
        self.assertNotContains(self.launch(self.admin), "nwe-report-problem")
        self.assertNotContains(self.run_page(self.admin), "nwe-report-run-problem")


class ApiReportTestCase(_ReportersMixin, TestCase):
    """REST reports get the same server-side evidence and the same limit."""

    def client_for(self, user):
        client = APIClient()
        client.force_authenticate(user)
        return client

    def test_evidence_fields_a_client_sends_are_ignored(self):
        response = self.client_for(self.reporter).post(
            f"{API}/issues/",
            {
                "title": "API report",
                "run": str(self.failed_run.pk),
                "inputs": {"site": "FORGED"},
                "step_name": "forged",
                "log_first_line": 50,
                "log_excerpt_snapshot": "stolen",
                "error_type": "Forged",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()["first_run"], str(self.failed_run.pk))
        issue = WorkflowIssue.objects.get()
        self.assertEqual((issue.step_name, issue.log_first_line, issue.log_last_line), ("create_vlan", 1, 7))
        self.assertEqual(issue.inputs["site"], "DAL1")
        self.assertEqual((issue.error_type, issue.log_excerpt_snapshot), ("", ""))

    def test_the_limit_answers_429(self):
        set_setting("issues_user_reports_per_hour", 1)
        client = self.client_for(self.reporter)
        self.assertEqual(client.post(f"{API}/issues/", {"title": "One"}, format="json").status_code, 201)
        response = client.post(f"{API}/issues/", {"title": "Two"}, format="json")
        self.assertEqual(response.status_code, 429)
        self.assertIn("which is the limit", response.json()["detail"])
