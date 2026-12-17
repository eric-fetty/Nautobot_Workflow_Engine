# Run History Cleanup

By default the app keeps every workflow run, with its logs, for ever. On a busy system that
history grows without limit, so administrators can turn on an optional daily cleanup that
deletes old runs. It is **off** until you turn it on.

## Turning it on

Open the [Settings page](install.md#settings-page) (the gear next to **Workflow Engine** under
**Apps → Installed Apps**) and find **Run history cleanup**.

| Setting | Key | Default | What it does |
| --- | --- | --- | --- |
| Delete old runs automatically | `run_retention_enabled` | Off | Turns the daily cleanup on. The other settings appear when it is on. |
| Delete runs older than | `run_retention_age` and `run_retention_unit` | 365 days | How long a finished run is kept. Pick a number and **days**, **weeks** or **months**. At least 7 days; the form refuses less, and the job enforces it too. Months are calendar months. |
| Delete runs that ended as | `run_retention_statuses` | Success, Canceled, Blocked by freeze | Only runs with these results are deleted. Leave **Failed** and **Partial** unticked to keep problem runs longer. |
| Always keep the newest runs of each workflow | `run_retention_keep_latest` | 0 (off) | Per workflow, this many of the most recent runs stay however old they are, whatever their status. Up to 1000. |
| Keep runs that open issues point to | `retention_keep_open_issue_runs` | On | While [Issues & Feedback](issues.md) is on, the first and latest run of each open issue, and the runs of its recent repeats, are not deleted. The preview and the job log say how many were kept. |
| Longest time to keep them (days) | `retention_open_issue_hold_days` | 0 (no limit) | With 0, such a run is kept for as long as the issue stays open. Set a number of days to delete these runs like any other once they are that old, for example so an issue left open for ever can't keep runs for ever. |
| Keep the issue email log (days) | `retention_issue_delivery_days` | 90 | Entries in the [Issues & Feedback email log](issues.md#email-log) older than this are deleted. 0 keeps them. |
| Delete closed issues after (days) | `retention_closed_issue_days` | 0 (keep) | Issues resolved, marked won't fix or duplicate this many days ago are deleted with their comments, repeats and email log entries. 0 keeps them. Open issues are never deleted. |

A line under the settings says how many runs would be deleted right now, with the values on
the form, before you save. It updates as you change them and deletes nothing.

![Run history cleanup settings with the preview line](../assets/images/admin/08-run-retention-settings.png)

## What is deleted, and what never is

- **Only finished runs.** Success, Failed, Partial, Canceled and Blocked by freeze can be
  selected. **Running, Pending, Pending approval and Scheduled runs are never deleted**, even if
  their start was long ago and even if `nautobot_config.py` lists them.
- **Age** is measured from when the run finished (when it started, if it has no finish time).
  A run that finished exactly at the cutoff is kept; only older ones are deleted.
- **A run's own records go with it:** its logs, the objects it picked and its AWX job records.
  Workflows, their versions, inputs, tags and change freezes are not touched.
- Nothing else is deleted. In particular this does not change the Nautobot change log or job
  results, which have their own retention settings.

## When it runs and what it records

Turning the setting on creates a Nautobot scheduled job, **Workflow Engine run history
cleanup**, that runs the job **Clean Up Old Workflow Runs** every day at 02:30 (server time).
Change the time under **Jobs → Scheduled Jobs**; the app keeps the time you choose. Turning the
setting off switches that schedule off. The Celery worker and beat scheduler must be running,
as for any Nautobot scheduled job.

Each run of the job writes its log under **Jobs → Job Results**: how many runs were deleted,
the cutoff date, the oldest and newest deleted, a count per status and a count per workflow.

When a cleanup deletes anything it also saves a small **summary record** (counts and dates only,
never run contents). It appears in the Nautobot **Change Log** and the Settings page shows the
latest. Cleanups that find nothing leave no record.

To check or run it by hand, open **Jobs → Clean Up Old Workflow Runs**. Tick **Dry run** to log
what would be deleted without deleting anything; a dry run works even while the setting is off.
A manual run with Dry run unticked does nothing while the setting is off.

## Why deleting and not archiving

Archiving would mean a second copy of every run to store, secure and search. Run history is for
looking back at recent changes, and the change that a run made lives in the target systems and in
Nautobot's own change log. If you must keep long-term evidence, export it from your logging or
ticketing system, or keep the age long. The summary records keep a count of what was removed.

## Pin it in `nautobot_config.py`

Like every setting, these can be pinned, which locks them on the page:

```python
PLUGINS_CONFIG = {
    "nautobot_workflow_engine": {
        "run_retention_enabled": True,
        "run_retention_age": 6,
        "run_retention_unit": "months",
        "run_retention_statuses": ["success", "canceled", "blocked"],
        "run_retention_keep_latest": 20,
    },
}
```

If you turn it on this way, open the Settings page once (or run `nautobot-server post_upgrade`)
so the schedule is created.

## Upgrading

The feature adds one small table, `RunRetentionRecord`, with migration `0020`. Reversing the
migration drops that table and nothing else.
