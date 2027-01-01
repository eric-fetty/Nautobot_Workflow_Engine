"""Dashboard polish: summary tiles, drill-down links and vendored Chart.js."""

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from nautobot_workflow_engine.models import Workflow, WorkflowRun

User = get_user_model()


class DashboardPolishTestCase(TestCase):
    """The dashboard summarises runs and links each number to the matching Run History view."""

    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create(username="dash-admin", is_superuser=True)
        cls.other = User.objects.create(username="dash-other")
        cls.lab = Workflow.objects.create(
            name="Lab workflow",
            key="lab-workflow",
            category="Lab",
            manual_duration_minutes=30,
            raw_definition={},
            enabled=True,
        )
        cls.net = Workflow.objects.create(
            name="Net workflow", key="net-workflow", category="Networking", raw_definition={}, enabled=True
        )
        make = WorkflowRun.objects.create
        make(workflow=cls.lab, requested_by=cls.admin, status="success", form_duration_seconds=60, inputs={})
        make(workflow=cls.lab, requested_by=cls.admin, status="success", form_duration_seconds=60, inputs={})
        make(workflow=cls.lab, requested_by=cls.other, status="failed", inputs={})
        make(workflow=cls.net, requested_by=cls.other, status="canceled", inputs={})
        cls.url = reverse("plugins:nautobot_workflow_engine:workflow_report")

    def setUp(self):
        self.client.force_login(self.admin)

    def test_tiles_count_runs_failures_and_success_rate(self):
        tiles = self.client.get(self.url).context["tiles"]
        self.assertEqual(tiles["runs"], 4)
        self.assertEqual(tiles["failed"], 1)
        # Canceled runs are left out of the success rate: 2 of 3.
        self.assertEqual(tiles["success_rate"], 67)

    def test_time_saved_tile_uses_manual_effort(self):
        tiles = self.client.get(self.url).context["tiles"]
        self.assertEqual(tiles["time_saved_runs"], 2)
        self.assertGreater(tiles["time_saved_minutes"], 0)

    def test_tiles_follow_the_category_filter(self):
        tiles = self.client.get(self.url, {"category": "Lab"}).context["tiles"]
        self.assertEqual(tiles["runs"], 3)
        self.assertIn("category=Lab", tiles["runs_url"])

    def test_drilldown_links_set_every_remembered_filter(self):
        context = self.client.get(self.url, {"category": "Lab", "user": str(self.other.pk)}).context
        tiles = context["tiles"]
        for key in ("workflow=", "status=", "user=dash-other", "category=Lab", "time_range=30d", "start=", "end="):
            self.assertIn(key, tiles["runs_url"])
        self.assertIn("status=failed", tiles["failed_url"])
        self.assertIn("user=dash-other", tiles["failed_url"])
        statuses = {row["status"]: row for row in context["status_links"]}
        self.assertIn("status=failed", statuses["failed"]["url"])
        self.assertIn("category=Lab", statuses["failed"]["url"])

    def test_workflow_bars_link_to_that_workflow(self):
        context = self.client.get(self.url).context
        popular = {row["workflow__key"]: row["url"] for row in context["workflow_summary"]}
        self.assertIn("workflow=lab-workflow", popular["lab-workflow"])
        rates = {row["workflow"].key: row["url"] for row in context["workflows_with_stats"]}
        self.assertIn("workflow=net-workflow", rates["net-workflow"])

    def test_chartjs_is_vendored_and_loaded_once(self):
        html = self.client.get(self.url).content.decode()
        self.assertNotIn("cdn.jsdelivr.net", html)
        self.assertEqual(html.count("vendor/chart.umd.js"), 1)
        self.assertIn('id="nwe-dash-charts"', html)
        self.assertNotIn("Usage by Category", html)
