"""Run history retention: optionally delete old finished runs.

Off by default. When an admin turns it on (Settings page, "Run history cleanup"), a daily
Nautobot scheduled job, :class:`~nautobot_workflow_engine.jobs.WorkflowRunRetentionCleanup`,
deletes finished runs that are older than the chosen age.

Rules the code keeps, whatever the settings say:

* Only finished runs are ever removed: ``success``, ``failed``, ``canceled``, ``partial``
  and ``blocked``. Running, pending, pending-approval and scheduled runs are never touched.
* A run's age is when it finished (when it started, if it has no finish time). A run exactly
  at the cutoff is kept; only runs older than it go.
* The age can't be set below ``MIN_RETENTION_DAYS``, even from ``nautobot_config.py``.
* Optionally the newest N runs of each workflow are kept, whatever their age or status.

Deleting a run deletes its log and its object references and AWX job records (they are
part of the run). Workflows, inputs, versions and freezes are not touched. Each cleanup that
removed something leaves one :class:`~nautobot_workflow_engine.models.RunRetentionRecord`
with the counts, which Nautobot's change log also shows.
"""

import datetime as dt
from collections import Counter
from dataclasses import dataclass

from dateutil.relativedelta import relativedelta
from django.db.models import Count, Max, Min, Q
from django.db.models.functions import Coalesce
from django.utils import timezone

from .models import RunRetentionRecord, WorkflowRun
from .settings_helpers import get_setting

# Statuses a cleanup may remove, with the labels the Settings page shows.
TERMINAL_STATUS_CHOICES = (
    ("success", "Success"),
    ("failed", "Failed"),
    ("partial", "Partial"),
    ("canceled", "Canceled"),
    ("blocked", "Blocked by freeze"),
)
TERMINAL_STATUSES = tuple(value for value, _label in TERMINAL_STATUS_CHOICES)
# Never removed: the run is still going or waiting to go.
PROTECTED_STATUSES = ("pending", "pending_approval", "scheduled", "running")
DEFAULT_STATUSES = ("success", "canceled", "blocked")

UNIT_CHOICES = (("days", "days"), ("weeks", "weeks"), ("months", "months"))
UNITS = tuple(value for value, _label in UNIT_CHOICES)
MIN_RETENTION_DAYS = 7
MAX_RETENTION_DAYS = 3660
MAX_KEEP_LATEST = 1000
BATCH_SIZE = 500

SCHEDULE_NAME = "Workflow Engine run history cleanup"
# Every day at 02:30 (server time). Change it under Jobs > Scheduled Jobs.
SCHEDULE_CRONTAB = "30 2 * * *"
JOB_CLASS_NAME = "WorkflowRunRetentionCleanup"


def retention_delta(age, unit):
    """The length of time an age and unit stand for. Months are calendar months."""
    if unit == "weeks":
        return dt.timedelta(weeks=age)
    if unit == "months":
        return relativedelta(months=age)
    return dt.timedelta(days=age)


def cutoff_for(now, age, unit):
    """The moment before which a finished run is old enough to remove.

    Never later than ``MIN_RETENTION_DAYS`` ago, so a typo or a bad setting in
    ``nautobot_config.py`` can't wipe recent history.
    """
    cutoff = now - retention_delta(age, unit)
    return min(cutoff, now - dt.timedelta(days=MIN_RETENTION_DAYS))


@dataclass(frozen=True)
class RetentionPolicy:
    """The cleanup settings, read once and normalised."""

    enabled: bool = False
    age: int = 365
    unit: str = "days"
    statuses: tuple = DEFAULT_STATUSES
    keep_latest: int = 0

    def cutoff(self, now=None):
        """The moment before which finished runs are removed."""
        return cutoff_for(now or timezone.now(), self.age, self.unit)

    def as_dict(self):
        """JSON-friendly snapshot, kept on the cleanup record."""
        return {
            "age": self.age,
            "unit": self.unit,
            "statuses": list(self.statuses),
            "keep_latest": self.keep_latest,
        }


def _to_int(value, default, low, high):
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(number, high))


def normalize_statuses(configured):
    """Keep only statuses a cleanup may remove, in a fixed order. Protected ones are dropped."""
    if isinstance(configured, str):
        configured = configured.replace("\n", ",").split(",")
    wanted = {str(item).strip().lower() for item in (configured or ())}
    return tuple(status for status in TERMINAL_STATUSES if status in wanted)


