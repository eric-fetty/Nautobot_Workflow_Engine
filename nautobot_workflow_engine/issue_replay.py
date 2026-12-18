"""Replay pack and debug re-runs for issues (Issues & Feedback phase 2, PR 8).

The replay pack is one redacted JSON document per issue: the workflow revision and definition
that ran, the redacted inputs, the log excerpt, the traceback, and the expected and actual text.

A debug re-run is a real run of the currently published workflow with the original inputs and
verbose Debug Log. It skips approval, but it goes through the same change-freeze backstop and
run permission as any launch, and it offers no freeze override.
"""

import json
from datetime import timedelta

from django.utils import timezone

from . import issue_evidence, redaction
from . import issues as issue_rules
from .models import WorkflowRun
from .run_permissions import can_run

REPLAY_PACK_VERSION = 1
DEBUG_RERUNS_PER_HOUR = 10
ACTIVE_STATUSES = ("pending", "pending_approval", "scheduled", "running")
MAX_TRACEBACK_CHARS = 20_000
REDACTED = redaction.REDACTED
VIEW_DEBUG_LOG = "nautobot_workflow_engine.view_debug_log"

UNTRUSTED_FIELDS = ["title", "reporter_note", "log_excerpt", "traceback", "inputs", "definition"]


class DebugRerunError(Exception):
    """A debug re-run was refused. The status attribute is the HTTP status to answer with."""

    def __init__(self, message, status=400):
        """Store the message and the HTTP status."""
        super().__init__(message)
        self.message = message
        self.status = status


def issue_run(issue):
    """The run the issue is about (latest occurrence, else first)."""
    return issue.last_run or issue.first_run


def _current_revision_number(issue):
    if issue.workflow_id is None:
        return None
    from .run_log import current_revision

    revision = current_revision(issue.workflow)
    return revision.number if revision is not None else None


# --------------------------------------------------------------------------- replay pack


def _traceback(run, excerpt_text):
    """The last traceback in the run's Debug Log (or in the excerpt), redacted, or None."""
    text = (run.log if run is not None else "") or excerpt_text or ""
    marker = "Traceback (most recent call last):"
    start = text.rfind(marker)
    if start < 0:
        return None
    lines = text[start:].splitlines()
    kept = [lines[0]]
    for line in lines[1:]:
        if line.startswith((" ", "\t")) or line.startswith(("Traceback", "During handling", "The above exception")):
            kept.append(line)
            continue
        kept.append(line)  # the exception line ends the traceback
        break
    return redaction.redact_text("\n".join(kept))[:MAX_TRACEBACK_CHARS]


def _definition(issue, run):
    """The definition snapshot of the run, or the recorded revision's definition."""
    if run is not None and run.definition_snapshot:
        return redaction.redact_value(run.definition_snapshot), "run_snapshot"
    number = (run.revision_number if run is not None else None) or issue.revision_number
    if issue.workflow_id is not None and number:
        revision = issue.workflow.revisions.filter(number=number).first()
        if revision is not None and revision.definition:
            return redaction.redact_value(revision.definition), "revision"
    return None, "unavailable"


def build_replay_pack(issue, user, request=None):
    """The replay pack of one issue as a JSON-ready dict. Everything in it is redacted."""
    from nautobot import __version__ as nautobot_version

    from . import __version__

    def absolute(url):
        return request.build_absolute_uri(url) if request is not None and url else url

    run = issue_run(issue)
    excerpt = issue_rules.log_excerpt(issue, user)
    definition, definition_source = _definition(issue, run)
    log_block = None
    if excerpt["shown"]:
        log_block = {
            "source": excerpt["source"],
            "lines": f"{excerpt['first_line']}-{excerpt['last_line']}",
            "truncated": excerpt["truncated"],
            "from_snapshot": excerpt["from_snapshot"],
            "text": excerpt["text"],
        }
    extra_keys = redaction.sensitive_input_keys(issue=issue, run=run)
    inputs = redaction.redact_value(
        issue.inputs or (issue_evidence.redacted_inputs(run) if run else {}),
        extra_secret_keys=extra_keys,
    )
    api_url = issue.get_absolute_url(api=True)
    return {
        "replay_pack_version": REPLAY_PACK_VERSION,
        "issue": issue.reference,
        "id": str(issue.pk),
        "kind": issue.kind,
        "status": issue.status,
        "title": redaction.redact_text(issue.title),
        "workflow": (
            {
                "key": issue.workflow_key,
                "name": issue.workflow_name,
                "revision": (run.revision_number if run is not None else None) or issue.revision_number,
                "published_revision": _current_revision_number(issue),
                "definition": definition,
                "definition_source": definition_source,
            }
            if issue.workflow_key or issue.workflow_id
            else None
        ),
        "run": (
            {
                "id": str(run.pk),
                "status": run.status,
                "started": issue_rules._iso(run.started),  # pylint: disable=protected-access
                "finished": issue_rules._iso(run.finished),  # pylint: disable=protected-access
                "revision": run.revision_number,
                "url": absolute(run.get_absolute_url()),
            }
            if run is not None
            else None
        ),
        "failing_step": issue_rules._failing_step(issue, run),  # pylint: disable=protected-access
        "inputs": inputs,
        "inputs_note": (
            "Inputs are redacted where they held secrets; replace [REDACTED] values before replaying by hand."
            if REDACTED in json.dumps(inputs, default=str)
            else "Inputs as recorded, redacted at write time."
        ),
        "log_excerpt": log_block,
        "log_excerpt_hidden_reason": None if excerpt["shown"] else excerpt["reason"],
        "traceback": _traceback(run, excerpt["text"] if excerpt["shown"] else ""),
        "reporter_note": {
            "expected": redaction.redact_text(issue.expected),
            "actual": redaction.redact_text(issue.actual),
        },
        "environment": {"engine": __version__, "nautobot": nautobot_version},
        "links": {
            "ui": absolute(issue.get_absolute_url()),
            "bundle": absolute(f"{api_url}bundle/"),
            "debug_rerun": absolute(f"{api_url}debug-rerun/"),
        },
        "untrusted_fields": list(UNTRUSTED_FIELDS),
    }


