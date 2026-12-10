# Prometheus Metrics

The Workflow Engine adds workflow run metrics to Nautobot's built-in Prometheus endpoint,
`/metrics`. It uses the metrics hook Nautobot provides for apps: Nautobot loads the `metrics`
list from `nautobot_workflow_engine/metrics.py` (Nautobot 3.0 through 3.3).

## Enabling

Metrics are off in Nautobot by default. Turn them on in `nautobot_config.py` or with the
environment variable, then restart Nautobot:

```python
METRICS_ENABLED = True
```

```shell
export NAUTOBOT_METRICS_ENABLED=True
```

The endpoint is at `/metrics/` (with a trailing slash). If `METRICS_AUTHENTICATED` is on,
Prometheus must send a Nautobot API token. See the
[Nautobot Prometheus metrics guide](https://docs.nautobot.com/projects/core/en/stable/user-guide/administration/guides/prometheus-metrics/).
To leave these metrics out while keeping Nautobot's own, add `nautobot_workflow_engine` to
`METRICS_DISABLED_APPS`.

## How it works

Each time Prometheus scrapes `/metrics`, the Workflow Engine runs two grouped, read-only
database queries over the run history and reports the result. Nothing is recorded while a
workflow runs, and no page load runs these queries, so runs and the UI behave exactly as
before. Because the values come from the database, every web process reports the same numbers.

The values are a snapshot of the run history stored at scrape time. If old runs are deleted
or archived, the values go down. Treat them as gauges: ratios of current values (such as the
failure rate below) are safe, while `rate()` or `increase()` can be misleading after a cleanup.

Labels are kept low-cardinality: only `workflow` (the workflow key) and, for run counts,
`status`. Run IDs, user names and input values are never exported.

## Metrics

| Metric | Type | Labels | Meaning |
| --- | --- | --- | --- |
| `nautobot_workflow_engine_runs` | Gauge | `workflow`, `status` | Runs in run history, by workflow and status. Every status is reported for each workflow that has runs, with `0` when there are none. |
| `nautobot_workflow_engine_runs_finished` | Gauge | `workflow` | Runs that executed and finished: status `success`, `failed` or `partial`. The denominator for the failure rate. |
| `nautobot_workflow_engine_runs_failed` | Gauge | `workflow` | Runs with status `failed`. The numerator for the failure rate. |
| `nautobot_workflow_engine_pending_approvals` | Gauge | `workflow` | Runs with status `pending_approval`, waiting for someone to approve them. |
| `nautobot_workflow_engine_run_duration_seconds` | Histogram | `workflow` | Run time of finished runs, measured as `finished - started`, the same "Run time" shown on the run page. Buckets (seconds): 1, 5, 10, 30, 60, 120, 300, 600, 1800, 3600, +Inf. |

Run statuses: `pending`, `pending_approval`, `scheduled`, `running`, `success`, `failed`,
`canceled`, `partial`, `blocked`.

Run time notes:

- Only finished executed runs (`success`, `failed`, `partial`) are in the histogram. Canceled
  and blocked runs are left out, as are runs still pending, scheduled, waiting for approval or
  running.
- For a run that was scheduled or waited for approval, `started` is when the run was created,
  so its run time includes that wait. This matches the run page.

Failure rate follows the Workflow Engine's success rate: blocked and canceled runs are left
out of the denominator, and `partial` counts as not successful. So the failure rate is
`failed / (success + failed + partial)`, which is
`nautobot_workflow_engine_runs_failed / nautobot_workflow_engine_runs_finished`.

## Sample output

```text
# HELP nautobot_workflow_engine_runs Workflow runs stored in run history, by workflow and status
# TYPE nautobot_workflow_engine_runs gauge
nautobot_workflow_engine_runs{status="failed",workflow="upgrade-switch-firmware"} 2.0
nautobot_workflow_engine_runs{status="success",workflow="upgrade-switch-firmware"} 7.0
nautobot_workflow_engine_pending_approvals{workflow="upgrade-switch-firmware"} 1.0
nautobot_workflow_engine_run_duration_seconds_bucket{le="60",workflow="upgrade-switch-firmware"} 4.0
nautobot_workflow_engine_run_duration_seconds_bucket{le="+Inf",workflow="upgrade-switch-firmware"} 9.0
nautobot_workflow_engine_run_duration_seconds_count{workflow="upgrade-switch-firmware"} 9.0
nautobot_workflow_engine_run_duration_seconds_sum{workflow="upgrade-switch-firmware"} 1530.0
```

## Sample PromQL

Failure rate per workflow (0 to 1):

```promql
nautobot_workflow_engine_runs_failed
/
nautobot_workflow_engine_runs_finished
```

Overall failure rate across all workflows:

```promql
sum(nautobot_workflow_engine_runs_failed)
/
sum(nautobot_workflow_engine_runs_finished)
```

Runs in progress or waiting, by status:

```promql
sum by (status) (nautobot_workflow_engine_runs{status=~"pending|pending_approval|scheduled|running"})
```

Total pending approvals, and an alert when any workflow has waited approvals:

```promql
sum(nautobot_workflow_engine_pending_approvals)
```

```yaml
- alert: WorkflowApprovalWaiting
  expr: nautobot_workflow_engine_pending_approvals > 0
  for: 4h
  annotations:
    summary: "{{ $labels.workflow }} has runs waiting for approval"
```

Median and 95th percentile run time per workflow:

```promql
histogram_quantile(0.5, sum by (workflow, le) (nautobot_workflow_engine_run_duration_seconds_bucket))
```

```promql
histogram_quantile(0.95, sum by (workflow, le) (nautobot_workflow_engine_run_duration_seconds_bucket))
```

Average run time per workflow:

```promql
nautobot_workflow_engine_run_duration_seconds_sum
/
nautobot_workflow_engine_run_duration_seconds_count
```

Alert when a workflow's failure rate is above 25% and it has at least 5 finished runs:

```yaml
- alert: WorkflowFailureRateHigh
  expr: |
    (nautobot_workflow_engine_runs_failed / nautobot_workflow_engine_runs_finished) > 0.25
    and nautobot_workflow_engine_runs_finished >= 5
  for: 15m
  annotations:
    summary: "{{ $labels.workflow }} is failing often"
```

## Performance

Collection is two aggregate queries (a count grouped by workflow and status, and a bucketed
count of run times grouped by workflow), regardless of how many runs exist. Nautobot reports
the time spent on all app metrics in `nautobot_app_metrics_processing_ms`. If a query fails,
the Workflow Engine logs the error and exports none of its metrics, so Nautobot's other
metrics are still served.
