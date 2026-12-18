"""Signal handlers for nautobot_workflow_engine."""

import logging

logger = logging.getLogger(__name__)

# Jobs the engine needs enabled for scheduling, orphan cleanup, and Git sync.
REQUIRED_JOB_CLASS_NAMES = (
    "ScheduledWorkflowExecutorJob",
    "OrphanedWorkflowRunCleaner",
    "PublishWorkflowsToGit",
    "WorkflowGitMaintenance",
    "WorkflowRunRetentionCleanup",
    "IssueDigestJob",
    "IssueEscalationJob",
)
GIT_SCHEDULE_NAME = "Workflow Engine Git sync"


def enable_required_jobs(sender, *, apps, **kwargs):  # pylint: disable=unused-argument
    """Enable required workflow-engine jobs after the database is ready.

    Nautobot creates app Job rows with ``enabled=False``. Scheduled execution and
    orphan cleanup fail until those jobs are enabled. This handler turns on the
    executor and orphan-cleaner jobs on every ``nautobot_database_ready`` for this
    app. The ServiceNow sync job is left disabled for admins to enable explicitly.
    """
    Job = apps.get_model("extras", "Job")
    updated = Job.objects.filter(
        module_name="nautobot_workflow_engine.jobs",
        job_class_name__in=REQUIRED_JOB_CLASS_NAMES,
        enabled=False,
    ).update(enabled=True)
    if updated:
        logger.info("Enabled %s required Workflow Engine job(s).", updated)
    ensure_git_maintenance_schedule(apps)
    ensure_retention_schedule()
    ensure_issue_alert_schedules()


def ensure_retention_schedule():
    """Match the daily run cleanup schedule to the setting (it is off unless an admin turns it on)."""
    from .run_retention import ensure_schedule

    try:
        ensure_schedule()
    except Exception:
        logger.warning("Could not update the run history cleanup schedule.", exc_info=True)


def ensure_issue_alert_schedules():
    """Match the daily digest and escalation schedules to the Settings page."""
    from .issue_alerts import ensure_issue_schedules

    try:
        ensure_issue_schedules()
    except Exception:
        logger.warning("Could not update the Issues digest/escalation schedules.", exc_info=True)


def git_sync_crontab(minutes):
    """Crontab for the Git sync schedule: every N minutes, at most hourly."""
    try:
        minutes = max(int(minutes), 1)
    except (TypeError, ValueError):
        minutes = 5
    return f"*/{minutes} * * * *" if minutes < 60 else "0 * * * *"


def ensure_git_maintenance_schedule(apps):
    """Create the fallback Git sync schedule once. Later runs leave an existing row alone."""
    try:
        from django.utils import timezone

        scheduled_job = apps.get_model("extras", "ScheduledJob")
        job_model = apps.get_model("extras", "Job")
    except Exception:
        logger.warning("Could not look up Job models to schedule Git maintenance.")
        return
    if scheduled_job.objects.filter(name=GIT_SCHEDULE_NAME).exists():
        return
    job = job_model.objects.filter(
        module_name="nautobot_workflow_engine.jobs",
        job_class_name="WorkflowGitMaintenance",
    ).first()
    if job is None:
        return
    from .settings_helpers import get_setting

    minutes = get_setting("git_sync_interval_minutes", 5)
    crontab = git_sync_crontab(minutes)
    try:
        scheduled_job.objects.create(
            name=GIT_SCHEDULE_NAME,
            task="nautobot_workflow_engine.jobs.WorkflowGitMaintenance",
            job_model=job,
            interval="custom",
            crontab=crontab,
            start_time=timezone.now(),
            enabled=True,
            one_off=False,
            kwargs={},
            args=[],
        )
        logger.info("Scheduled Workflow Git maintenance (%s).", crontab)
    except Exception:
        logger.warning("Could not create the Workflow Git maintenance schedule.", exc_info=True)
