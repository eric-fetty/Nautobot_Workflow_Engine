"""Automatic issues for failed runs, grouped by fingerprint.

Off unless both Issues & Feedback and "Report failed runs automatically" are on. A post_save
receiver notices when a run moves into a counted result (failed or partial by default) and, once
the transaction commits, opens an issue or adds a repeat to the open issue with the same
fingerprint. It never raises and never changes the run.

Rules:

* One open issue per fingerprint. A repeat adds an ``IssueOccurrence`` (the latest 50 are kept),
  bumps the count and points the issue at the newest run.
* A repeat after the issue was resolved by hand reopens it as a regression when it ran on a
  revision newer than the one that fixed it (``fixed_in_revision``). With no fixing revision
  recorded, any repeat after resolving reopens it. An older revision only bumps the count.
* "Won't fix" issues only count repeats. A duplicate passes the repeat to the issue it duplicates.
* Nothing here resolves an issue: that is always a person.
* With email on, a new issue and a regression email the owners; a repeat emails them only when the
  count reaches 10 and 100 (see issue_email).
"""

import hashlib
import logging
import re

from django.db import transaction
from django.utils import timezone

from . import issue_email, issue_evidence, redaction, run_log
from .settings_helpers import auto_report_enabled, auto_report_statuses

logger = logging.getLogger(__name__)

_NORMALIZE = (
    (re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?\b"), "<time>"),
    (re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I), "<uuid>"),
    (re.compile(r"\b\d{1,3}(\.\d{1,3}){3}(/\d{1,2})?\b"), "<ip>"),
    (re.compile(r"\b(?:[0-9a-f]{1,4}:){2,7}[0-9a-f]{0,4}\b", re.I), "<ip>"),
    (re.compile(r"\b0x[0-9a-f]+\b|\b[0-9a-f]{8,}\b", re.I), "<hex>"),
    (re.compile(r"\"[^\"\n]{0,200}\"|'[^'\n]{0,200}'"), "<value>"),
    (re.compile(r"\d+"), "<n>"),
    (re.compile(r"\s+"), " "),
)


def normalize_message(message):
    """The error message with the parts that change from run to run taken out."""
    text = str(message or "")[:2000]
    for pattern, replacement in _NORMALIZE:
        text = pattern.sub(replacement, text)
    return text.strip().lower()[:500]


def fingerprint(workflow_key, phase, step_name, error_type, message):
    """sha256 of the workflow key, phase, step, exception class and normalised message."""
    parts = [workflow_key or "", phase or "", step_name or "", error_type or "", normalize_message(message)]
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()


def failure_facts(run):
    """``(phase, step, error_type, message)`` for a failed run, from its step results or its log."""
    step = issue_evidence.failing_step(run)
    if step is not None:
        phase, name, result = step
        error_type = str(result.get("error_type") or "")
        message = str(result.get("error") or "")
        if not error_type:
            found = issue_evidence.log_range(
                run.log, 2000, phase=phase, step=name, log_index=getattr(run, "log_index", None)
            )
            if found:
                error_type = issue_evidence.error_type_from_log(run.log, *found)
        return phase, name[:100], error_type[:200], message
    lines = [run_log.strip_log_prefix(line) for line in (run.log or "").splitlines()]
    message = next((line[len("ERROR:") :].strip() for line in reversed(lines) if line.startswith("ERROR:")), "")
    found = issue_evidence.log_range(run.log, 2000, log_index=getattr(run, "log_index", None))
    error_type = issue_evidence.error_type_from_log(run.log, *found) if found else ""
    return "", "", error_type[:200], message or f"Run ended {run.status}"


def _title(run, step_name, error_type):
    what = f"Step '{step_name}' failed" if step_name else f"{run.workflow.name} {run.status}"
    return f"{what}: {error_type}"[:200] if error_type else what[:200]


def _evidence(run):
    """Pointer, inputs, step and revision from the run. The log text is never copied."""
    fields = issue_evidence.capture(run, None)
    fields.pop("error_type", None)
    return fields


def _add_occurrence(issue, run, now):
    from .models import IssueOccurrence

    IssueOccurrence.objects.create(issue=issue, run=run, occurred_at=now, revision_number=run.revision_number)
    keep = list(
        IssueOccurrence.objects.filter(issue=issue)
        .order_by("-occurred_at", "-pk")
        .values_list("pk", flat=True)[: IssueOccurrence.MAX_OCCURRENCES_KEPT]
    )
    IssueOccurrence.objects.filter(issue=issue).exclude(pk__in=keep).delete()


def _note(issue, body):
    from .models import IssueComment

    IssueComment.objects.create(issue=issue, author=None, kind="system", body=body)


def _is_regression(issue, run):
    fixed = issue.fixed_in_revision
    if fixed is None:
        return True
    return run.revision_number is not None and run.revision_number > fixed


def _repeat(issue, run, now):
    """Add ``run`` as a repeat of ``issue``. Returns the issue (maybe reopened)."""
    from .models import ISSUE_STATUS_NEW, ISSUE_STATUS_RESOLVED

    issue.occurrence_count = (issue.occurrence_count or 0) + 1
    issue.last_seen = now
    issue.last_run = run
    for name, value in _evidence(run).items():
        if name not in ("workflow", "first_run"):
            setattr(issue, name, value)
    reopened = False
    if issue.status == ISSUE_STATUS_RESOLVED and _is_regression(issue, run):
        reopened = True
        issue.status = ISSUE_STATUS_NEW
        issue.resolved_at = None
        issue.resolved_by = None
        revision = f"revision {run.revision_number}" if run.revision_number else "an unknown revision"
        fixed = f" (fixed in revision {issue.fixed_in_revision})" if issue.fixed_in_revision else ""
        issue.save()
        _note(issue, f"Reopened as a regression: the same failure happened again on {revision}{fixed}.")
    else:
        issue.save()
    _add_occurrence(issue, run, now)
    issue_email.notify(issue, issue_email.repeat_event(issue, reopened))
    return issue


