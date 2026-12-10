"""Typical run time on the launch page: median of recent successful runs, appended to the muted help line under "When should it run?"."""

import datetime as dt

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from nautobot_workflow_engine.datasources import save_workflow_definition
from nautobot_workflow_engine.launch_ui import TYPICAL_RUNTIME_SAMPLE_SIZE, typical_runtime
from nautobot_workflow_engine.models import WorkflowRun

User = get_user_model()


class TypicalRuntimeTestCase(TestCase):
    """The median of the last successful runs, hidden until there are three of them."""

    def setUp(self):
        self.user = User.objects.create(username="typical-runner", is_superuser=True)
        self.client.force_login(self.user)
        self.workflow = save_workflow_definition(
            {
                "key": "typical-flow",
                "name": "Typical flow",
                "inputs": [{"key": "reason", "label": "Reason", "type": "string"}],
                "actions": [{"type": "awx", "name": "push", "template_id": 3}],
            },
            source_repo=None,
        )
        self.url = reverse("plugins:nautobot_workflow_engine:workflow_launch", kwargs={"key": self.workflow.key})
        self.now = timezone.now()

    def _run(self, seconds, status="success", finished_ago_minutes=10, scheduled_after=None):
        run = WorkflowRun.objects.create(workflow=self.workflow, requested_by=self.user, status=status, inputs={})
        started = self.now - dt.timedelta(minutes=finished_ago_minutes, seconds=seconds or 0)
        fields = {
            "started": started,
            "finished": started + dt.timedelta(seconds=seconds) if seconds is not None else None,
        }
        if scheduled_after is not None:
            fields["scheduled_for"] = started + dt.timedelta(minutes=scheduled_after)
        WorkflowRun.objects.filter(pk=run.pk).update(**fields)
        return run

    def _page(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def test_hidden_with_fewer_than_three_successful_runs(self):
        self.assertIsNone(typical_runtime(self.workflow))
        self._run(120)
        self._run(130)
        self.assertIsNone(typical_runtime(self.workflow))
        self.assertNotIn("Usually takes", self._page())

    def test_median_of_successful_runs_in_the_timing_help(self):
        for seconds in (60, 120, 600):
            self._run(seconds)
        self.assertEqual(typical_runtime(self.workflow), "Usually takes about 2 min (last 3 successful runs)")
        page = self._page()
        timing = page.split('id="nwe-timing-title"')[1].split('id="nwe-launch-timing"')[0]
        self.assertIn("Usually takes about 2 min (last 3 successful runs).", timing)

    def test_under_a_minute_reads_naturally(self):
        for _ in range(3):
            self._run(20)
        self.assertEqual(typical_runtime(self.workflow), "Usually takes under a minute (last 3 successful runs)")

    def test_failed_and_unfinished_runs_are_left_out(self):
        for seconds in (120, 120, 120):
            self._run(seconds)
        self._run(9000, status="failed")
        self._run(9000, status="canceled")
        self._run(None, status="running")
        self.assertEqual(typical_runtime(self.workflow), "Usually takes about 2 min (last 3 successful runs)")

    def test_only_the_most_recent_runs_count(self):
        # Old runs took an hour; the most recent 20 took 2 minutes.
        for i in range(5):
            self._run(3600, finished_ago_minutes=10000 + i)
        for i in range(TYPICAL_RUNTIME_SAMPLE_SIZE):
            self._run(120, finished_ago_minutes=10 + i)
        self.assertEqual(typical_runtime(self.workflow), "Usually takes about 2 min (last 20 successful runs)")

    def test_runs_booked_well_ahead_of_their_schedule_are_left_out(self):
        for seconds in (120, 120, 120):
            self._run(seconds)
        # Booked two days before it was scheduled to run.
        self._run(2 * 24 * 3600, scheduled_after=2 * 24 * 60)
        self.assertEqual(typical_runtime(self.workflow), "Usually takes about 2 min (last 3 successful runs)")

    def test_about_panel_no_longer_repeats_the_typical_time(self):
        for seconds in (120, 120, 120):
            self._run(seconds)
        page = self._page()
        self.assertNotIn("Typically takes", page)
        self.assertEqual(page.count("Usually takes"), 1)

    def test_one_query(self):
        for seconds in (120, 120, 120):
            self._run(seconds)
        with self.assertNumQueries(1):
            typical_runtime(self.workflow)
