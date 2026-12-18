"""Issues & Feedback email: who hears about what, flood control, safe content and the delivery log.

Off until an admin turns on both Issues & Feedback and **Send email notifications**. While either is
off, nothing here schedules work or opens a connection.

Mail goes through Django's mail connection: Nautobot's own EMAIL_* settings by default, or a named
IssueEmailChannel with its own SMTP server and a Secrets Group for the sign-in. Emails carry a
pointer (reference, title, workflow, counts and a link), never log lines or inputs. Everything is
redacted again on the way out.

Every attempt is recorded as an IssueDelivery: sent, failed, held back by the per-issue quiet time
or the hourly limit, or skipped because the person has no email address. Sending never raises into
the caller, so a mail problem can't break a report, a triage change or a workflow run.
"""

import logging
import ssl
from datetime import timedelta

from django.core.exceptions import ValidationError
from django.core.mail import EmailMultiAlternatives, get_connection
from django.core.mail.backends.smtp import EmailBackend as SmtpEmailBackend
from django.core.validators import validate_email
from django.db import transaction
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.functional import cached_property

from . import redaction
from .models import (
    EMAIL_EVENT_ASSIGNED,
    EMAIL_EVENT_ESCALATED,
    EMAIL_EVENT_FIX_LINKED,
    EMAIL_EVENT_NEW_FAILURE,
    EMAIL_EVENT_NEW_REPORT,
    EMAIL_EVENT_REGRESSION,
    EMAIL_EVENT_REPEAT,
    EMAIL_EVENT_STATUS_CHANGED,
    EMAIL_EVENT_TEST,
    EMAIL_RESULT_CAPPED,
    EMAIL_RESULT_COOLDOWN,
    EMAIL_RESULT_FAILED,
    EMAIL_RESULT_NO_ADDRESS,
    EMAIL_RESULT_SENT,
    EMAIL_SECURITY_STARTTLS,
    ISSUE_SEVERITY_CHOICES,
    ISSUE_STATUS_CHOICES,
    IssueDelivery,
    IssueEmailChannel,
    WorkflowIssue,
    WorkflowOwnership,
)
from .settings_helpers import (
    EMAIL_CHANNEL_DEFAULT,
    issue_email_channel_name,
    issue_email_enabled,
    issue_email_full_detail,
    issue_email_link_base,
    issue_max_emails_per_hour,
    issue_notify_cooldown_minutes,
)

logger = logging.getLogger(__name__)

# Imported by path, so tests can swap in Django's in-memory backend.
CHANNEL_BACKEND = "nautobot_workflow_engine.issue_email.ChannelEmailBackend"
# Emails about a failure that keeps happening: the first one, then only at these counts.
REPEAT_MILESTONES = (10, 100)
MAX_DESCRIPTION = 2000
SEVERITY_ORDER = {value: index for index, (value, _label) in enumerate(ISSUE_SEVERITY_CHOICES)}
OWNER_EVENTS = (EMAIL_EVENT_NEW_REPORT, EMAIL_EVENT_NEW_FAILURE, EMAIL_EVENT_REPEAT, EMAIL_EVENT_REGRESSION)

SUBJECT_LABELS = {
    EMAIL_EVENT_NEW_REPORT: "New report",
    EMAIL_EVENT_NEW_FAILURE: "New failure",
    EMAIL_EVENT_REPEAT: "Seen {count} times",
    EMAIL_EVENT_REGRESSION: "Regression",
    EMAIL_EVENT_ASSIGNED: "Assigned to you",
    EMAIL_EVENT_STATUS_CHANGED: "Now {status}",
    EMAIL_EVENT_FIX_LINKED: "Fix linked",
    EMAIL_EVENT_ESCALATED: "Escalated (unacknowledged)",
}
REASONS = {
    "owner": "You get this email because you are an owner of this workflow.",
    "backup": "You get this email because you are a backup owner of this workflow and no owner has an email address.",
    "escalation": "You get this email because you are an escalation contact for this workflow.",
    "assignee": "You get this email because the issue is assigned to you.",
    "reporter": "You get this email because you reported this issue.",
}