def build_policy(enabled=False, age=365, unit="days", statuses=DEFAULT_STATUSES, keep_latest=0):
    """A policy from raw values, dropping anything out of range or not allowed."""
    unit = unit if unit in UNITS else "days"
    return RetentionPolicy(
        enabled=bool(enabled),
        age=_to_int(age, 365, 1, MAX_RETENTION_DAYS),
        unit=unit,
        statuses=normalize_statuses(statuses),
        keep_latest=_to_int(keep_latest, 0, 0, MAX_KEEP_LATEST),
    )


def current_policy():
    """The policy saved on the Settings page (or pinned in ``nautobot_config.py``)."""
    return build_policy(
        enabled=get_setting("run_retention_enabled", False),
        age=get_setting("run_retention_age", 365),
        unit=get_setting("run_retention_unit", "days"),
        statuses=get_setting("run_retention_statuses", list(DEFAULT_STATUSES)),
        keep_latest=get_setting("run_retention_keep_latest", 0),
    )


def held_for_issues(now=None):
    """Q for runs kept because an open issue points to them, or None when nothing is held.

    Held: the first or latest run of an open issue, and the runs of its recent repeats. Only while
    Issues & Feedback and "Keep runs that open issues point to" are on. Runs older than the
    hold limit (days, 0 = no limit) are no longer held.
    """
    from .models import ISSUE_CLOSED_STATUSES, IssueOccurrence, WorkflowIssue
    from .settings_helpers import open_issue_hold

    on, days = open_issue_hold()
    if not on:
        return None
    open_issues = WorkflowIssue.objects.exclude(status__in=ISSUE_CLOSED_STATUSES)
    held = (
        Q(pk__in=open_issues.filter(first_run__isnull=False).values("first_run"))
        | Q(pk__in=open_issues.filter(last_run__isnull=False).values("last_run"))
        | Q(pk__in=IssueOccurrence.objects.filter(issue__in=open_issues, run__isnull=False).values("run"))
    )
    if days:
        held &= Q(ended_at__gte=(now or timezone.now()) - dt.timedelta(days=days))
    return held


def issue_records(now=None):
    """Querysets of what the cleanup removes besides runs: ``(email log entries, closed issues)``.

    Email log entries older than "Keep the issue email log" and issues closed (resolved, won't fix or
    duplicate) longer ago than "Delete closed issues after". A setting of 0 keeps them.
    """
    from .models import ISSUE_CLOSED_STATUSES, IssueDelivery, WorkflowIssue
    from .settings_helpers import issue_cleanup_days

    now = now or timezone.now()
    delivery_days, closed_days = issue_cleanup_days()
    deliveries = (
        IssueDelivery.objects.filter(created__lt=now - dt.timedelta(days=delivery_days))
        if delivery_days
        else IssueDelivery.objects.none()
    )
    closed = (
        WorkflowIssue.objects.filter(status__in=ISSUE_CLOSED_STATUSES)
        .annotate(closed_at=Coalesce("resolved_at", "last_updated"))
        .filter(closed_at__lt=now - dt.timedelta(days=closed_days))
        if closed_days
        else WorkflowIssue.objects.none()
    )
    return deliveries, closed


def eligible_runs(policy, now=None, *, held_only=False):
    """Runs the policy would remove now, whether or not it is enabled.

    Callers decide whether to act on it; see :func:`run_cleanup`. Runs held for open issues are
    left out; ``held_only`` returns just those instead (for the "kept for open issues" count).
    """
    statuses = [status for status in policy.statuses if status in TERMINAL_STATUSES]
    cutoff = policy.cutoff(now)
    queryset = WorkflowRun.objects.annotate(ended_at=Coalesce("finished", "started"))
    if not statuses:
        return queryset.none()
    queryset = queryset.filter(status__in=statuses, ended_at__lt=cutoff)
    if policy.keep_latest > 0:
        for workflow_id in list(queryset.order_by().values_list("workflow_id", flat=True).distinct()):
            newest = list(
                WorkflowRun.objects.filter(workflow_id=workflow_id)
                .order_by("-started", "-pk")
                .values_list("started", flat=True)[: policy.keep_latest]
            )
            if len(newest) < policy.keep_latest:
                # Fewer runs than the number to keep: all of them stay.
                queryset = queryset.exclude(workflow_id=workflow_id)
            else:
                queryset = queryset.exclude(Q(workflow_id=workflow_id) & Q(started__gte=newest[-1]))
    held = held_for_issues(now)
    if held_only:
        return queryset.filter(held) if held is not None else queryset.none()
    return queryset.exclude(held) if held is not None else queryset


