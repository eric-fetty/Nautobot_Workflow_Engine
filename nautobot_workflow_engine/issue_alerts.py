"""Daily issue digests and unacknowledged-issue escalation.

Both behaviors are admin-controlled and off by default. While disabled (or while Issues & Feedback
is off), neither opens a network connection or schedules work.

Scheduled Nautobot Jobs (``IssueDigestJob`` and ``IssueEscalationJob``) call these helpers, and
``ensure_issue_schedules`` keeps their ``ScheduledJob`` rows in step with the Settings page.
"""

import logging
from contextlib import suppress
from datetime import timedelta

from django.core.exceptions import ValidationError
from django.core.mail import EmailMultiAlternatives
from django.core.validators import validate_email
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone

from . import issue_email, redaction
from .models import (
    EMAIL_EVENT_DIGEST,
    EMAIL_EVENT_ESCALATED,
    EMAIL_RESULT_CAPPED,
    EMAIL_RESULT_FAILED,
    EMAIL_RESULT_NO_ADDRESS,
    EMAIL_RESULT_SENT,
    ISSUE_CLOSED_STATUSES,
    ISSUE_STATUS_NEW,
    IssueComment,
    IssueDelivery,
    WorkflowIssue,
)
from .settings_helpers import (
    EMAIL_CHANNEL_DEFAULT,
    issue_digest_enabled,
    issue_digest_hour,
    issue_email_link_base,
    issue_escalate_after_hours,
    issue_escalation_enabled,
)

logger = logging.getLogger(__name__)

DIGEST_SCHEDULE_NAME = "Workflow Engine daily issue digest"
DIGEST_JOB_CLASS = "IssueDigestJob"
DIGEST_JOB_TASK = "nautobot_workflow_engine.jobs.IssueDigestJob"

ESCALATION_SCHEDULE_NAME = "Workflow Engine unacknowledged issue escalation"
ESCALATION_JOB_CLASS = "IssueEscalationJob"
ESCALATION_JOB_TASK = "nautobot_workflow_engine.jobs.IssueEscalationJob"
ESCALATION_CRONTAB = "0 * * * *"

# Avoid sending two digests to the same person within 20 hours (e.g., manual run + scheduled run).
DIGEST_DEDUP_HOURS = 20
DIGEST_WINDOW_HOURS = 24
DIGEST_MAX_ITEMS = 25
ESCALATION_COMMENT_PREFIX = "Escalated:"


def digest_crontab(hour=None):
    """Return the daily crontab expression for ``hour`` (0..23)."""
    resolved = issue_digest_hour() if hour is None else max(0, min(int(hour), 23))
    return f"0 {resolved} * * *"


def _schedule_owner():
    """An active superuser to own plugin-created schedules.

    Nautobot's scheduler disables any ScheduledJob whose user is missing ("missing user"),
    so a schedule created without a user never runs.
    """
    from django.contrib.auth import get_user_model

    return get_user_model().objects.filter(is_superuser=True, is_active=True).order_by("pk").first()


def _sync_scheduled_job(*, name, job_class, task, enabled, crontab):
    """Create, update, or disable a single ScheduledJob row. Never creates while disabled."""
    from nautobot.extras.models import Job as JobModel
    from nautobot.extras.models import ScheduledJob

    scheduled = ScheduledJob.objects.filter(name=name).first()
    if scheduled is None:
        if not enabled:
            return False
        job = JobModel.objects.filter(
            module_name="nautobot_workflow_engine.jobs",
            job_class_name=job_class,
        ).first()
        if job is None:
            return False
        ScheduledJob.objects.create(
            name=name,
            task=task,
            job_model=job,
            interval="custom",
            crontab=crontab,
            start_time=timezone.now(),
            enabled=True,
            one_off=False,
            kwargs={},
            args=[],
            user=_schedule_owner(),
        )
        return True

    changed = False
    if scheduled.enabled != enabled:
        scheduled.enabled = enabled
        changed = True
    if enabled and scheduled.crontab != crontab:
        scheduled.crontab = crontab
        changed = True
    if enabled and (scheduled.user_id is None or not scheduled.user.is_active):
        owner = _schedule_owner()
        if owner is not None:
            scheduled.user = owner
            changed = True
    if changed:
        scheduled.save()
    return changed


