"""Nautobot Jobs for the workflow engine plugin."""

from datetime import timedelta

from django.utils import timezone
from nautobot.apps.jobs import BooleanVar, Job, StringVar, register_jobs
from nautobot.extras.models import Job as JobModel
from nautobot.extras.models import ScheduledJob

from .executors import run_workflow
from .freezes import FreezeBlocked, block_run, check_run
from .models import WorkflowRun
from .run_log import append_log
from .run_retention import current_policy, run_cleanup
from .scheduling import cancel_scheduled_run, create_scheduled_job_for_run, sync_servicenow_workflow_run
from .servicenow import VALIDATION_PHASE_EXECUTION, VALIDATION_PHASE_SYNC, ServiceNowValidationError

name = "Workflow Engine"


class OrphanedWorkflowRunCleaner(Job):
    """Clean up orphaned WorkflowRun instances."""

    class Meta:
        """Job metadata."""

        name = "Clean Orphaned Workflow Runs"
        description = "Delete WorkflowRun records that are orphaned or stuck in scheduled/pending approval status"
        has_sensitive_variables = False
        hidden = True

    def run(self):
        """Identify and delete orphaned or stuck WorkflowRun instances."""
        job_model = JobModel.objects.get(
            module_name="nautobot_workflow_engine.jobs", job_class_name="ScheduledWorkflowExecutorJob"
        )
        for workflow_run in WorkflowRun.objects.filter(status__in=["scheduled", "pending", "pending_approval"]):
            if workflow_run.scheduled_job_id:
                continue
            jobs = ScheduledJob.objects.filter(
                job_model=job_model,
                kwargs__workflow_run_id=str(workflow_run.pk),
            )
            if not jobs.exists():
                self.logger.info(f"Deleted orphaned WorkflowRun instance: {workflow_run.id}")
                workflow_run.delete()


