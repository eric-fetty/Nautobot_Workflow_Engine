"""Tables for nautobot_workflow_engine."""

import django_tables2 as tables
from django.utils.html import format_html
from nautobot.apps.tables import BaseTable, TagColumn

from . import freezes as freeze_rules
from .models import (
    EMAIL_EVENT_CHOICES,
    ChangeFreeze,
    IssueDelivery,
    IssueEmailChannel,
    Workflow,
    WorkflowIssue,
    WorkflowRun,
)

# Matches the status badges on the Run history page.
RUN_STATUS_BADGES = {
    "success": ("nwe-badge-success", "mdi-check"),
    "failed": ("bg-danger", "mdi-close"),
    "running": ("nwe-badge-running", "mdi-play"),
    "pending": ("nwe-badge-warning", "mdi-clock"),
    "pending_approval": ("nwe-status-pending-approval", "mdi-account-check"),
    "scheduled": ("nwe-badge-scheduled", "mdi-calendar-clock"),
    "canceled": ("bg-secondary", "mdi-cancel"),
    "partial": ("nwe-badge-warning", "mdi-alert"),
    "blocked": ("nwe-badge-blocked", "mdi-lock-outline"),
}


def run_status_badge(run):
    """Return the coloured status badge HTML for a run."""
    css, icon = RUN_STATUS_BADGES.get(run.status, ("bg-secondary", "mdi-help"))
    return format_html('<span class="badge {}"><i class="mdi {}"></i> {}</span>', css, icon, run.get_status_display())


class WorkflowTable(BaseTable):
    """Table for displaying Workflow objects."""

    pk = tables.CheckBoxColumn()
    name = tables.LinkColumn()
    category = tables.Column()
    description = tables.Column()
    git_status = tables.Column(verbose_name="Git")
    tags = TagColumn(url_name="plugins:nautobot_workflow_engine:workflows_list")

    class Meta(BaseTable.Meta):
        """Meta class for WorkflowTable."""

        model = Workflow
        fields = ("pk", "name", "category", "description", "git_status", "tags")
        default_columns = ("name", "category", "description", "git_status")


class WorkflowRunTable(BaseTable):
    """Workflow runs, as shown in Nautobot's global search results."""

    started = tables.DateTimeColumn(linkify=True, verbose_name="Started", format="M d, Y H:i")
    workflow = tables.Column(accessor="workflow__name", verbose_name="Workflow")
    status = tables.Column(verbose_name="Status")
    requested_by = tables.Column(accessor="requested_by__username", verbose_name="Started by")
    schedule_change_ticket = tables.Column(verbose_name="Change ticket")

    class Meta(BaseTable.Meta):
        """Meta class for WorkflowRunTable."""

        model = WorkflowRun
        fields = ("started", "workflow", "status", "requested_by", "schedule_change_ticket")
        default_columns = fields

    def render_status(self, record):
        """Show the status as the same badge the Run history page uses."""
        return run_status_badge(record)


FREEZE_STATE_PILLS = {
    freeze_rules.STATE_ACTIVE: "bg-danger",
    freeze_rules.STATE_UPCOMING: "nwe-badge-warning",
    freeze_rules.STATE_EXPIRED: "bg-secondary",
    freeze_rules.STATE_DISABLED: "nwe-badge-disabled border border-secondary",
}


def freeze_state_pill(freeze, now=None):
    """The state pill (Active now, Upcoming, Expired, Disabled)."""
    state = freeze_rules.freeze_state(freeze, now)
    icon = "mdi-lock-outline" if state == freeze_rules.STATE_ACTIVE else "mdi-calendar-clock"
    return format_html(
        '<span class="badge {}" data-freeze-state="{}"><i class="mdi {}"></i> {}</span>',
        FREEZE_STATE_PILLS[state],
        state,
        icon,
        freeze_rules.STATE_LABELS[state],
    )


def freeze_scope_summary(freeze):
    """``All workflows`` or ``Categories: A · Tags: B · 2 workflows`` (minus N excluded)."""
    if freeze.applies_to_all:
        parts = ["All workflows"]
    else:
        parts = []
        if freeze.categories:
            parts.append("Categories: " + ", ".join(freeze.categories))
        tags = [tag.name for tag in freeze.match_tags.all()]
        if tags:
            parts.append("Tags: " + ", ".join(tags))
        listed = len(freeze.workflows.all())
        if listed:
            parts.append(f"{listed} workflow{'s' if listed != 1 else ''}")
    excluded = len(freeze.excluded_workflows.all())
    if excluded:
        parts.append(f"minus {excluded} excluded")
    return " \u00b7 ".join(parts) or "Nothing"