def ensure_issue_schedules():
    """Keep the daily digest and escalation ScheduledJob rows aligned with Settings."""
    changed = False
    changed |= _sync_scheduled_job(
        name=DIGEST_SCHEDULE_NAME,
        job_class=DIGEST_JOB_CLASS,
        task=DIGEST_JOB_TASK,
        enabled=issue_digest_enabled(),
        crontab=digest_crontab(),
    )
    changed |= _sync_scheduled_job(
        name=ESCALATION_SCHEDULE_NAME,
        job_class=ESCALATION_JOB_CLASS,
        task=ESCALATION_JOB_TASK,
        enabled=issue_escalation_enabled(),
        crontab=ESCALATION_CRONTAB,
    )
    return changed


def _workflow_digest_recipients(workflow):
    """Return ``[User]`` who should include ``workflow`` in their daily digest.

    Owners receive their workflow's issues; backups are included when no owner has an email address.
    """
    owners = issue_email._owner_users(workflow, "owner")
    if any(user.email for user in owners):
        return owners
    backups = issue_email._owner_users(workflow, "backup")
    return owners + [user for user in backups if user not in owners]


def _digest_items_by_user(now):
    """Map active users to ``{"user": User, "issues": [WorkflowIssue], "capped": int}``."""
    since = now - timedelta(hours=DIGEST_WINDOW_HOURS)
    open_issues = list(
        WorkflowIssue.objects.exclude(status__in=ISSUE_CLOSED_STATUSES)
        .select_related("workflow", "assignee")
        .order_by("-last_seen", "-created")
    )

    wf_recipients = {}
    buckets = {}

    def bucket(user):
        entry = buckets.get(user.pk)
        if entry is None:
            entry = {"user": user, "issues": [], "_seen_issues": set(), "capped": 0}
            buckets[user.pk] = entry
        return entry

    for issue in open_issues:
        targets = []
        if issue.workflow_id is not None:
            if issue.workflow_id not in wf_recipients:
                wf_recipients[issue.workflow_id] = _workflow_digest_recipients(issue.workflow)
            targets.extend(wf_recipients[issue.workflow_id])
        if issue.assignee is not None and issue.assignee.is_active:
            targets.append(issue.assignee)
        for user in targets:
            if not user.is_active:
                continue
            entry = bucket(user)
            if issue.pk not in entry["_seen_issues"]:
                entry["_seen_issues"].add(issue.pk)
                entry["issues"].append(issue)

    # Include any overflow alerts held back by the hourly cap in the last 24 hours.
    capped_rows = (
        IssueDelivery.objects.filter(
            result=EMAIL_RESULT_CAPPED,
            created__gte=since,
            user__isnull=False,
        )
        .select_related("user")
        .order_by("created")
    )
    for delivery in capped_rows:
        user = delivery.user
        if user is None or not user.is_active:
            continue
        bucket(user)["capped"] += 1

    return buckets


def _already_sent_digest(user, now):
    cutoff = now - timedelta(hours=DIGEST_DEDUP_HOURS)
    return IssueDelivery.objects.filter(
        event=EMAIL_EVENT_DIGEST,
        user=user,
        result__in=(EMAIL_RESULT_SENT, EMAIL_RESULT_NO_ADDRESS),
        created__gte=cutoff,
    ).exists()


def _issues_list_link():
    path = reverse("plugins:nautobot_workflow_engine:workflowissue_list")
    return f"{issue_email_link_base()}{path}"