def report_failure(run_id):
    """Open or update the automatic issue for one failed run. Never raises; returns the issue or None."""
    try:
        return _report_failure(run_id)
    except Exception:  # noqa: BLE001 - reporting must never affect a run
        logger.exception("Could not report workflow run %s as an issue", run_id)
        return None


def _report_failure(run_id):
    from .models import (
        ISSUE_KIND_AUTO_FAILURE,
        ISSUE_STATUS_DUPLICATE,
        ISSUE_STATUS_RESOLVED,
        IssueOccurrence,
        Workflow,
        WorkflowIssue,
        WorkflowRun,
    )

    if not auto_report_enabled():
        return None
    run = WorkflowRun.objects.select_related("workflow").filter(pk=run_id).first()
    if run is None or run.status not in auto_report_statuses():
        return None
    phase, step_name, error_type, message = failure_facts(run)
    key = fingerprint(run.workflow.key, phase, step_name, error_type, message)
    now = timezone.now()
    with transaction.atomic():
        # One failure at a time per workflow, so two runs failing together can't open two issues.
        Workflow.objects.select_for_update().filter(pk=run.workflow_id).first()
        if IssueOccurrence.objects.filter(run=run).exists():
            return None
        same = WorkflowIssue.objects.filter(fingerprint=key, kind=ISSUE_KIND_AUTO_FAILURE)
        issue = same.exclude(status__in=("resolved", "wont_fix", "duplicate")).order_by("-number").first()
        if issue is None:
            issue = same.order_by("-number").first()
            seen = set()
            while (
                issue is not None
                and issue.status == ISSUE_STATUS_DUPLICATE
                and issue.duplicate_of_id
                and issue.pk not in seen
            ):
                seen.add(issue.pk)
                issue = issue.duplicate_of
        if issue is not None and (issue.is_open or issue.status in (ISSUE_STATUS_RESOLVED, "wont_fix")):
            return _repeat(issue, run, now)
        fields = _evidence(run)
        fields.update(
            {
                "kind": ISSUE_KIND_AUTO_FAILURE,
                "title": _title(run, step_name, error_type),
                "description": redaction.redact_text(message)[:2000],
                "phase": phase,
                "step_name": step_name,
                "error_type": error_type,
                "fingerprint": key,
                "occurrence_count": 1,
                "first_seen": now,
                "last_seen": now,
                "last_run": run,
            }
        )
        issue = WorkflowIssue.objects.create(**fields)
        _add_occurrence(issue, run, now)
        issue_email.notify(issue, issue_email.EMAIL_EVENT_NEW_FAILURE)
        return issue


def remember_status(sender, instance, **kwargs):  # pylint: disable=unused-argument
    """post_init: note the run's status, so post_save can tell when it changed."""
    instance._nwe_status_seen = instance.__dict__.get("status")


def report_on_save(sender, instance, created, update_fields=None, raw=False, **kwargs):  # pylint: disable=unused-argument
    """post_save: when a run moves into a counted result, report it after the transaction commits."""
    if raw or (update_fields is not None and "status" not in update_fields):
        return
    try:
        status = instance.status
        previous = getattr(instance, "_nwe_status_seen", None)
        instance._nwe_status_seen = status
        if (status == previous and not created) or status not in ("failed", "partial"):
            return
        if not auto_report_enabled() or status not in auto_report_statuses():
            return
        run_id = instance.pk
        transaction.on_commit(lambda: report_failure(run_id))
    except Exception:  # noqa: BLE001 - never block a run save
        logger.exception("Could not queue workflow run %s for an automatic issue", getattr(instance, "pk", None))


def snapshot_before_delete(sender, instance, **kwargs):  # pylint: disable=unused-argument
    """pre_delete on a run: keep a capped, redacted copy of the log lines its issues point to."""
    try:
        from django.db.models import Q

        from .models import ISSUE_LOG_SOURCE_USER, WorkflowIssue
        from .settings_helpers import issue_log_excerpt_lines

        limit = max(issue_log_excerpt_lines(), 1)
        issues = WorkflowIssue.objects.filter(
            Q(last_run=instance)
            | Q(first_run=instance, last_run__isnull=True)
            | Q(first_run=instance, last_run=instance),
            log_first_line__isnull=False,
            log_excerpt_snapshot="",
        )
        for issue in issues:
            text = (instance.user_log if issue.log_source == ISSUE_LOG_SOURCE_USER else instance.log) or ""
            lines = text.splitlines()[issue.log_first_line - 1 : issue.log_last_line or None][-limit:]
            snapshot = redaction.redact_text("\n".join(lines))[: issue_evidence.MAX_SNAPSHOT_BYTES]
            WorkflowIssue.objects.filter(pk=issue.pk).update(log_excerpt_snapshot=snapshot)
    except Exception:  # noqa: BLE001 - never block a delete
        logger.exception("Could not keep the log excerpt of workflow run %s", getattr(instance, "pk", None))
