"""Prometheus metrics for workflow runs, exposed through Nautobot's ``/metrics`` endpoint.

Nautobot reads the ``metrics`` list from ``<app>.metrics`` when ``NAUTOBOT_METRICS_ENABLED`` is
set (Nautobot 3.0 through 3.3) and calls each generator every time Prometheus scrapes
``/metrics``. Nothing here runs while a user loads a page or a workflow runs, and nothing is
written: the metrics are read-only aggregate queries over ``WorkflowRun``.

Every value is a snapshot of the run history stored in the database at scrape time, so it does
not depend on which web process answers the scrape. Series carry only the ``workflow`` label
(the workflow key) and, for run counts, ``status``.

If run history is deleted or archived, the values go down. They behave like gauges, so use
``increase()`` or ``rate()`` on them with care and prefer ratios of current values.
"""

import logging
from collections import defaultdict
from datetime import timedelta

from django.db.models import Count, DurationField, ExpressionWrapper, F, Q, Sum
from prometheus_client.metrics_core import GaugeMetricFamily, HistogramMetricFamily

from .models import WorkflowRun

logger = logging.getLogger(__name__)

# Upper bounds, in seconds, for the run-time histogram.
DURATION_BUCKETS_SECONDS = (1, 5, 10, 30, 60, 120, 300, 600, 1800, 3600)

# Statuses of runs that executed and finished, used for run time and the failure-rate denominator.
FINISHED_STATUSES = ("success", "failed", "partial")

RUN_STATUSES = tuple(value for value, _label in WorkflowRun.STATUS_CHOICES)


def _seconds(value):
    """Return a timedelta (or None) as seconds."""
    if value is None:
        return 0.0
    return value.total_seconds()


def _run_counts():
    """Return ``{workflow_key: {status: count}}`` from one grouped query."""
    counts = defaultdict(dict)
    rows = WorkflowRun.objects.values("workflow__key", "status").annotate(n=Count("id"))
    for row in rows:
        counts[row["workflow__key"]][row["status"]] = row["n"]
    return counts


def _run_durations():
    """Return ``{workflow_key: (bucket_counts, total, sum_seconds)}`` from one grouped query.

    Run time is ``finished - started``, the same as "Run time" on the run page. Only runs that
    executed and finished (success, failed, partial) are included.
    """
    duration = ExpressionWrapper(F("finished") - F("started"), output_field=DurationField())
    runs = (
        WorkflowRun.objects.filter(status__in=FINISHED_STATUSES, finished__isnull=False)
        .annotate(duration=duration)
        .filter(duration__gte=timedelta(0))
    )
    annotations = {"total": Count("id"), "duration_sum": Sum("duration")}
    for bound in DURATION_BUCKETS_SECONDS:
        annotations[f"le_{bound}"] = Count("id", filter=Q(duration__lte=timedelta(seconds=bound)))
    result = {}
    for row in runs.values("workflow__key").annotate(**annotations):
        buckets = [row[f"le_{bound}"] for bound in DURATION_BUCKETS_SECONDS]
        result[row["workflow__key"]] = (buckets, row["total"], _seconds(row["duration_sum"]))
    return result


def metric_workflow_runs():
    """Yield workflow run counts, run time, finished and failed counts, and pending approvals."""
    runs = GaugeMetricFamily(
        "nautobot_workflow_engine_runs",
        "Workflow runs stored in run history, by workflow and status",
        labels=["workflow", "status"],
    )
    finished = GaugeMetricFamily(
        "nautobot_workflow_engine_runs_finished",
        "Workflow runs that executed and finished (success, failed or partial), by workflow",
        labels=["workflow"],
    )
    failed = GaugeMetricFamily(
        "nautobot_workflow_engine_runs_failed",
        "Workflow runs with status failed, by workflow",
        labels=["workflow"],
    )
    pending_approvals = GaugeMetricFamily(
        "nautobot_workflow_engine_pending_approvals",
        "Workflow runs waiting for approval, by workflow",
        labels=["workflow"],
    )
    duration = HistogramMetricFamily(
        "nautobot_workflow_engine_run_duration_seconds",
        "Run time (finished minus started) of finished workflow runs, by workflow",
        labels=["workflow"],
    )

    counts = _run_counts()
    durations = _run_durations()
    for workflow in sorted(counts):
        by_status = counts[workflow]
        # Emit every status, so a status with no runs reads 0 instead of disappearing.
        for status in RUN_STATUSES:
            runs.add_metric([workflow, status], by_status.get(status, 0))
        finished.add_metric([workflow], sum(by_status.get(status, 0) for status in FINISHED_STATUSES))
        failed.add_metric([workflow], by_status.get("failed", 0))
        pending_approvals.add_metric([workflow], by_status.get("pending_approval", 0))

        buckets, total, sum_seconds = durations.get(workflow, ([0] * len(DURATION_BUCKETS_SECONDS), 0, 0.0))
        histogram_buckets = [(str(bound), count) for bound, count in zip(DURATION_BUCKETS_SECONDS, buckets)]
        histogram_buckets.append(("+Inf", total))
        duration.add_metric([workflow], histogram_buckets, sum_seconds)

    yield runs
    yield finished
    yield failed
    yield pending_approvals
    yield duration


def safe_metric_workflow_runs():
    """Run ``metric_workflow_runs`` and never let an error break Nautobot's ``/metrics`` output."""
    try:
        families = list(metric_workflow_runs())
    except Exception:  # noqa: BLE001
        logger.exception("Could not collect Workflow Engine run metrics")
        return
    yield from families


metrics = [safe_metric_workflow_runs]