class ScheduledWorkflowExecutorJob(Job):
    """Execute a pre-created WorkflowRun at scheduled time."""

    class Meta:
        """Job metadata."""

        name = "Execute Scheduled Workflow"
        description = "Execute a workflow run that was scheduled for later execution"
        has_sensitive_variables = False
        hidden = True

    workflow_run_id = StringVar(description="WorkflowRun ID to execute")

    def run(self, workflow_run_id):
        """Execute the scheduled workflow run."""
        try:
            workflow_run = WorkflowRun.objects.select_related("workflow", "requested_by").get(pk=workflow_run_id)

            if workflow_run.status == "canceled":
                self.logger.info(
                    f"WorkflowRun {workflow_run_id} was canceled before execution; skipping.",
                    extra={"grouping": "workflow-execution", "object": workflow_run},
                )
                return

            if workflow_run.status not in ("scheduled", "pending_approval"):
                self.logger.warning(
                    f"WorkflowRun {workflow_run_id} is in status '{workflow_run.status}', "
                    "expected 'scheduled' or 'pending_approval'; skipping.",
                    extra={"grouping": "workflow-execution", "object": workflow_run},
                )
                return

            if workflow_run.schedule_source == "servicenow":
                try:
                    change_window, rescheduled = sync_servicenow_workflow_run(
                        workflow_run,
                        cancel_invalid=False,
                        require_future_window=False,
                        validation_phase=VALIDATION_PHASE_EXECUTION,
                    )
                except ServiceNowValidationError as exc:
                    cancel_scheduled_run(workflow_run, f"ServiceNow validation blocked execution: {exc}")
                    self.logger.warning(
                        f"Canceled ServiceNow-backed workflow run {workflow_run_id}: {exc}",
                        extra={"grouping": "workflow-execution", "object": workflow_run},
                    )
                    return

                if change_window.window_start > timezone.now() + timedelta(seconds=30):
                    create_scheduled_job_for_run(workflow_run)
                    append_log(
                        workflow_run,
                        "Execution deferred because the ServiceNow window moved to "
                        f"{change_window.window_start.strftime('%Y-%m-%d %H:%M:%S')} UTC",
                        tidy=True,
                        level="INFO",
                    )
                    workflow_run.save(update_fields=["log", "log_index"])
                    self.logger.info(
                        f"Deferred WorkflowRun {workflow_run_id} because the ServiceNow window moved.",
                        extra={"grouping": "workflow-execution", "object": workflow_run},
                    )
                    return

                if rescheduled:
                    self.logger.info(
                        f"Refreshed ServiceNow schedule for WorkflowRun {workflow_run_id} before execution.",
                        extra={"grouping": "workflow-execution", "object": workflow_run},
                    )

            # Change freeze: check at the time the job really runs, not scheduled_for (Celery can be late).
            decision = check_run(workflow_run, at=timezone.now())
            if decision.blocked:
                block_run(workflow_run, decision)
                self.logger.warning(
                    f"Blocked WorkflowRun {workflow_run_id}: {decision.message}",
                    extra={"grouping": "workflow-execution", "object": workflow_run},
                )
                return

            self.logger.info(
                f"Executing scheduled workflow: {workflow_run.workflow.name}",
                extra={"grouping": "workflow-execution", "object": workflow_run},
            )

            # Update status to running
            workflow_run.started = timezone.now()
            workflow_run.status = "running"
            workflow_run.save()

            # Execute the workflow using the existing run_workflow function
            run_workflow(workflow_run.workflow, workflow_run.requested_by, workflow_run.inputs, workflow_run)

            self.logger.success(
                f"Successfully executed scheduled workflow: {workflow_run.workflow.name}",
                extra={"grouping": "workflow-execution", "object": workflow_run},
            )

        except FreezeBlocked as exc:
            # run_workflow's backstop already marked the run Blocked by freeze.
            self.logger.warning(
                f"Blocked WorkflowRun {workflow_run_id}: {exc}",
                extra={"grouping": "workflow-execution"},
            )
            return
        except WorkflowRun.DoesNotExist:
            error_msg = f"WorkflowRun {workflow_run_id} not found"
            self.logger.error(error_msg, extra={"grouping": "workflow-execution"})
            raise Exception(error_msg)
        except Exception as e:
            error_msg = f"Error executing scheduled workflow: {e}"
            self.logger.error(error_msg, extra={"grouping": "workflow-execution"})

            # Update workflow run status to failed if we have the object
            try:
                workflow_run = WorkflowRun.objects.get(pk=workflow_run_id)
                if workflow_run.status != "canceled":
                    workflow_run.status = "failed"
                    append_log(workflow_run, f"Scheduled execution failed: {e}", level="ERROR")
                    workflow_run.save()
                    self.logger.info(
                        f"Updated WorkflowRun {workflow_run_id} status to failed",
                        extra={"grouping": "workflow-execution", "object": workflow_run},
                    )
                else:
                    self.logger.info(
                        f"WorkflowRun {workflow_run_id} is canceled; preserving canceled status.",
                        extra={"grouping": "workflow-execution", "object": workflow_run},
                    )
            except WorkflowRun.DoesNotExist:
                self.logger.warning(
                    f"Could not update WorkflowRun {workflow_run_id} status - object not found",
                    extra={"grouping": "workflow-execution"},
                )

            # Re-raise the exception to mark the job as failed
            raise


class SyncServiceNowScheduledWorkflowsJob(Job):
    """Refresh ServiceNow-backed scheduled workflow runs."""

    class Meta:
        """Job metadata."""

        name = "Sync ServiceNow Scheduled Workflows"
        description = "Revalidate scheduled workflow runs against ServiceNow change windows"
        has_sensitive_variables = False
        hidden = False

    def run(self):
        """Refresh scheduled workflow runs using their ServiceNow change tickets."""
        queryset = WorkflowRun.objects.select_related("workflow", "requested_by", "scheduled_job").filter(
            status="scheduled",
            schedule_source="servicenow",
            scheduled_job__isnull=False,
        )

        synced = 0
        rescheduled = 0
        canceled = 0

        for workflow_run in queryset:
            try:
                _change_window, was_rescheduled = sync_servicenow_workflow_run(
                    workflow_run,
                    cancel_invalid=True,
                    require_future_window=False,
                    validation_phase=VALIDATION_PHASE_SYNC,
                )
                synced += 1
                if was_rescheduled:
                    rescheduled += 1
                    self.logger.info(
                        f"Rescheduled WorkflowRun {workflow_run.pk} from ServiceNow metadata.",
                        extra={"grouping": "workflow-execution", "object": workflow_run},
                    )
            except ServiceNowValidationError as exc:
                canceled += 1
                self.logger.warning(
                    f"Canceled WorkflowRun {workflow_run.pk} during ServiceNow sync: {exc}",
                    extra={"grouping": "workflow-execution", "object": workflow_run},
                )

        self.logger.info(
            f"ServiceNow sync complete. Synced={synced}, rescheduled={rescheduled}, canceled={canceled}.",
            extra={"grouping": "workflow-execution"},
        )