class ChangeFreezeTable(BaseTable):
    """Change freezes with their state, schedule, scope and reach."""

    pk = tables.CheckBoxColumn()
    name = tables.LinkColumn()
    state = tables.Column(empty_values=(), orderable=False, verbose_name="State")
    schedule = tables.Column(empty_values=(), orderable=False, verbose_name="Schedule")
    next_start = tables.Column(empty_values=(), orderable=False, verbose_name="Next start")
    scope = tables.Column(empty_values=(), orderable=False, verbose_name="Scope")
    affects = tables.Column(empty_values=(), orderable=False, verbose_name="Affects")
    warning_lead_minutes = tables.Column(verbose_name="Warning (min)")
    enabled = tables.BooleanColumn()

    class Meta(BaseTable.Meta):
        """Meta class for ChangeFreezeTable."""

        model = ChangeFreeze
        fields = (
            "pk",
            "name",
            "state",
            "schedule",
            "next_start",
            "scope",
            "affects",
            "warning_lead_minutes",
            "enabled",
        )
        default_columns = ("pk", "name", "state", "schedule", "next_start", "scope", "affects")

    def render_state(self, record):
        """State pill."""
        return freeze_state_pill(record)

    def render_schedule(self, record):
        """Plain-language schedule."""
        return freeze_rules.describe_schedule(record)

    def render_next_start(self, record):
        """Start of the current or next window, in the freeze's zone."""
        windows = freeze_rules.next_windows(record, count=1) if record.enabled else []
        if not windows:
            return format_html('<span class="text-secondary">\u2014</span>')
        return freeze_rules.format_instant(windows[0].start, record)

    def render_scope(self, record):
        """Scope summary."""
        return freeze_scope_summary(record)

    def render_affects(self, record):
        """How many workflows the freeze covers."""
        count = len(freeze_rules.affected_workflows(record))
        return f"{count} workflow{'s' if count != 1 else ''}"


# Issue badges use the contrast-checked classes in status_badges.css (WCAG AA in both themes).
ISSUE_STATUS_BADGES = {
    "new": ("nwe-badge-warning", "mdi-alert-decagram-outline"),
    "acknowledged": ("nwe-badge-scheduled", "mdi-eye-check-outline"),
    "in_progress": ("nwe-badge-running", "mdi-progress-wrench"),
    "fix_published": ("nwe-badge-success", "mdi-package-variant-closed-check"),
    "resolved": ("nwe-badge-success", "mdi-check"),
    "wont_fix": ("nwe-badge-neutral", "mdi-cancel"),
    "duplicate": ("nwe-badge-neutral", "mdi-content-copy"),
}
ISSUE_SEVERITY_BADGES = {
    "low": "nwe-badge-disabled",
    "medium": "nwe-badge-scheduled",
    "high": "nwe-badge-warning",
    "critical": "nwe-badge-danger",
}


def issue_status_badge(issue):
    """The coloured status badge for an issue."""
    css, icon = ISSUE_STATUS_BADGES.get(issue.status, ("nwe-badge-neutral", "mdi-help"))
    return format_html(
        '<span class="badge {}" data-issue-status="{}"><i class="mdi {}"></i> {}</span>',
        css,
        issue.status,
        icon,
        issue.get_status_display(),
    )


def issue_severity_badge(issue):
    """The severity badge for an issue."""
    return format_html(
        '<span class="badge {}" data-issue-severity="{}">{}</span>',
        ISSUE_SEVERITY_BADGES.get(issue.severity, "nwe-badge-neutral"),
        issue.severity,
        issue.get_severity_display(),
    )