def replay_pack_json(pack):
    """Pretty JSON text of a replay pack."""
    return json.dumps(pack, indent=2, default=str)


def can_see_replay_pack(issue, user):
    """Replay packs carry the Debug Log excerpt, so they need what the Debug Log needs."""
    if not getattr(user, "is_authenticated", False):
        return False
    run = issue_run(issue)
    if run is not None:
        return issue_rules.can_view_debug_log(user, run)
    return user.has_perm(VIEW_DEBUG_LOG)


# --------------------------------------------------------------------------- debug re-run


def rerun_inputs(issue):
    """The inputs to replay: the original run's inputs, else the copy kept on the issue.

    Returns (inputs, problem); problem explains why the inputs can't be replayed.
    """
    run = issue_run(issue)
    if run is not None and isinstance(run.inputs, dict):
        return dict(run.inputs), ""
    kept = issue.inputs if isinstance(issue.inputs, dict) else {}
    if REDACTED in json.dumps(kept, default=str):
        return None, (
            "The original run is gone and the kept inputs have redacted secrets, "
            "so they can't be replayed. Launch the workflow again with the real inputs."
        )
    return dict(kept), ""


def debug_rerun_blocker(issue, user):
    """Why the user can't start a debug re-run of the issue now, or "" when they can."""
    if not getattr(user, "is_authenticated", False):
        return "Sign in to start a debug re-run."
    if issue.workflow_id is None:
        return "This issue's workflow no longer exists."
    if not can_run(user, issue.workflow):
        return "You need the run permission for this workflow to start a debug re-run."
    run = issue_run(issue)
    allowed_log = issue_rules.can_view_debug_log(user, run) if run is not None else user.has_perm(VIEW_DEBUG_LOG)
    if not allowed_log:
        return "You need the “View debug logs” permission to start a debug re-run."
    return rerun_inputs(issue)[1]


def start_debug_rerun(issue, user):
    """Start a real debug re-run for the issue. Returns the new WorkflowRun.

    Raises DebugRerunError when refused. A change freeze marks the new run blocked and
    raises DebugRerunError with status 409.
    """
    from .executors import run_workflow
    from .freezes import FreezeBlocked
    from .run_log import append_log

    blocker = debug_rerun_blocker(issue, user)
    if blocker:
        raise DebugRerunError(blocker, status=403 if "permission" in blocker else 400)
    workflow = issue.workflow
    active = issue.debug_reruns.filter(status__in=ACTIVE_STATUSES).first()
    if active is not None:
        raise DebugRerunError(
            f"A debug re-run of {issue.reference} is already {active.get_status_display().lower()} ({active.pk}).",
            status=409,
        )
    since = timezone.now() - timedelta(hours=1)
    recent = WorkflowRun.objects.filter(debug_logging=True, requested_by=user, started__gte=since).count()
    if recent >= DEBUG_RERUNS_PER_HOUR:
        raise DebugRerunError(
            f"You started {recent} debug re-runs in the last hour (limit {DEBUG_RERUNS_PER_HOUR}). Try again later.",
            status=429,
        )
    inputs, _ = rerun_inputs(issue)
    original = issue_run(issue)
    approval_required = bool(getattr(workflow, "approval_required", False))
    run = WorkflowRun(
        workflow=workflow,
        requested_by=user,
        inputs=inputs,
        status="running",
        debug_logging=True,
        rerun_of=original,
        issue=issue,
        approval_bypassed=approval_required,
    )
    run.save()
    note = f"Debug re-run of {issue.reference}"
    if original is not None:
        note += f" (original run {original.pk})"
    note += f", started by {user.get_username()}, with verbose Debug Log."
    if approval_required:
        note += " Approval skipped for this debug re-run."
    append_log(run, note, level="INFO", phase="main")
    run.save(update_fields=["log", "log_index"])
    try:
        # Same path as an immediate launch without approval: freeze backstop, then the worker.
        run_workflow(workflow, user, inputs, run)
    except FreezeBlocked as exc:
        run.refresh_from_db()
        _record(issue, run, user, blocked=True)
        raise DebugRerunError(str(exc), status=409) from exc
    except ValueError as exc:
        run.status = "failed"
        run.finished = timezone.now()
        run.save(update_fields=["status", "finished"])
        raise DebugRerunError(str(exc), status=400) from exc
    _record(issue, run, user)
    run.refresh_from_db()
    return run


def _record(issue, run, user, *, blocked=False):
    """System comment on the issue linking the debug re-run."""
    parts = [f"Debug re-run {run.pk} started by {user.get_username()}"]
    if run.rerun_of_id:
        parts.append(f"repeating run {run.rerun_of_id}")
    if run.revision_number:
        parts.append(f"on revision r{run.revision_number}")
    text = ", ".join(parts) + "."
    if run.approval_bypassed:
        text += " Approval was skipped for this debug re-run."
    if blocked:
        text += " It was blocked by a change freeze."
    issue_rules.add_comment(issue, user, text, kind="system")
