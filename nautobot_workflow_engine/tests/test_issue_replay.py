"""Issues & Feedback, phase 2 PR 8: replay pack and the real debug re-run with its safety guards."""

import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse
from rest_framework.test import APIClient

from nautobot_workflow_engine.models import ChangeFreeze, Workflow, WorkflowIssue, WorkflowRun
from nautobot_workflow_engine.tests.test_change_freezes import one_time
from nautobot_workflow_engine.tests.test_issues import API, _IssuesOn, failed_issue, grant, workflow

User = get_user_model()
DELAY = "nautobot_workflow_engine.tasks.execute_workflow_task.delay"


class _ReplayBase(_IssuesOn, TestCase):
    def setUp(self):
        super().setUp()
        self.wf = workflow("replay-wf")
        self.author = User.objects.create_user(username="rp-author", password="pw")
        self.viewer = User.objects.create_user(username="rp-viewer", password="pw")
        self.norun = User.objects.create_user(username="rp-norun", password="pw")
        grant(self.author, ["view", "run"], [Workflow])
        grant(self.author, ["view", "view_debug_log"], [WorkflowRun])
        grant(self.author, ["view"], [WorkflowIssue])
        grant(self.viewer, ["view"], [WorkflowIssue, Workflow, WorkflowRun])
        grant(self.norun, ["view"], [WorkflowIssue, Workflow])
        grant(self.norun, ["view", "view_debug_log"], [WorkflowRun])
        self.issue = failed_issue(self.wf, self.author)
        self.original = self.issue.last_run

    def api(self, user):
        client = APIClient()
        client.force_authenticate(user)
        return client

    def pack_url(self):
        return f"{API}/issues/{self.issue.pk}/replay-pack/"

    def rerun_url(self):
        return f"{API}/issues/{self.issue.pk}/debug-rerun/"


class ReplayPackTest(_ReplayBase):
    def test_pack_contents_and_redaction(self):
        response = self.api(self.author).get(self.pack_url())
        self.assertEqual(response.status_code, 200, response.content)
        pack = response.json()
        self.assertEqual(pack["issue"], self.issue.reference)
        self.assertEqual(pack["inputs"]["site"], "DAL1")
        self.assertEqual(pack["inputs"]["api_token"], "[REDACTED]")
        self.assertNotIn("s3cret", json.dumps(pack))
        self.assertNotIn("hunter2", json.dumps(pack))
        self.assertIsNotNone(pack["workflow"]["definition"])
        self.assertEqual(pack["workflow"]["definition_source"], "run_snapshot")
        self.assertIn("create_vlan", pack["log_excerpt"]["text"])
        self.assertTrue(pack["traceback"].startswith("Traceback (most recent call last):"))
        self.assertIn("ValueError: VLAN 4100", pack["traceback"])
        self.assertIn("expected", pack["reporter_note"])
        self.assertIn("engine", pack["environment"])
        self.assertIn("log_excerpt", pack["untrusted_fields"])

    def test_download_headers(self):
        inline = self.api(self.author).get(self.pack_url())
        self.assertNotIn("attachment", inline.get("Content-Disposition", ""))
        response = self.api(self.author).get(self.pack_url() + "?download=1")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response["Content-Disposition"], f'attachment; filename="{self.issue.reference}-replay-pack.json"'
        )
        self.assertEqual(json.loads(response.content)["issue"], self.issue.reference)

    def test_needs_debug_log_permission(self):
        self.assertEqual(self.api(self.viewer).get(self.pack_url()).status_code, 403)

    def test_ui_download_and_button(self):
        client = Client()
        client.force_login(self.author)
        page = client.get(self.issue.get_absolute_url())
        self.assertContains(page, "Download replay pack")
        self.assertContains(page, "Re-run with debug logging")
        url = reverse("plugins:nautobot_workflow_engine:workflowissue_replay_pack", kwargs={"pk": self.issue.pk})
        response = client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertIn("attachment", response["Content-Disposition"])