class WorkflowIssueTable(BaseTable):
    """Issues, newest first."""

    pk = tables.CheckBoxColumn()
    number = tables.Column(linkify=True, verbose_name="Issue")
    title = tables.Column(linkify=True)
    status = tables.Column()
    severity = tables.Column()
    kind = tables.Column(verbose_name="Kind")
    workflow_name = tables.Column(verbose_name="Workflow")
    occurrence_count = tables.Column(verbose_name="Count")
    reporter = tables.Column(accessor="reporter__username", verbose_name="Reporter")
    assignee = tables.Column(accessor="assignee__username", verbose_name="Assignee")
    last_updated = tables.DateTimeColumn(verbose_name="Updated", format="M d, Y H:i")
    created = tables.DateTimeColumn(verbose_name="Reported", format="M d, Y H:i")
    assign = tables.TemplateColumn(
        template_name="nautobot_workflow_engine/inc/issue_assign_to_me_cell.html",
        verbose_name="Assign",
        orderable=False,
    )

    class Meta(BaseTable.Meta):
        """Meta class for WorkflowIssueTable."""

        model = WorkflowIssue
        fields = (
            "pk",
            "number",
            "title",
            "status",
            "severity",
            "kind",
            "workflow_name",
            "occurrence_count",
            "reporter",
            "assignee",
            "last_updated",
            "created",
        )
        default_columns = (
            "pk",
            "number",
            "title",
            "status",
            "severity",
            "kind",
            "workflow_name",
            "assignee",
            "last_updated",
            "assign",
        )

    def render_number(self, record):
        """WFI-42."""
        return record.reference

    def render_status(self, record):
        """Status badge."""
        return issue_status_badge(record)

    def render_severity(self, record):
        """Severity badge."""
        return issue_severity_badge(record)


# Delivery results use the same contrast-checked badge classes.
DELIVERY_RESULT_BADGES = {
    "sent": ("nwe-badge-success", "mdi-email-check-outline"),
    "failed": ("nwe-badge-danger", "mdi-email-alert-outline"),
    "cooldown": ("nwe-badge-neutral", "mdi-timer-sand"),
    "capped": ("nwe-badge-warning", "mdi-email-lock-outline"),
    "no_address": ("nwe-badge-neutral", "mdi-email-off-outline"),
}


def delivery_result_badge(delivery):
    """The coloured result badge for one issue email."""
    css, icon = DELIVERY_RESULT_BADGES.get(delivery.result, ("nwe-badge-neutral", "mdi-help"))
    return format_html(
        '<span class="badge {}" data-delivery-result="{}"><i class="mdi {}"></i> {}</span>',
        css,
        delivery.result,
        icon,
        delivery.get_result_display(),
    )


class IssueEmailChannelTable(BaseTable):
    """Email channels."""

    pk = tables.CheckBoxColumn()
    name = tables.Column(linkify=True)
    enabled = tables.BooleanColumn()
    host = tables.Column(verbose_name="SMTP server")
    port = tables.Column()
    security = tables.Column(verbose_name="Encryption")
    from_address = tables.Column(verbose_name="From")
    secrets_group = tables.Column(verbose_name="Sign-in")
    events = tables.Column(verbose_name="Events")

    class Meta(BaseTable.Meta):
        """Meta class for IssueEmailChannelTable."""

        model = IssueEmailChannel
        fields = ("pk", "name", "enabled", "host", "port", "security", "from_address", "secrets_group", "events")
        default_columns = fields

    def render_events(self, record):
        """All, or the chosen events."""
        if not record.events:
            return "All"
        labels = dict(EMAIL_EVENT_CHOICES)
        return ", ".join(labels.get(event, event) for event in record.events)


class IssueDeliveryTable(BaseTable):
    """The issue email log, newest first."""

    created = tables.DateTimeColumn(verbose_name="When", format="M d, Y H:i:s")
    issue = tables.Column(linkify=True, verbose_name="Issue")
    event = tables.Column()
    recipient = tables.Column(verbose_name="To", empty_values=())
    result = tables.Column()
    channel_name = tables.Column(verbose_name="Channel")
    subject = tables.Column()
    error = tables.Column(verbose_name="Error")

    class Meta(BaseTable.Meta):
        """Meta class for IssueDeliveryTable."""

        model = IssueDelivery
        fields = ("created", "issue", "event", "recipient", "result", "channel_name", "subject", "error")
        default_columns = ("created", "issue", "event", "recipient", "result", "channel_name", "error")

    def render_issue(self, record):
        """WFI-42."""
        return record.issue.reference

    def render_result(self, record):
        """Result badge."""
        return delivery_result_badge(record)

    def render_recipient(self, record):
        """The address, or the user who has none."""
        if record.recipient:
            return record.recipient
        return format_html('<span class="text-body-secondary">{} (no address)</span>', record.user or "—")