class EmailChannelError(Exception):
    """The configured channel can't be used (missing, turned off, or its sign-in can't be read)."""


class ChannelEmailBackend(SmtpEmailBackend):
    """Django's SMTP backend, with certificate checks that a channel can turn off for a test server."""

    def __init__(self, *args, verify_tls=True, **kwargs):
        """Remember whether to check the server's certificate."""
        self.verify_tls = verify_tls
        super().__init__(*args, **kwargs)

    @cached_property
    def ssl_context(self):
        """A default TLS context; without certificate checks only when the channel says so."""
        context = ssl.create_default_context()
        if not self.verify_tls:
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
        return context


def safe_error(exc):
    """A short, redacted description of a mail error for the delivery log. Never includes credentials."""
    text = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
    return redaction.redact_text(" ".join(text.split()))[:500]


def _one_line(text, limit=200):
    return " ".join(redaction.redact_text(str(text or "")).split())[:limit]


# --- channels -----------------------------------------------------------------------------------


def current_channel():
    """The channel the Settings page picked, or None for Nautobot's own mail settings.

    Raises EmailChannelError when a named channel doesn't exist or is turned off.
    """
    name = issue_email_channel_name()
    if not name or name == EMAIL_CHANNEL_DEFAULT:
        return None
    channel = IssueEmailChannel.objects.filter(name=name).first()
    if channel is None:
        raise EmailChannelError(f"The email channel “{name}” on the Settings page doesn't exist.")
    if not channel.enabled:
        raise EmailChannelError(f"The email channel “{name}” is turned off.")
    return channel


def channel_credentials(channel):
    """``(username, password)`` from the channel's Secrets Group, or ``(None, None)`` without one."""
    group = channel.secrets_group
    if group is None:
        return None, None
    from nautobot.extras.choices import SecretsGroupAccessTypeChoices, SecretsGroupSecretTypeChoices
    from nautobot.extras.models import SecretsGroupAssociation

    def value(secret_type):
        try:
            return group.get_secret_value(
                access_type=SecretsGroupAccessTypeChoices.TYPE_GENERIC, secret_type=secret_type
            )
        except SecretsGroupAssociation.DoesNotExist:
            return None

    try:
        username = value(SecretsGroupSecretTypeChoices.TYPE_USERNAME)
        password = value(SecretsGroupSecretTypeChoices.TYPE_PASSWORD)
    except Exception as exc:  # noqa: BLE001 - a secrets provider can fail in many ways
        # The message names the group, never a secret value.
        raise EmailChannelError(
            f"Couldn't read the sign-in from Secrets Group “{group.name}”: {safe_error(exc)}"
        ) from exc
    if password and not username:
        raise EmailChannelError(f"Secrets Group “{group.name}” has a Generic Password but no Generic Username.")
    return username, password


def open_connection(channel):
    """A mail connection for ``channel`` (None means Nautobot's EMAIL_* settings). Not opened yet."""
    if channel is None:
        return get_connection(fail_silently=False)
    username, password = channel_credentials(channel)
    return get_connection(
        CHANNEL_BACKEND,
        fail_silently=False,
        host=channel.host,
        port=channel.port,
        username=username or "",
        password=password or "",
        use_tls=channel.security == EMAIL_SECURITY_STARTTLS,
        use_ssl=channel.security == "ssl",
        timeout=max(1, min(int(channel.timeout_seconds or 10), 60)),
        verify_tls=channel.verify_tls,
    )


def from_address(channel):
    """The sender: the channel's address, or Nautobot's DEFAULT_FROM_EMAIL."""
    from django.conf import settings

    if channel is not None:
        return channel.from_address
    return settings.DEFAULT_FROM_EMAIL


