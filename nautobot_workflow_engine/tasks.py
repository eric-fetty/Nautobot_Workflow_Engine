"""Celery tasks for AWX job monitoring and workflow execution."""

import logging
import time
import traceback

import requests
from django.utils import timezone
from nautobot.core.celery import app  # In RQ setups, adjust to RQ equivalent
from nautobot.extras.models import ExternalIntegration

from .executors import parse_awx_auth, run_pre_actions_for_scheduled_run
from .models import AwxRun, WorkflowRun
from .run_log import append_log
from .scheduling import create_scheduled_job_for_run
from .settings_helpers import get_setting

logger = logging.getLogger(__name__)


@app.task
def poll_awx_job(awx_run_pk: int):
    """Poll AWX job status until completion and update workflow run status."""
    poll_seconds = int(get_setting("awx_poll_seconds", 5) or 5)
    ar = AwxRun.objects.select_related("workflow_run").get(pk=awx_run_pk)
    integ = ExternalIntegration.objects.get(name=get_setting("awx_external_integration_name", "AWX"))
    url = integ.remote_url.rstrip("/")
    verify = integ.verify_ssl
    username, password = parse_awx_auth(integ)

    while True:
        r = requests.get(f"{url}/api/v2/jobs/{ar.job_id}/", auth=(username, password), verify=verify, timeout=15)
        r.raise_for_status()
        payload = r.json()
        status = payload.get("status")
        ar.status = status
        ar.raw = payload
        ar.save(update_fields=["status", "raw"])

        if status in {"successful", "failed", "error", "canceled"}:
            rr = ar.workflow_run
            # Append to existing logs instead of overwriting
            poll_level = "ERROR" if status in {"failed", "error"} else ("WARNING" if status == "canceled" else "INFO")
            append_log(rr, f"AWX polling task: job {ar.job_id} -> {status}", level=poll_level)

            # Log artifacts info if present for debugging
            if status == "successful" and payload.get("artifacts"):
                append_log(rr, f"AWX job artifacts captured: {list(payload['artifacts'].keys())}", level="INFO")
            elif status == "successful":
                append_log(rr, "AWX job completed without artifacts", level="INFO")

            rr.save(update_fields=["log", "log_index"])
            break
        time.sleep(poll_seconds)


@app.task(bind=True)
def execute_workflow_task(self, workflow_run_id):
    """Execute a complete workflow in the background."""
    from .executors import _run_workflow_synchronous

    try:
        workflow_run = WorkflowRun.objects.get(pk=workflow_run_id)
        # Status should already be 'running', but ensure it for safety
        if workflow_run.status not in ("running", "canceled"):
            workflow_run.status = "running"
            workflow_run.save(update_fields=["status"])

        # Execute the workflow using the synchronous version
        _run_workflow_synchronous(workflow_run)

    except Exception as exc:
        try:
            workflow_run = WorkflowRun.objects.get(pk=workflow_run_id)
            workflow_run.status = "failed"
            append_log(workflow_run, f"Task execution failed: {exc}\n{traceback.format_exc()}", level="ERROR")
            workflow_run.finished = timezone.now()
            workflow_run.save()
        except Exception:  # noqa: S110
            # If we can't even update the workflow run, just let the task fail
            pass
        raise


@app.task(bind=True)
def prepare_scheduled_workflow_task(self, workflow_run_id):
    """Run pre-actions asynchronously, then create the delayed ScheduledJob for main execution."""
    try:
        workflow_run = WorkflowRun.objects.select_related("workflow", "requested_by").get(pk=workflow_run_id)

        if workflow_run.status == "canceled":
            return

        if workflow_run.status != "running":
            workflow_run.status = "running"
            workflow_run.save(update_fields=["status"])

        if not workflow_run.scheduled_for:
            raise RuntimeError("Scheduled execution requested, but no scheduled_for timestamp was set.")

        # Change freeze: a freeze may have been created since the launch page checked.
        # Check now (pre-actions would run now) and the scheduled time, before any pre-action.
        if _blocked_by_freeze(workflow_run, times=[timezone.now(), workflow_run.scheduled_for]):
            return

        append_log(
            workflow_run, "Preparing scheduled workflow: executing pre-actions...", tidy=True, level="INFO", phase="pre"
        )
        workflow_run.save(update_fields=["log", "log_index"])

        run_pre_actions_for_scheduled_run(workflow_run)
        workflow_run.refresh_from_db()

        if workflow_run.status == "canceled":
            return
        if _blocked_by_freeze(workflow_run, times=[timezone.now(), workflow_run.scheduled_for]):
            return
        create_scheduled_job_for_run(workflow_run)
        workflow_run.refresh_from_db(fields=["scheduled_job", "status"])
        append_log(
            workflow_run,
            f"Scheduled job created; execution planned for {workflow_run.scheduled_for.strftime('%Y-%m-%d %H:%M:%S')} UTC",
            level="INFO",
            phase="pre",
        )
        workflow_run.save(update_fields=["log", "log_index"])

    except Exception as exc:
        logger.exception("prepare_scheduled_workflow_task failed for run %s", workflow_run_id)
        try:
            workflow_run = WorkflowRun.objects.get(pk=workflow_run_id)
            if workflow_run.status != "canceled":
                workflow_run.status = "failed"
                workflow_run.finished = timezone.now()
                append_log(
                    workflow_run,
                    f"Scheduling aborted: {exc}\n{traceback.format_exc()}",
                    tidy=True,
                    level="ERROR",
                    phase="pre",
                )
                workflow_run.save(update_fields=["status", "finished", "log", "log_index", "phase_results", "user_log"])
        except Exception:  # noqa: S110
            pass
        raise


def _blocked_by_freeze(workflow_run, times):
    """Mark the run Blocked by freeze and return True when a freeze covers any of ``times``."""
    from .freezes import block_run, check_launch

    decision = check_launch(
        workflow_run.workflow,
        workflow_run.requested_by,
        override_reason=workflow_run.freeze_override_reason or "",
        times=times,
    )
    if not decision.blocked:
        return False
    block_run(workflow_run, decision, when="while it was being scheduled, before pre-actions")
    return True