def render_digest_email(user, issues, *, capped_count=0, now=None):
    """Return ``(subject, text, html)`` for one recipient's daily digest. Pointer-only and redacted."""
    now = now or timezone.now()
    since = now - timedelta(hours=DIGEST_WINDOW_HOURS)
    ordered = sorted(
        issues,
        key=lambda item: (
            -issue_email.SEVERITY_ORDER.get(item.severity, 0),
            -(item.last_seen or item.created).timestamp(),
        ),
    )
    new_count = sum(1 for item in ordered if item.created >= since)
    unack_count = sum(1 for item in ordered if item.status == ISSUE_STATUS_NEW)
    rows = [
        {
            "reference": item.reference,
            "title": redaction.redact_text(item.title)[:160],
            "workflow": redaction.redact_text(item.workflow_name or (item.workflow.name if item.workflow else ""))[
                :120
            ],
            "severity": item.get_severity_display(),
            "status": item.get_status_display(),
            "count": item.occurrence_count,
            "is_new": item.created >= since,
            "link": issue_email.issue_link(item),
        }
        for item in ordered[:DIGEST_MAX_ITEMS]
    ]
    list_link = _issues_list_link()
    subject = f"[Workflow Engine] Daily issue digest: {len(ordered)} open"
    if new_count:
        subject += f", {new_count} new"
    context = {
        "username": user.get_username(),
        "date_label": now.strftime("%Y-%m-%d"),
        "open_count": len(ordered),
        "new_count": new_count,
        "unack_count": unack_count,
        "capped_count": capped_count,
        "rows": rows,
        "more_count": max(0, len(ordered) - len(rows)),
        "list_link": list_link,
        "full_link": list_link.startswith(("http://", "https://")),
    }
    text = render_to_string("nautobot_workflow_engine/email/issue_digest.txt", context)
    html = render_to_string("nautobot_workflow_engine/email/issue_digest.html", context)
    return subject, text, html


def send_daily_digests(*, now=None, dry_run=False, log=None):
    """Send daily digest emails to workflow owners and assignees with open issues or held-back alerts."""
    now = now or timezone.now()
    log = log or (lambda message: None)
    summary = {"sent": 0, "skipped_empty": 0, "skipped_dedup": 0, "no_address": 0, "failed": 0, "dry_run": dry_run}

    if not issue_digest_enabled() and not dry_run:
        log("Daily issue digest is turned off on the Settings page, so nothing was sent.")
        return summary

    buckets = _digest_items_by_user(now)
    if not buckets:
        log("No open issues or held-back alerts to include in a daily digest.")
        return summary

    channel = None
    channel_name = EMAIL_CHANNEL_DEFAULT
    channel_error = ""
    if not dry_run:
        try:
            channel = issue_email.current_channel()
            channel_name = channel.name if channel is not None else EMAIL_CHANNEL_DEFAULT
        except issue_email.EmailChannelError as exc:
            channel_error = issue_email.safe_error(exc)

    connection = None
    try:
        for entry in buckets.values():
            user = entry["user"]
            issues = entry["issues"]
            capped = entry["capped"]
            if not issues and not capped:
                summary["skipped_empty"] += 1
                continue
            if _already_sent_digest(user, now):
                summary["skipped_dedup"] += 1
                continue

            address = (user.email or "").strip()
            valid_address = False
            if address:
                try:
                    validate_email(address)
                    valid_address = True
                except ValidationError:
                    valid_address = False

            if not valid_address:
                summary["no_address"] += 1
                if not dry_run:
                    IssueDelivery.objects.create(
                        issue=None,
                        event=EMAIL_EVENT_DIGEST,
                        user=user,
                        recipient="",
                        channel_name=channel_name,
                        result=EMAIL_RESULT_NO_ADDRESS,
                        error="User has no valid email address.",
                    )
                continue

            subject, text, html = render_digest_email(user, issues, capped_count=capped, now=now)
            if dry_run:
                summary["sent"] += 1
                log(f"[dry-run] Would send digest to {address}: {subject}")
                continue

            if channel_error:
                summary["failed"] += 1
                IssueDelivery.objects.create(
                    issue=None,
                    event=EMAIL_EVENT_DIGEST,
                    user=user,
                    recipient=address,
                    channel_name=channel_name,
                    result=EMAIL_RESULT_FAILED,
                    subject=subject[:200],
                    error=channel_error,
                )
                continue

            try:
                if connection is None:
                    connection = issue_email.open_connection(channel)
                    connection.open()
                message = EmailMultiAlternatives(
                    subject=subject,
                    body=text,
                    from_email=issue_email.from_address(channel),
                    to=[address],
                    connection=connection,
                )
                message.attach_alternative(html, "text/html")
                message.send(fail_silently=False)
                IssueDelivery.objects.create(
                    issue=None,
                    event=EMAIL_EVENT_DIGEST,
                    user=user,
                    recipient=address,
                    channel_name=channel_name,
                    result=EMAIL_RESULT_SENT,
                    subject=subject[:200],
                )
                summary["sent"] += 1
                log(f"Sent daily digest to {address} ({len(issues)} open issue(s)).")
            except Exception as exc:  # noqa: BLE001 - mail errors must never crash the job
                err = issue_email.safe_error(exc)
                IssueDelivery.objects.create(
                    issue=None,
                    event=EMAIL_EVENT_DIGEST,
                    user=user,
                    recipient=address,
                    channel_name=channel_name,
                    result=EMAIL_RESULT_FAILED,
                    subject=subject[:200],
                    error=err,
                )
                summary["failed"] += 1
                logger.warning("Daily issue digest to %s failed: %s", address, err)
    finally:
        if connection is not None:
            with suppress(Exception):
                connection.close()

    return summary