def channel_wants(channel, event, issue):
    """False when the channel is limited to other events or to more severe issues."""
    if channel is None:
        return True
    events = [str(item) for item in (channel.events or [])]
    if events and event not in events:
        return False
    if channel.min_severity:
        wanted = SEVERITY_ORDER.get(channel.min_severity, 0)
        return SEVERITY_ORDER.get(issue.severity, 0) >= wanted
    return True


# --- recipients ---------------------------------------------------------------------------------


def _owner_users(workflow, role):
    if workflow is None:
        return []
    rows = list(WorkflowOwnership.objects.filter(workflow=workflow, role=role).select_related("user", "group"))
    # People named directly first, then group members, so the order (and who wins a shared address) is stable.
    users = sorted((row.user for row in rows if row.user_id), key=lambda user: user.get_username())
    for row in sorted((row for row in rows if row.group_id), key=lambda row: row.group.name):
        users.extend(row.group.user_set.order_by("username"))
    return [user for user in users if user.is_active]


def recipients(issue, event, actor=None):
    """``[(user, reason)]`` for an event, without the person who caused it and without repeats.

    Owners hear about new reports, new failures, repeats and regressions; backups only when no
    owner has an email address. The assignee hears about repeats, regressions and being assigned.
    The reporter and the assignee hear about status changes.
    """
    chosen = []
    if event in OWNER_EVENTS:
        owners = _owner_users(issue.workflow, "owner")
        if any(user.email for user in owners):
            chosen.extend((user, "owner") for user in owners)
        else:
            chosen.extend((user, "backup") for user in _owner_users(issue.workflow, "backup"))
            chosen.extend((user, "owner") for user in owners)
    if event == EMAIL_EVENT_ESCALATED:
        escalators = _owner_users(issue.workflow, "escalation")
        if any(user.email for user in escalators):
            chosen.extend((user, "escalation") for user in escalators)
        else:
            owners = _owner_users(issue.workflow, "owner")
            if any(user.email for user in owners):
                chosen.extend((user, "owner") for user in owners)
            else:
                chosen.extend((user, "backup") for user in _owner_users(issue.workflow, "backup"))
                chosen.extend((user, "owner") for user in owners)
            chosen.extend((user, "escalation") for user in escalators)
    if event in (
        EMAIL_EVENT_REPEAT,
        EMAIL_EVENT_REGRESSION,
        EMAIL_EVENT_ASSIGNED,
        EMAIL_EVENT_STATUS_CHANGED,
        EMAIL_EVENT_FIX_LINKED,
        EMAIL_EVENT_ESCALATED,
    ):
        if issue.assignee is not None and issue.assignee.is_active:
            chosen.append((issue.assignee, "assignee"))
    if (
        event in (EMAIL_EVENT_STATUS_CHANGED, EMAIL_EVENT_FIX_LINKED)
        and issue.reporter is not None
        and issue.reporter.is_active
    ):
        chosen.append((issue.reporter, "reporter"))
    actor_id = getattr(actor, "pk", actor)
    seen_users, seen_addresses, result = set(), set(), []
    for user, reason in chosen:
        if user.pk == actor_id or user.pk in seen_users:
            continue
        seen_users.add(user.pk)
        address = (user.email or "").strip().lower()
        if address and address in seen_addresses:
            continue
        if address:
            seen_addresses.add(address)
        result.append((user, reason))
    return result


# --- content ------------------------------------------------------------------------------------


def issue_link(issue):
    """A full link when the Settings page has the site address, otherwise the path."""
    return f"{issue_email_link_base()}{issue.get_absolute_url()}"


