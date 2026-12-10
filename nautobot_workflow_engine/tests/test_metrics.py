"""Prometheus workflow run metrics exposed through Nautobot's /metrics endpoint."""

import datetime as dt
from unittest import mock

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from prometheus_client import CollectorRegistry, generate_latest
from prometheus_client.metrics_core import GaugeMetricFamily, HistogramMetricFamily

from nautobot_workflow_engine import metrics as wfe_metrics
from nautobot_workflow_engine.models import Workflow, WorkflowRun

User = get_user_model()


def _samples(families):
    """Return ``{(metric_name, tuple of label items): value}`` for metric families."""
    out = {}
    for family in families:
        for sample in family.samples:
            out[(sample.name, tuple(sorted(sample.labels.items())))] = sample.value
    return out


class WorkflowRunMetricsTest(TestCase):
    """The metric generator reports run counts, run time, failures and pending approvals."""

    @classmethod
    def setUpTestData(cls):
        """Create two workflows with runs in several statuses."""
        cls.user = User.objects.create_user(username="metrics-user", password="x")  # noqa: S106
        cls.alpha = Workflow.objects.create(key="alpha", name="Alpha", raw_definition={})
        cls.beta = Workflow.objects.create(key="beta", name="Beta", raw_definition={})
        now = dt.datetime(2026, 12, 1, 12, 0, tzinfo=dt.timezone.utc)

        def run(workflow, status, seconds=None):
            obj = WorkflowRun.objects.create(workflow=workflow, requested_by=cls.user, inputs={}, status=status)
            finished = now + dt.timedelta(seconds=seconds) if seconds is not None else None
            WorkflowRun.objects.filter(pk=obj.pk).update(started=now, finished=finished)

        run(cls.alpha, "success", 3)
        run(cls.alpha, "success", 45)
        run(cls.alpha, "failed", 700)
        run(cls.alpha, "partial", 20)
        run(cls.alpha, "canceled", 10)
        run(cls.alpha, "blocked", 1)
        run(cls.alpha, "pending_approval")
        run(cls.alpha, "running")
        run(cls.beta, "pending_approval")
        run(cls.beta, "pending_approval")

    def _collect(self):
        return list(wfe_metrics.safe_metric_workflow_runs())

    def test_metric_names_and_types(self):
        """Five families are exported, with a histogram for run time."""
        families = {f.name: f for f in self._collect()}
        self.assertEqual(
            set(families),
            {
                "nautobot_workflow_engine_runs",
                "nautobot_workflow_engine_runs_finished",
                "nautobot_workflow_engine_runs_failed",
                "nautobot_workflow_engine_pending_approvals",
                "nautobot_workflow_engine_run_duration_seconds",
            },
        )
        self.assertIsInstance(families["nautobot_workflow_engine_run_duration_seconds"], HistogramMetricFamily)
        self.assertIsInstance(families["nautobot_workflow_engine_runs"], GaugeMetricFamily)

    def test_run_counts_by_workflow_and_status(self):
        """Every status is reported for each workflow, with 0 for statuses that have no runs."""
        samples = _samples(self._collect())
        for status, expected in {
            "success": 2,
            "failed": 1,
            "partial": 1,
            "canceled": 1,
            "blocked": 1,
            "pending_approval": 1,
            "running": 1,
            "pending": 0,
            "scheduled": 0,
        }.items():
            key = ("nautobot_workflow_engine_runs", (("status", status), ("workflow", "alpha")))
            self.assertEqual(samples[key], expected, status)

    def test_failure_rate_inputs_and_pending_approvals(self):
        """Finished and failed counts give the failure rate; pending approvals are counted per workflow."""
        samples = _samples(self._collect())
        self.assertEqual(samples[("nautobot_workflow_engine_runs_finished", (("workflow", "alpha"),))], 4)
        self.assertEqual(samples[("nautobot_workflow_engine_runs_failed", (("workflow", "alpha"),))], 1)
        self.assertEqual(samples[("nautobot_workflow_engine_pending_approvals", (("workflow", "alpha"),))], 1)
        self.assertEqual(samples[("nautobot_workflow_engine_pending_approvals", (("workflow", "beta"),))], 2)
        self.assertEqual(samples[("nautobot_workflow_engine_runs_finished", (("workflow", "beta"),))], 0)

    def test_duration_histogram(self):
        """Run time buckets are cumulative and only include finished executed runs."""
        samples = _samples(self._collect())
        prefix = "nautobot_workflow_engine_run_duration_seconds"
        label = (("workflow", "alpha"),)
        # alpha finished runs: 3, 45, 700, 20 seconds. canceled/blocked are left out.
        self.assertEqual(samples[(f"{prefix}_bucket", tuple(sorted(dict(label, le="1").items())))], 0)
        self.assertEqual(samples[(f"{prefix}_bucket", tuple(sorted(dict(label, le="5").items())))], 1)
        self.assertEqual(samples[(f"{prefix}_bucket", tuple(sorted(dict(label, le="30").items())))], 2)
        self.assertEqual(samples[(f"{prefix}_bucket", tuple(sorted(dict(label, le="60").items())))], 3)
        self.assertEqual(samples[(f"{prefix}_bucket", tuple(sorted(dict(label, le="600").items())))], 3)
        self.assertEqual(samples[(f"{prefix}_bucket", tuple(sorted(dict(label, le="+Inf").items())))], 4)
        self.assertEqual(samples[(f"{prefix}_count", label)], 4)
        self.assertEqual(samples[(f"{prefix}_sum", label)], 3 + 45 + 700 + 20)

    def test_low_cardinality_labels(self):
        """Only workflow and status labels are used; no run ids or user names."""
        labels = set()
        for family in self._collect():
            for sample in family.samples:
                labels.update(sample.labels)
        self.assertLessEqual(labels, {"workflow", "status", "le"})
        text = generate_latest(_registry_with(self._collect())).decode()
        self.assertNotIn("metrics-user", text)

    def test_query_count_is_constant(self):
        """Collecting metrics takes a fixed, small number of queries however many workflows there are."""
        with CaptureQueriesContext(connection) as ctx:
            self._collect()
        self.assertLessEqual(len(ctx), 2)

    def test_errors_do_not_break_metrics_endpoint(self):
        """A database error in the generator yields nothing instead of raising."""
        with mock.patch.object(wfe_metrics, "_run_counts", side_effect=RuntimeError("db down")):
            with self.assertLogs("nautobot_workflow_engine.metrics", level="ERROR"):
                self.assertEqual(self._collect(), [])

    def test_registered_with_nautobot(self):
        """Nautobot picked up the app's metrics list (when METRICS_ENABLED is on)."""
        from django.conf import settings
        from nautobot.extras.registry import registry

        if not settings.METRICS_ENABLED:
            self.skipTest("NAUTOBOT_METRICS_ENABLED is off")
        self.assertIn(wfe_metrics.safe_metric_workflow_runs, registry["app_metrics"])


def _registry_with(families):
    registry = CollectorRegistry()

    class _C:
        def collect(self):
            return families

    registry.register(_C())
    return registry