def _already_escalated(issue):
    """True when ``issue`` has already been escalated once (via timeline comment or delivery log)."""
    if IssueComment.objects.filter(
        issue=issue,
        kind="system",
        body__startswith=ESCALATION_COMMENT_PREFIX,
    ).exists():
        return True
    return IssueDelivery.objects.filter(
        issue=issue,
        event=EMAIL_EVENT_ESCALATED,
        result__in=(EMAIL_RESULT_SENT, EMAIL_RESULT_NO_ADDRESS, EMAIL_RESULT_CAPPED),
    ).exists()


def escalate_unacknowledged_issues(*, now=None, dry_run=False, log=None):
    """Escalate open issues still in New status past ``issues_escalate_after_hours``."""
    now = now or timezone.now()
    log = log or (lambda message: None)
    hours = issue_escalate_after_hours()
    summary = {"escalated": 0, "skipped_dedup": 0, "hours": hours, "dry_run": dry_run}

    if not issue_escalation_enabled() and not dry_run:
        log("Unacknowledged-issue escalation is turned off on the Settings page, so nothing was escalated.")
        return summary
    if hours <= 0:
        log("Escalation threshold is 0 hours (off), so nothing was escalated.")
        return summary

    cutoff = now - timedelta(hours=hours)
    candidates = (
        WorkflowIssue.objects.filter(status=ISSUE_STATUS_NEW, created__lte=cutoff)
        .select_related("workflow", "assignee", "reporter")
        .order_by("created")
    )

    for issue in candidates:
        if _already_escalated(issue):
            summary["skipped_dedup"] += 1
            continue
        if dry_run:
            summary["escalated"] += 1
            log(
                f"[dry-run] Would escalate {issue.reference} (unacknowledged since {issue.created:%Y-%m-%d %H:%M UTC})."
            )
            continue

        body = (
            f"{ESCALATION_COMMENT_PREFIX} unacknowledged for more than {hours} hour(s) "
            f"(opened {issue.created:%Y-%m-%d %H:%M UTC})."
        )
        IssueComment.objects.create(issue=issue, kind="system", body=body)
        issue_email.deliver(issue.pk, EMAIL_EVENT_ESCALATED, detail={"hours": hours})
        summary["escalated"] += 1
        log(f"Escalated {issue.reference} after {hours} hour(s) unacknowledged.")

    return summary