def _headline(issue, event, detail, actor):
    who = actor.get_username() if actor is not None else ""
    if event == EMAIL_EVENT_NEW_REPORT:
        kind = issue.get_kind_display().lower()
        return f"{who or 'Someone'} reported a {kind} about this workflow."
    if event == EMAIL_EVENT_NEW_FAILURE:
        return "A run of this workflow failed, and the failure opened a new issue."
    if event == EMAIL_EVENT_REPEAT:
        return f"This failure has now happened {issue.occurrence_count} times."
    if event == EMAIL_EVENT_REGRESSION:
        return "This issue was resolved, and the same failure happened again, so it was reopened as a regression."
    if event == EMAIL_EVENT_ASSIGNED:
        return f"{who} assigned this issue to you." if who else "This issue was assigned to you."
    if event == EMAIL_EVENT_STATUS_CHANGED:
        labels = dict(ISSUE_STATUS_CHOICES)
        old = labels.get(detail.get("old_status"), detail.get("old_status") or "")
        new = issue.get_status_display()
        change = f"from {old} to {new}" if old else f"to {new}"
        return f"{who} changed the status {change}." if who else f"The status changed {change}."
    if event == EMAIL_EVENT_FIX_LINKED:
        rev = detail.get("revision") or issue.fixed_in_revision
        rev_label = f"revision r{rev}" if rev else "a workflow revision"
        source = detail.get("source") or ""
        if source == "git":
            lead = f"Git sync published {rev_label} and linked it as the fix for this issue."
        elif source == "publish":
            lead = (
                f"{who} published {rev_label} and linked it as the fix for this issue."
                if who
                else f"{rev_label.capitalize()} was published and linked as the fix for this issue."
            )
        elif who:
            lead = f"{who} linked {rev_label} as the fix for this issue."
        else:
            lead = f"{rev_label.capitalize()} was linked as the fix for this issue."
        if issue.is_open:
            return f"{lead} The issue stays open until someone verifies the fix and resolves it."
        return lead
    if event == EMAIL_EVENT_ESCALATED:
        hours = detail.get("hours")
        if hours:
            return f"This issue has been unacknowledged for more than {hours} hour(s) and has been escalated."
        return "This issue has been unacknowledged past the configured threshold and has been escalated."
    return ""


def subject_for(issue, event):
    """One line, for example ``[WFI-12] New failure: <title>``."""
    label = SUBJECT_LABELS.get(event, "Update").format(
        count=issue.occurrence_count, status=issue.get_status_display().lower()
    )
    return _one_line(f"[{issue.reference}] {label}: {issue.title}")


def render_email(issue, event, user=None, reason="", *, actor=None, detail=None, full=None):
    """``(subject, text, html)`` for one recipient. Redacted; never log lines or inputs."""
    from .issues import can_view_debug_log

    detail = detail or {}
    full = issue_email_full_detail() if full is None else full
    run = issue.last_run or issue.first_run
    link = issue_link(issue)
    context = {
        "reference": issue.reference,
        "title": _one_line(issue.title),
        "headline": _headline(issue, event, detail, actor),
        "workflow": _one_line(issue.workflow_name or (issue.workflow.name if issue.workflow else "")),
        "kind": issue.get_kind_display(),
        "severity": issue.get_severity_display(),
        "status": issue.get_status_display(),
        "fixed_in_revision": issue.fixed_in_revision,
        "count": issue.occurrence_count,
        "last_seen": issue.last_seen,
        "link": link,
        "full_link": link.startswith(("http://", "https://")),
        "reason": REASONS.get(reason, ""),
        "full": full,
    }
    if full:
        context.update(
            {
                "description": redaction.redact_text(issue.description or "")[:MAX_DESCRIPTION],
                "step": _one_line(issue.step_name, 100),
                "phase": _one_line(issue.phase, 20),
                "revision": issue.revision_number,
                # The exception class comes from the run's log, so only people who may read that log get it.
                "error_type": _one_line(issue.error_type)
                if issue.error_type and user is not None and can_view_debug_log(user, run)
                else "",
            }
        )
    text = render_to_string("nautobot_workflow_engine/email/issue_notification.txt", context)
    html = render_to_string("nautobot_workflow_engine/email/issue_notification.html", context)
    return subject_for(issue, event), text, html


# --- flood control ------------------------------------------------------------------------------


