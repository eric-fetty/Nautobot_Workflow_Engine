"""Run History polish: filter chips, status shortcuts, row links and Form time."""

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from nautobot_workflow_engine.models import Workflow, WorkflowRun

User = get_user_model()


class RunHistoryPolishTestCase(TestCase):
    """The Run History page shows every active filter and links each row to its run."""

    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create(username="rh-admin", is_superuser=True)
        cls.lab = Workflow.objects.create(name="Lab workflow", key="lab-workflow", category="Lab", raw_definition={})
        cls.net = Workflow.objects.create(
            name="Net workflow", key="net-workflow", category="Networking", raw_definition={}
        )
        cls.lab_failed = WorkflowRun.objects.create(
            workflow=cls.lab, requested_by=cls.admin, status="failed", inputs={}
        )
        cls.net_failed = WorkflowRun.objects.create(
            workflow=cls.net,
            requested_by=cls.admin,
            status="failed",
            form_duration_seconds=12,
            inputs={},
        )
        cls.net_ok = WorkflowRun.objects.create(workflow=cls.net, requested_by=cls.admin, status="success", inputs={})
        cls.url = reverse("plugins:nautobot_workflow_engine:workflow_run_list")

    def setUp(self):
        self.client.force_login(self.admin)

    def _chips(self, response):
        return {chip["key"]: chip for chip in response.context["active_filters"]}

    def test_category_filter_from_the_url_shows_a_chip(self):
        response = self.client.get(self.url, {"status": "failed", "category": "Lab"})
        self.assertEqual(response.status_code, 200)
        chips = self._chips(response)
        self.assertIn("category", chips)
        self.assertEqual(chips["category"]["value"], "Lab")
        self.assertIn("status", chips)
        self.assertContains(response, 'data-filter="category"')
        self.assertContains(response, "Lab workflow")
        self.assertNotContains(response, "Net workflow")

    def test_remembered_category_still_shows_a_chip_on_a_later_visit(self):
        self.client.get(self.url, {"category": "Lab", "time_range": "30d"})
        response = self.client.get(self.url)
        chips = self._chips(response)
        self.assertEqual(chips["category"]["value"], "Lab")
        self.assertEqual(chips["time_range"]["value"], "Last 30 days")

    def test_removing_a_chip_clears_the_remembered_filter(self):
        response = self.client.get(self.url, {"status": "failed", "category": "Lab"})
        remove = self._chips(response)["category"]["remove_url"]
        self.assertIn("category=", remove)
        self.assertIn("status=failed", remove)
        response = self.client.get(remove)
        chips = self._chips(response)
        self.assertNotIn("category", chips)
        self.assertIn("status", chips)
        self.assertContains(response, "Net workflow")

    def test_search_shows_a_chip(self):
        response = self.client.get(self.url, {"q": "Net"})
        self.assertEqual(self._chips(response)["q"]["value"], "Net")

    def test_status_shortcuts_keep_other_filters(self):
        response = self.client.get(self.url, {"category": "Lab"})
        shortcuts = {chip["label"]: chip for chip in response.context["status_chips"]}
        self.assertEqual(list(shortcuts), ["All", "Failed", "Running", "Pending"])
        self.assertIn("status=failed", shortcuts["Failed"]["url"])
        self.assertIn("category=Lab", shortcuts["Failed"]["url"])
        self.assertTrue(shortcuts["All"]["active"])

    def test_rows_link_to_the_run_and_have_no_actions_column(self):
        response = self.client.get(self.url, {"reset": "1"})
        html = response.content.decode()
        self.assertIn(self.net_ok.get_absolute_url(), html)
        self.assertNotIn("<th>Actions</th>", html)
        self.assertNotIn("mdi-eye", html)

    def test_form_time_is_a_dash_when_not_recorded(self):
        response = self.client.get(self.url, {"reset": "1"})
        rows = {run.pk: run for run in response.context["workflow_runs"]}
        self.assertIsNone(rows[self.lab_failed.pk].form_duration_seconds)
        html = response.content.decode()
        self.assertIn("12s", html)
        self.assertNotIn(">60s<", html)
        self.assertIn("Not recorded", html)

    def test_category_and_time_range_selects_are_shown(self):
        response = self.client.get(self.url, {"reset": "1"})
        self.assertContains(response, 'id="nwe-filter-category"')
        self.assertContains(response, 'id="nwe-filter-range"')
        self.assertContains(response, 'id="per-page-select"')

    def test_leaving_a_custom_range_clears_it(self):
        self.client.get(self.url, {"time_range": "custom", "start": "2020-01-01T00:00", "end": "2020-01-02T00:00"})
        response = self.client.get(self.url, {"time_range": "365d"})
        self.assertEqual(response.context["selected_start"], "")
        self.assertEqual(self._chips(response)["time_range"]["value"], "Last 365 days")