def held_count(policy, now=None):
    """How many runs the policy would otherwise remove that are kept for open issues."""
    return eligible_runs(policy, now, held_only=True).count()


def preview(policy=None, now=None):
    """What a cleanup would remove right now: counts by status, the date range and the cutoff."""
    policy = policy or current_policy()
    now = now or timezone.now()
    queryset = eligible_runs(policy, now)
    by_status = {
        row["status"]: row["total"] for row in queryset.order_by().values("status").annotate(total=Count("pk"))
    }
    span = queryset.aggregate(oldest=Min("ended_at"), newest=Max("ended_at"))
    return {
        "total": sum(by_status.values()),
        "by_status": by_status,
        "oldest": span["oldest"],
        "newest": span["newest"],
        "cutoff": policy.cutoff(now),
        "held": held_count(policy, now),
        **_issue_record_counts(now),
    }


def _issue_record_counts(now):
    deliveries, closed = issue_records(now)
    return {"deliveries": deliveries.count(), "closed_issues": closed.count()}


def preview_text(result):
    """One plain sentence for a :func:`preview` result, for the Settings page."""
    when = f"{result['cutoff']:%Y-%m-%d}"
    held = result.get("held") or 0
    kept = ""
    if held:
        kept = f" {held} older {'run is' if held == 1 else 'runs are'} kept because open issues point to {'it' if held == 1 else 'them'}."
    extra = []
    if result.get("closed_issues"):
        count = result["closed_issues"]
        extra.append(f"{count} closed {'issue' if count == 1 else 'issues'}")
    if result.get("deliveries"):
        count = result["deliveries"]
        extra.append(f"{count} email log {'entry' if count == 1 else 'entries'}")
    if extra:
        kept += f" Also deleted: {' and '.join(extra)}."
    if not result["total"]:
        nothing = "no runs" if extra else "nothing"
        return f"No finished runs are older than {when}, so {nothing} would be deleted.{kept}"
    labels = dict(TERMINAL_STATUS_CHOICES)
    parts = ", ".join(
        f"{count} {labels.get(status, status).lower()}" for status, count in sorted(result["by_status"].items())
    )
    noun = "run" if result["total"] == 1 else "runs"
    return (
        f"{result['total']} {noun} finished before {when} would be deleted ({parts}). "
        f"The oldest finished {result['oldest']:%Y-%m-%d}.{kept}"
    )


def run_cleanup(policy=None, *, dry_run=False, trigger="scheduled", log=None, now=None):
    """Remove the runs the policy covers, if it is enabled.

    Returns a dict: ``removed`` (count), ``by_status``, ``by_workflow``, ``cutoff`` and
    ``dry_run``. With ``dry_run`` nothing is deleted. A disabled policy deletes nothing
    either, but a dry run still reports what it would cover. ``log`` is called with each
    message (for example ``job.logger.info``).
    """
    policy = policy or current_policy()
    now = now or timezone.now()
    log = log or (lambda message: None)
    cutoff = policy.cutoff(now)
    result = {"removed": 0, "by_status": {}, "by_workflow": {}, "cutoff": cutoff, "dry_run": dry_run}

    if not policy.enabled and not dry_run:
        log("Run history cleanup is turned off on the Settings page, so nothing was removed.")
        return result

    result.update(_clean_issue_records(now, dry_run, log))

    if not policy.statuses:
        log("No statuses are selected for cleanup, so nothing was removed.")
        return result

    by_status, by_workflow = Counter(), Counter()
    oldest = newest = None
    queryset = eligible_runs(policy, now)
    held = held_count(policy, now)
    result["held"] = held
    if held:
        log(f"Kept {held} runs that open issues point to.")

    if dry_run:
        for row in queryset.order_by().values("status", "workflow__name").annotate(total=Count("pk")):
            by_status[row["status"]] += row["total"]
            by_workflow[row["workflow__name"]] += row["total"]
        span = queryset.aggregate(oldest=Min("ended_at"), newest=Max("ended_at"))
        oldest, newest = span["oldest"], span["newest"]
    else:
        while True:
            batch = list(queryset.order_by("ended_at", "pk").values_list("pk", flat=True)[:BATCH_SIZE])
            if not batch:
                break
            # Re-apply the rules to the batch, in case a run changed since it was picked.
            doomed = queryset.filter(pk__in=batch)
            for row in doomed.order_by().values("status", "workflow__name").annotate(total=Count("pk")):
                by_status[row["status"]] += row["total"]
                by_workflow[row["workflow__name"]] += row["total"]
            span = doomed.aggregate(oldest=Min("ended_at"), newest=Max("ended_at"))
            if span["oldest"] is not None:
                oldest = span["oldest"] if oldest is None else min(oldest, span["oldest"])
                newest = span["newest"] if newest is None else max(newest, span["newest"])
            deleted = doomed.delete()[1].get(WorkflowRun._meta.label, 0)
            if not deleted:
                break

    result["removed"] = sum(by_status.values())
    result["by_status"] = dict(by_status)
    result["by_workflow"] = dict(by_workflow)
    verb = "Would remove" if dry_run else "Removed"
    if not result["removed"]:
        log(f"No finished runs finished before {cutoff:%Y-%m-%d %H:%M} UTC matched. Nothing to remove.")
        return result

    status_text = ", ".join(f"{count} {status}" for status, count in sorted(by_status.items()))
    log(
        f"{verb} {result['removed']} workflow runs that finished before {cutoff:%Y-%m-%d %H:%M} UTC "
        f"({status_text}). Oldest {oldest:%Y-%m-%d}, newest {newest:%Y-%m-%d}."
    )
    for name, count in sorted(by_workflow.items(), key=lambda item: (-item[1], item[0])):
        log(f"{verb} {count} from workflow {name}.")

    if not dry_run:
        RunRetentionRecord.objects.create(
            trigger=trigger if trigger in ("scheduled", "manual") else "scheduled",
            runs_removed=result["removed"],
            by_status=dict(by_status),
            cutoff=cutoff,
            oldest_removed=oldest,
            newest_removed=newest,
            policy=policy.as_dict(),
        )
    return result