def in_cooldown(issue, event, address, now=None):
    """True when the same email about this issue went to this address within the quiet time."""
    minutes = issue_notify_cooldown_minutes()
    if not minutes or not address:
        return False
    since = (now or timezone.now()) - timedelta(minutes=minutes)
    return IssueDelivery.objects.filter(
        issue=issue, event=event, recipient__iexact=address, result=EMAIL_RESULT_SENT, created__gte=since
    ).exists()


def over_hourly_limit(now=None):
    """True when the feature has already sent its hourly limit of emails (test emails don't count)."""
    cap = issue_max_emails_per_hour()
    if not cap:
        return False
    since = (now or timezone.now()) - timedelta(hours=1)
    sent = IssueDelivery.objects.filter(result=EMAIL_RESULT_SENT, created__gte=since).exclude(event=EMAIL_EVENT_TEST)
    return sent.count() >= cap


# --- sending ------------------------------------------------------------------------------------


def notify(issue, event, *, actor=None, detail=None):
    """Email the people an issue event concerns, once the current transaction commits.

    Does nothing at all while email (or the whole feature) is off. Never raises.
    """
    try:
        if issue is None or event is None or not issue_email_enabled():
            return
        issue_id = issue.pk
        actor_id = getattr(actor, "pk", None) if getattr(actor, "is_authenticated", False) else None
        detail = dict(detail or {})
        transaction.on_commit(lambda: deliver(issue_id, event, actor_id=actor_id, detail=detail))
    except Exception:  # noqa: BLE001 - email must never affect the change that caused it
        logger.exception("Could not queue the %s email for workflow issue %s", event, getattr(issue, "pk", None))


def repeat_event(issue, reopened=False):
    """The event to send after a repeat was counted: a regression reopen, a milestone count, or None."""
    if reopened:
        return EMAIL_EVENT_REGRESSION
    if issue.is_open and issue.occurrence_count in REPEAT_MILESTONES:
        return EMAIL_EVENT_REPEAT
    return None


def _record(issue, event, user, address, channel_name, result, subject="", error=""):
    return IssueDelivery.objects.create(
        issue=issue,
        event=event,
        user=user,
        recipient=(address or "")[:254],
        channel_name=(channel_name or "")[:100],
        result=result,
        subject=(subject or "")[:200],
        error=(error or "")[:500],
    )


def deliver(issue_id, event, *, actor_id=None, detail=None):
    """Send one event's emails now. Returns the IssueDelivery rows written. Never raises."""
    try:
        return _deliver(issue_id, event, actor_id=actor_id, detail=detail or {})
    except Exception:  # noqa: BLE001 - email must never affect the change that caused it
        logger.exception("Could not send the %s email for workflow issue %s", event, issue_id)
        return []


def _deliver(issue_id, event, *, actor_id=None, detail=None):
    from django.contrib.auth import get_user_model

    if not issue_email_enabled():
        return []
    issue = (
        WorkflowIssue.objects.select_related("workflow", "reporter", "assignee", "last_run", "first_run")
        .filter(pk=issue_id)
        .first()
    )
    if issue is None:
        return []
    actor = get_user_model().objects.filter(pk=actor_id).first() if actor_id else None
    people = recipients(issue, event, actor)
    if not people:
        return []
    channel_label = issue_email_channel_name() or EMAIL_CHANNEL_DEFAULT
    subject = subject_for(issue, event)
    rows, outgoing = [], []
    try:
        channel = current_channel()
    except EmailChannelError as exc:
        for user, _reason in people:
            rows.append(
                _record(issue, event, user, user.email, channel_label, EMAIL_RESULT_FAILED, subject, safe_error(exc))
            )
        return rows
    if not channel_wants(channel, event, issue):
        return []
    now = timezone.now()
    for user, reason in people:
        address = (user.email or "").strip()
        if not address:
            rows.append(_record(issue, event, user, "", channel_label, EMAIL_RESULT_NO_ADDRESS, subject))
        elif in_cooldown(issue, event, address, now):
            rows.append(_record(issue, event, user, address, channel_label, EMAIL_RESULT_COOLDOWN, subject))
        elif over_hourly_limit(now):
            rows.append(_record(issue, event, user, address, channel_label, EMAIL_RESULT_CAPPED, subject))
        else:
            _subject, text, html = render_email(issue, event, user, reason, actor=actor, detail=detail)
            message = EmailMultiAlternatives(subject, text, from_address(channel), [address])
            message.attach_alternative(html, "text/html")
            # Recorded as sent now, so the hourly limit counts it while the rest are prepared.
            row = _record(issue, event, user, address, channel_label, EMAIL_RESULT_SENT, subject)
            rows.append(row)
            outgoing.append((row, message))
    if outgoing:
        _send(channel, outgoing)
        for row in rows:
            row.refresh_from_db(fields=["result", "error"])
    return rows