class DebugRerunTest(_ReplayBase):
    @patch(DELAY)
    def test_happy_path_records_links_and_event(self, delay):
        response = self.api(self.author).post(self.rerun_url(), {}, format="json")
        self.assertEqual(response.status_code, 201, response.content)
        run = WorkflowRun.objects.get(pk=response.json()["run"])
        self.assertTrue(run.debug_logging)
        self.assertEqual(run.rerun_of_id, self.original.pk)
        self.assertEqual(run.issue_id, self.issue.pk)
        self.assertEqual(run.requested_by_id, self.author.pk)
        self.assertEqual(run.inputs, self.original.inputs)
        self.assertEqual(run.status, "running")
        self.assertIn("Debug re-run of", run.log)
        delay.assert_called_once_with(run.pk)
        comment = self.issue.comments.filter(kind="system").latest("created")
        self.assertIn(f"Debug re-run {run.pk}", comment.body)

    @patch(DELAY)
    def test_needs_run_permission(self, delay):
        response = self.api(self.norun).post(self.rerun_url(), {}, format="json")
        self.assertEqual(response.status_code, 403)
        self.assertIn("run permission", response.json()["detail"])
        delay.assert_not_called()
        self.assertFalse(WorkflowRun.objects.filter(debug_logging=True).exists())

    @patch(DELAY)
    def test_needs_debug_log_permission(self, delay):
        response = self.api(self.viewer).post(self.rerun_url(), {}, format="json")
        self.assertEqual(response.status_code, 403)
        delay.assert_not_called()

    @patch(DELAY)
    def test_change_freeze_blocks(self, delay):
        one_time()
        response = self.api(self.author).post(self.rerun_url(), {}, format="json")
        self.assertEqual(response.status_code, 409, response.content)
        delay.assert_not_called()
        blocked = WorkflowRun.objects.get(debug_logging=True)
        self.assertEqual(blocked.status, "blocked")
        self.assertTrue(ChangeFreeze.objects.exists())
        self.assertIn("blocked by a change freeze", self.issue.comments.filter(kind="system").latest("created").body)

    @patch(DELAY)
    def test_skips_approval(self, delay):
        self.wf.approval_required = True
        self.wf.save()
        with patch("nautobot_workflow_engine.scheduling.create_approval_gated_immediate_schedule") as approval:
            response = self.api(self.author).post(self.rerun_url(), {}, format="json")
        self.assertEqual(response.status_code, 201, response.content)
        approval.assert_not_called()
        run = WorkflowRun.objects.get(pk=response.json()["run"])
        self.assertTrue(run.approval_bypassed)
        self.assertNotEqual(run.status, "pending_approval")
        self.assertTrue(response.json()["approval_bypassed"])
        delay.assert_called_once()

    @patch(DELAY)
    def test_one_at_a_time(self, delay):
        first = self.api(self.author).post(self.rerun_url(), {}, format="json")
        self.assertEqual(first.status_code, 201)
        second = self.api(self.author).post(self.rerun_url(), {}, format="json")
        self.assertEqual(second.status_code, 409)

    @patch(DELAY)
    def test_ui_post_only_and_csrf(self, delay):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.author)
        url = reverse("plugins:nautobot_workflow_engine:workflowissue_debug_rerun", kwargs={"pk": self.issue.pk})
        self.assertEqual(client.get(url).status_code, 405)
        self.assertIn(client.post(url).status_code, (403, 404))  # CSRF rejected (Nautobot answers 404)
        delay.assert_not_called()
        client = Client()
        client.force_login(self.author)
        response = client.post(url)
        self.assertEqual(response.status_code, 302)
        run = WorkflowRun.objects.get(debug_logging=True)
        self.assertEqual(response["Location"], run.get_absolute_url())
        page = client.get(run.get_absolute_url())
        self.assertContains(page, "nwe-run-debug-rerun")

    def test_button_hidden_without_run_permission(self):
        client = Client()
        client.force_login(self.norun)
        page = client.get(self.issue.get_absolute_url())
        self.assertNotContains(page, "Re-run with debug logging")