def _clean_issue_records(now, dry_run, log):
    """Delete (or count, on a dry run) old email log entries and long-closed issues."""
    deliveries, closed = issue_records(now)
    if dry_run:
        counts = {"deliveries_removed": deliveries.count(), "closed_issues_removed": closed.count()}
    else:
        from .models import IssueDelivery, WorkflowIssue

        # Deleting by primary key, since the closed-issue queryset is annotated.
        closed_removed = WorkflowIssue.objects.filter(pk__in=list(closed.values_list("pk", flat=True)))
        counts = {
            "closed_issues_removed": closed_removed.delete()[1].get(WorkflowIssue._meta.label, 0),
            "deliveries_removed": IssueDelivery.objects.filter(pk__in=deliveries.values("pk"))
            .delete()[1]
            .get(IssueDelivery._meta.label, 0),
        }
    verb = "Would remove" if dry_run else "Removed"
    if counts["closed_issues_removed"]:
        log(f"{verb} {counts['closed_issues_removed']} closed issues with their comments.")
    if counts["deliveries_removed"]:
        log(f"{verb} {counts['deliveries_removed']} old entries from the issue email log.")
    return counts


def last_cleanup():
    """The most recent cleanup that removed runs, or None."""
    return RunRetentionRecord.objects.order_by("-created").first()


def ensure_schedule(enabled=None):
    """Create or switch the daily cleanup schedule to match the setting. Returns True on a change.

    The schedule row is created the first time the cleanup is turned on and then only
    switched on or off, so a time an admin picked under Scheduled Jobs is kept.
    """
    from nautobot.extras.models import Job as JobModel
    from nautobot.extras.models import ScheduledJob

    if enabled is None:
        enabled = current_policy().enabled
    job = JobModel.objects.filter(module_name="nautobot_workflow_engine.jobs", job_class_name=JOB_CLASS_NAME).first()
    if job is None:
        return False
    scheduled = ScheduledJob.objects.filter(name=SCHEDULE_NAME).first()
    if scheduled is None:
        if not enabled:
            return False
        ScheduledJob.objects.create(
            name=SCHEDULE_NAME,
            task=f"nautobot_workflow_engine.jobs.{JOB_CLASS_NAME}",
            job_model=job,
            interval="custom",
            crontab=SCHEDULE_CRONTAB,
            start_time=timezone.now(),
            enabled=True,
            one_off=False,
            kwargs={},
            args=[],
        )
        return True
    if scheduled.enabled != enabled:
        scheduled.enabled = enabled
        # save() rather than update(), so the scheduler notices the change.
        scheduled.save()
        return True
    return False