def _send(channel, outgoing):
    """Send prepared messages over one connection; mark each row failed if its message didn't go."""
    try:
        connection = open_connection(channel)
        connection.open()
    except Exception as exc:  # noqa: BLE001 - a bad server, sign-in or secret
        error = safe_error(exc)
        IssueDelivery.objects.filter(pk__in=[row.pk for row, _message in outgoing]).update(
            result=EMAIL_RESULT_FAILED, error=error
        )
        return
    try:
        for row, message in outgoing:
            try:
                connection.send_messages([message])
            except Exception as exc:  # noqa: BLE001 - one bad address mustn't stop the others
                IssueDelivery.objects.filter(pk=row.pk).update(result=EMAIL_RESULT_FAILED, error=safe_error(exc))
    finally:
        try:
            connection.close()
        except Exception:  # noqa: BLE001 - closing a broken connection
            logger.debug("Closing the mail connection failed", exc_info=True)


def test_recipient(data, user):
    """The address a test email goes to: `(address, error)`.

    `data` is the POST data (or API request data). Without a `to` (or `recipient`) field the
    user's own address is used, so older callers keep working. A field that is there but blank or
    not an email address is an error, never a silent fallback.
    """
    key = next((name for name in ("to", "recipient") if hasattr(data, "__contains__") and name in data), None)
    if key is None:
        return user.email, None
    value = data.get(key)
    value = value.strip() if isinstance(value, str) else ""
    if not value:
        return None, "Enter an email address to send the test email to."
    try:
        validate_email(value)
    except ValidationError:
        return None, f"{value[:100]} is not a valid email address."
    return value, None


def send_test(address, *, channel=None, use_setting=False, user=None):
    """Send a test email. Returns ``(ok, message)`` in plain words and records the attempt.

    With ``use_setting`` the channel picked on the Settings page is used (even while email is off,
    so it can be checked first); otherwise ``channel`` (None means Nautobot's mail settings).
    """
    address = (address or "").strip()
    label = channel.name if channel is not None else EMAIL_CHANNEL_DEFAULT
    if use_setting:
        label = issue_email_channel_name() or EMAIL_CHANNEL_DEFAULT
    subject = "Workflow Engine test email"
    if not address:
        _record(None, EMAIL_EVENT_TEST, user, "", label, EMAIL_RESULT_NO_ADDRESS, subject)
        return False, "Your user has no email address. Add one to your profile and try again."
    try:
        if use_setting:
            channel = current_channel()
        connection = open_connection(channel)
        sender = from_address(channel)
        text = render_to_string(
            "nautobot_workflow_engine/email/test.txt",
            {"channel": label, "link_base": issue_email_link_base(), "sender": sender},
        )
        EmailMultiAlternatives(subject, text, sender, [address], connection=connection).send()
    except Exception as exc:  # noqa: BLE001 - report any mail problem in plain words
        error = safe_error(exc)
        _record(None, EMAIL_EVENT_TEST, user, address, label, EMAIL_RESULT_FAILED, subject, error)
        return False, f"The test email to {address} through {label} failed: {error}"
    _record(None, EMAIL_EVENT_TEST, user, address, label, EMAIL_RESULT_SENT, subject)
    return True, f"Sent a test email to {address} through {label}."