class PublishWorkflowsToGit(Job):
    """Push Nautobot-managed workflows to their Git repository."""

    class Meta:
        """Job metadata."""

        name = "Publish Workflows to Git"
        description = "Commit and push workflow files. A failed push does not roll back the database."
        has_sensitive_variables = False
        hidden = True

    repository_id = StringVar(description="Git repository primary key")

    def run(self, repository_id):
        """Publish every pending workflow in the repository."""
        from nautobot_workflow_engine.utilities.git_publish import publish_repository

        publish_repository(
            repository_id,
            user=getattr(self, "user", None),
            job_logger=self.logger,
            job_result=getattr(self, "job_result", None),
        )


class WorkflowGitMaintenance(Job):
    """Scheduled fallback for webhooks: sync repos that moved and retry failed pushes."""

    class Meta:
        """Job metadata."""

        name = "Workflow Git Maintenance"
        description = "Enqueue repository syncs and retry workflow pushes that are due."
        has_sensitive_variables = False
        hidden = True

    def run(self):
        """Check publish repositories and retry due pushes."""
        from nautobot_workflow_engine.utilities.git_publish import run_git_maintenance

        run_git_maintenance(self.logger)


class WorkflowRunRetentionCleanup(Job):
    """Delete old finished workflow runs, when the Settings page turns that on."""

    class Meta:
        """Job metadata."""

        name = "Clean Up Old Workflow Runs"
        description = (
            "Delete finished workflow runs older than the age set under Workflow Engine settings, "
            "Run history cleanup. Does nothing unless that is turned on. Tick Dry run to only count."
        )
        has_sensitive_variables = False

    dry_run = BooleanVar(
        required=False,
        default=False,
        description="Only count and log what would be deleted. Works even when the cleanup is turned off.",
    )

    def run(self, dry_run=False):
        """Delete finished runs past the retention age and log what went."""
        scheduled = bool(getattr(getattr(self, "job_result", None), "scheduled_job_id", None))
        policy = current_policy()
        if dry_run and not policy.enabled:
            self.logger.warning("Run history cleanup is turned off. This count is what it would delete if turned on.")
        result = run_cleanup(
            policy,
            dry_run=bool(dry_run),
            trigger="scheduled" if scheduled else "manual",
            log=self.logger.info,
        )
        return f"{'Would delete' if dry_run else 'Deleted'} {result['removed']} workflow runs."


class IssueDigestJob(Job):
    """Send daily issue digest emails to workflow owners when enabled on the Settings page."""

    class Meta:
        """Job metadata."""

        name = "Send Daily Workflow Issue Digest"
        description = (
            "Send one daily summary email per workflow owner with open/new issues and any alerts held back "
            "by the hourly email cap. Does nothing unless daily digests are turned on."
        )
        has_sensitive_variables = False

    dry_run = BooleanVar(
        required=False,
        default=False,
        description="Log which digests would be sent without sending email.",
    )

    def run(self, dry_run=False):
        """Build and send daily digests."""
        from .issue_alerts import send_daily_digests

        result = send_daily_digests(dry_run=bool(dry_run), log=self.logger.info)
        verb = "Would send" if dry_run else "Sent"
        return f"{verb} {result['sent']} daily issue digest email(s)."


class IssueEscalationJob(Job):
    """Escalate open workflow issues that remain unacknowledged past the configured threshold."""

    class Meta:
        """Job metadata."""

        name = "Escalate Unacknowledged Workflow Issues"
        description = (
            "Escalate open issues still in New status past the configured hour threshold on the Settings page. "
            "Each issue is escalated at most once."
        )
        has_sensitive_variables = False

    dry_run = BooleanVar(
        required=False,
        default=False,
        description="Log which issues would be escalated without adding comments or sending email.",
    )

    def run(self, dry_run=False):
        """Check for unacknowledged issues and escalate them once."""
        from .issue_alerts import escalate_unacknowledged_issues

        result = escalate_unacknowledged_issues(dry_run=bool(dry_run), log=self.logger.info)
        verb = "Would escalate" if dry_run else "Escalated"
        return f"{verb} {result['escalated']} unacknowledged issue(s)."


register_jobs(
    ScheduledWorkflowExecutorJob,
    OrphanedWorkflowRunCleaner,
    WorkflowRunRetentionCleanup,
    IssueDigestJob,
    IssueEscalationJob,
    SyncServiceNowScheduledWorkflowsJob,
    PublishWorkflowsToGit,
    WorkflowGitMaintenance,
)
