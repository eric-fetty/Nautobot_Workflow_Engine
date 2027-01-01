"""Views for the workflow engine plugin."""

import copy
import json
import logging
import uuid
from datetime import timedelta
from datetime import timezone as dt_timezone
from math import ceil, floor
from urllib.parse import urlencode

from django.apps import apps
from django.contrib import messages
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, OuterRef, Q, Subquery
from django.db.models.functions import TruncDay, TruncWeek
from django.http import Http404, HttpResponse, JsonResponse
from django.middleware.csrf import get_token
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views import View
from django.views.generic import TemplateView
from nautobot.apps.views import (
    AdminRequiredMixin,
    GenericView,
    NautobotUIViewSet,
    ObjectPermissionRequiredMixin,
    ObjectView,
)
from nautobot.extras.models import ExternalIntegration, GitRepository
from nautobot.extras.models import Job as JobModel

from . import code_used
from .approvals import (
    approval_stage_summary,
    nautobot_supports_approval_workflows,
    pending_approval_count,
)
from .executors import WEB_RENDER_LIMIT, _get_workflow_queryset, _render, run_workflow
from .filters import WorkflowFilterSet, WorkflowRunFilterSet, content_type_for_label
from .forms import DynamicWorkflowForm, WorkflowBulkEditForm, WorkflowEngineSettingsForm
from .freezes import (
    FreezeBlocked,
    FreezeScopeEscape,
    banner_rows,
    can_override_freeze,
    check_launch,
    check_scope_escape,
    enabled_freezes,
    in_scope,
    stamp_override,
    starting_soon_for,
    window_at,
)
from .issues import report_url
from .launch_ui import create_new_option, launch_context, option_meta, related_for_meta
from .models import (
    GIT_STATUS_CHOICES,
    IssueDelivery,
    IssueEmailChannel,
    Workflow,
    WorkflowHelper,
    WorkflowInput,
    WorkflowRevision,
    WorkflowRun,
)
from .run_inputs import run_input_rows
from .run_log import append_log, can_see_debug_log, current_revision, readable_log
from .run_permissions import can_cancel, can_run
from .run_retention import build_policy, current_policy, ensure_schedule, last_cleanup, preview, preview_text
from .run_steps import TERMINAL_RUN_STATUSES, run_step_panel
from .scheduling import create_approval_gated_immediate_schedule
from .schema.builder_payload import (
    actions_require_repository,
    builder_from_definition,
    definition_from_builder,
    definition_to_yaml,
    empty_builder_payload,
)
from .schema.errors import BuilderValidationError
from .schema.filters import expanded_lookups, split_filter
from .schema.policy import (
    AUTHOR_CODE_MESSAGE,
    builder_policy_errors,
    can_build,
    code_changes,
    content_type_allowed,
    lookup_allowed,
    script_path_allowed,
)
from .schema.presets import builder_presets
from .script_params import script_parameters
from .servicenow import ServiceNowValidationError, get_change_window, integration_name_for_workflow
from .services import (
    STATUS_HELP,
    ServiceError,
    duplicate_workflow,
    git_stale_banner,
    publish,
    status_label,
    update_draft,
)
from .settings_helpers import (
    EMAIL_CHANNEL_DEFAULT,
    SETTING_GROUPS,
    SETTINGS_TAB_SLUGS,
    SETTINGS_TABS,
    apply_git_sync_interval,
    constance_key,
    get_setting,
    issue_email_channel_name,
    issue_email_enabled,
)
from .tables import WorkflowRunTable, WorkflowTable
from .timezones import timezone_choices

logger = logging.getLogger(__name__)

TERMINAL_WORKFLOW_STATUSES = set(TERMINAL_RUN_STATUSES)
# Left out of success-rate denominators: blocked runs never started, and canceled
# runs should not count as successes or failures.
SUCCESS_RATE_EXCLUDED_STATUSES = ("blocked", "canceled")
STATUS_BADGE_MAP = {
    "success": {"label": "Success", "class": "nwe-badge-success", "icon": "mdi-check"},
    "failed": {"label": "Failed", "class": "bg-danger", "icon": "mdi-close"},
    "running": {"label": "Running", "class": "nwe-badge-running", "icon": "mdi-play"},
    "pending": {"label": "Pending", "class": "nwe-badge-warning", "icon": "mdi-clock"},
    "pending_approval": {
        "label": "Pending Approval",
        # Custom class: Nautobot remaps .badge/.text-dark in ways that wash out warning badges.
        "class": "nwe-status-pending-approval",
        "icon": "mdi-account-check",
    },
    "scheduled": {"label": "Scheduled", "class": "nwe-badge-scheduled", "icon": "mdi-calendar-clock"},
    "canceled": {"label": "Canceled", "class": "bg-secondary", "icon": "mdi-cancel"},
    "partial": {"label": "Partial", "class": "nwe-badge-warning", "icon": "mdi-alert"},
    "blocked": {"label": "Blocked by freeze", "class": "nwe-badge-blocked", "icon": "mdi-lock-outline"},
}

TERMINAL_AWX_STATUSES = {"successful", "failed", "error", "canceled"}
RUN_HISTORY_PAGE_SIZE_OPTIONS = (10, 25, 50, 100)
RUN_HISTORY_DEFAULT_PAGE_SIZE = 50
RUN_HISTORY_SESSION_KEY = "nautobot_workflow_engine_run_history_filters"
RUN_HISTORY_PERSISTED_KEYS = ("workflow", "status", "user", "category", "time_range", "start", "end", "per_page")
# Header search (scoped to Run History), global search and "View all" links from object pages;
# carried in the URL, not remembered.
RUN_HISTORY_SEARCH_KEYS = ("q", "referenced_object", "referenced_object_type")


def _format_duration_seconds(total_seconds):
    """Format duration in seconds as compact human-readable text."""
    if total_seconds < 0:
        return "-"
    if total_seconds < 60:
        return f"{total_seconds}s"
    if total_seconds < 3600:
        minutes = total_seconds // 60
        seconds = total_seconds % 60
        return f"{minutes}m {seconds}s"

    hours = total_seconds // 3600
    minutes = (total_seconds % 3600) // 60
    return f"{hours}h {minutes}m"


def _estimate_expected_runtime_seconds(workflow_run):
    """Estimate expected runtime for progress tracking using historical durations."""
    workflow = workflow_run.workflow
    if not workflow:
        return 600

    sample_size = 20
    trim_ratio = 0.10

    recent_terminal_runs = (
        WorkflowRun.objects.filter(workflow=workflow, finished__isnull=False)
        .exclude(status="canceled")
        .exclude(started__isnull=True)
        .order_by("-finished")[:sample_size]
    )

    durations = []
    for run in recent_terminal_runs:
        if run.finished and run.started and run.finished >= run.started:
            durations.append(int((run.finished - run.started).total_seconds()))

    if durations:
        durations.sort()
        trim_count = int(len(durations) * trim_ratio)
        if (2 * trim_count) < len(durations):
            durations = durations[trim_count : len(durations) - trim_count]

        midpoint = len(durations) // 2
        if len(durations) % 2 == 1:
            median_seconds = durations[midpoint]
        else:
            median_seconds = int((durations[midpoint - 1] + durations[midpoint]) / 2)

        return max(60, median_seconds)

    # No usable history yet.
    return 600


def _code_used_view(user, run, with_content):
    """``code_used.view`` plus a link to the Git repository page, for people allowed to open it."""
    record = code_used.view(run.code_used, with_content=with_content)
    repository = (record or {}).get("repository")
    if repository and user is not None and user.has_perm("extras.view_gitrepository"):
        try:
            repository["url"] = reverse("extras:gitrepository", kwargs={"pk": repository["id"]})
        except Exception:  # pylint: disable=broad-except
            logger.debug("No page for Git repository %s", repository.get("id"))
    return record


def _code_used_progress(user, workflow_run, show, code_known):
    """The ``code_used`` and ``code_used_html`` parts of the progress payload."""
    if not show:
        return {"code_used": None, "code_used_html": None}
    summary = _code_used_view(user, workflow_run, with_content=False)
    count = len(summary["files"]) + len(summary["awx_jobs"]) if summary else 0
    html = None
    if str(count) != str(code_known):
        html = render_to_string(
            "nautobot_workflow_engine/inc/run_code_used.html",
            {"code": _code_used_view(user, workflow_run, with_content=True)},
        )
    return {"code_used": summary, "code_used_html": html}


def _serialize_workflow_run_progress(workflow_run, user=None, code_known=None):
    """Serialize a workflow run into a progress payload for polling clients.

    The Debug Log is included only for people who may see it (``run_log.can_see_debug_log``);
    for everyone else ``log`` is null and ``debug_log_visible`` is false. ``code_used`` (the files a run
    loaded, without their contents) follows the same rule. ``code_used_html`` is the Code used card body,
    sent only when the number of files the page already shows (``code_known``) is out of date.
    """
    show_debug_log = can_see_debug_log(user, workflow_run)
    status_badge = STATUS_BADGE_MAP.get(
        workflow_run.status,
        {"label": workflow_run.status.title(), "class": "bg-secondary", "icon": "mdi-help-circle"},
    )

    if workflow_run.finished and workflow_run.started and workflow_run.finished >= workflow_run.started:
        exec_duration_seconds = int((workflow_run.finished - workflow_run.started).total_seconds())
        execution_duration_display = _format_duration_seconds(exec_duration_seconds)
    elif workflow_run.status == "running":
        execution_duration_display = "Still running..."
        exec_duration_seconds = (
            int((timezone.now() - workflow_run.started).total_seconds()) if workflow_run.started else 0
        )
    else:
        execution_duration_display = "-"
        exec_duration_seconds = None

    awx_runs = []
    awx_completed = 0
    for awx_run in workflow_run.awx_runs.all().order_by("id"):
        if awx_run.status in TERMINAL_AWX_STATUSES:
            awx_completed += 1
        awx_runs.append(
            {
                "template_id": awx_run.template_id,
                "job_id": awx_run.job_id,
                "url": awx_run.url,
                "status": awx_run.status,
            }
        )

    steps_panel = run_step_panel(workflow_run)
    expected_runtime_seconds = _estimate_expected_runtime_seconds(workflow_run)
    elapsed_seconds = (
        max(0, int((timezone.now() - workflow_run.started).total_seconds())) if workflow_run.started else 0
    )
    time_progress = min(95, int((elapsed_seconds / expected_runtime_seconds) * 100)) if expected_runtime_seconds else 0

    progress_percent = 0
    progress_text = status_badge["label"]
    if workflow_run.status in TERMINAL_WORKFLOW_STATUSES:
        progress_percent = 100
        progress_text = f"{status_badge['label']}"
    elif workflow_run.status == "scheduled":
        progress_percent = 5
        progress_text = "Scheduled"
    elif workflow_run.status == "pending_approval":
        progress_percent = 5
        progress_text = "Awaiting approval"
    elif workflow_run.status == "pending":
        progress_percent = max(10, min(25, time_progress))
        progress_text = "Queued"
    elif workflow_run.status == "running":
        total_awx = len(awx_runs)
        step_progress = 40
        if total_awx > 0:
            step_progress = int((awx_completed / total_awx) * 100)
            progress_text = (
                f"Running ({awx_completed}/{total_awx} AWX jobs complete) • "
                f"elapsed {_format_duration_seconds(elapsed_seconds)}"
            )
        elif steps_panel["total"]:
            step_progress = int((steps_panel["finished"] / steps_panel["total"]) * 100)
            progress_text = (
                f"Running ({steps_panel['finished']}/{steps_panel['total']} steps finished) • "
                f"elapsed {_format_duration_seconds(elapsed_seconds)}"
            )
        else:
            progress_text = f"Running • elapsed {_format_duration_seconds(elapsed_seconds)}"

        # Blend runtime estimate with step completion for smoother, more realistic progress.
        progress_percent = min(95, max(15, int((0.7 * time_progress) + (0.3 * step_progress))))
    else:
        progress_percent = 15

    return {
        "pk": str(workflow_run.pk),
        "status": workflow_run.status,
        "status_label": status_badge["label"],
        "status_badge": status_badge,
        "started": workflow_run.started.isoformat() if workflow_run.started else None,
        "finished": workflow_run.finished.isoformat() if workflow_run.finished else None,
        "is_terminal": workflow_run.status in TERMINAL_WORKFLOW_STATUSES,
        "execution_duration_seconds": exec_duration_seconds,
        "execution_duration_display": execution_duration_display,
        "progress_percent": progress_percent,
        "progress_text": progress_text,
        "has_post_action_errors": bool(
            isinstance(workflow_run.phase_results, dict)
            and workflow_run.phase_results.get("post", {}).get("any_failed", False)
        ),
        "debug_log_visible": show_debug_log,
        **_code_used_progress(user, workflow_run, show_debug_log, code_known),
        "log": readable_log(workflow_run.log) if show_debug_log else None,
        "user_log": readable_log(workflow_run.user_log),
        "awx_runs": awx_runs,
        "steps_html": render_to_string("nautobot_workflow_engine/inc/run_steps.html", {"panel": steps_panel}),
    }


class WorkflowUIViewSet(NautobotUIViewSet):
    """UIViewSet for Workflow model to enable search functionality."""

    queryset = Workflow.objects.all()
    filterset_class = WorkflowFilterSet
    table_class = WorkflowTable
    # Bulk edit adds or removes tags only. The router already provides the workflow_bulk_edit route.
    bulk_update_form_class = WorkflowBulkEditForm

    def get_queryset(self):
        """Respect the show_disabled setting when listing workflows.

        Bulk edit works on every workflow, including disabled ones, because editors see
        those on the Workflows list. Nautobot still limits it to workflows the user can change.
        """
        if getattr(self, "action", None) == "bulk_update":
            return Workflow.objects.all()
        return _get_workflow_queryset()

    def perform_bulk_update(self, request, **kwargs):
        """Before the Bulk Edit job runs, say which rows it will skip.

        The job itself enforces both rules: rows outside the person's change permission are not
        edited, and a tag removal that would take a workflow out of a change freeze is skipped
        unless they hold Override change freezes (``WorkflowBulkEditForm.post_save``).
        """
        if "_apply" in request.POST and not request.POST.get("_all"):
            _bulk_edit_skip_messages(request)
        return super().perform_bulk_update(request, **kwargs)


def _bulk_edit_skip_messages(request):
    """Messages for the Bulk Edit result: updated, skipped for permission, skipped for a freeze."""
    from nautobot.extras.models import Tag

    pks = [pk for pk in request.POST.getlist("pk") if pk]
    try:
        rows = list(Workflow.objects.filter(pk__in=pks).prefetch_related("tags"))
        removing = set(
            Tag.objects.filter(pk__in=[pk for pk in request.POST.getlist("remove_tags") if pk]).values_list(
                "pk", flat=True
            )
        )
        adding = set(
            Tag.objects.filter(pk__in=[pk for pk in request.POST.getlist("add_tags") if pk]).values_list(
                "pk", flat=True
            )
        )
    except (ValidationError, ValueError):
        return
    editable = {
        row.pk for row in Workflow.objects.filter(pk__in=[row.pk for row in rows]).restrict(request.user, "change")
    }
    frozen = []
    if removing:
        for row in rows:
            if row.pk not in editable:
                continue
            proposed = ({tag.pk for tag in row.tags.all()} | adding) - removing
            try:
                check_scope_escape(row, proposed_tags=proposed, user=request.user)
            except FreezeScopeEscape:
                frozen.append(row)
    no_permission = len(rows) - len(editable)
    updated = len(editable) - len(frozen)
    parts = [f"{updated} workflow{'s' if updated != 1 else ''} will be updated"]
    if no_permission:
        parts.append(f"{no_permission} skipped because you can't edit them")
    if frozen:
        names = ", ".join(row.name for row in frozen[:5]) + (", …" if len(frozen) > 5 else "")
        parts.append(f"{len(frozen)} skipped because removing the tag would take them out of a change freeze ({names})")
    if no_permission or frozen:
        messages.warning(request, "; ".join(parts) + ".")


def _relative_time(moment):
    """Short age for the draft subtitle on the workflows list."""
    if moment is None:
        return ""
    seconds = max(0, int((timezone.now() - moment).total_seconds()))
    if seconds < 45:
        return "just now"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes} min ago"
    hours = minutes // 60
    if hours < 48:
        return "1 hour ago" if hours == 1 else f"{hours} hours ago"
    days = hours // 24
    return "1 day ago" if days == 1 else f"{days} days ago"


def _catalog_stats():
    """Runs, success rate, and time saved for the last 30 days."""
    since = timezone.now() - timedelta(days=30)
    recent = WorkflowRun.objects.filter(started__gte=since)
    total = recent.exclude(status__in=SUCCESS_RATE_EXCLUDED_STATUSES).count()
    success = recent.filter(status="success").count()
    saved_minutes = 0
    for run in recent.filter(status="success").select_related("workflow"):
        manual = run.workflow.manual_duration_minutes or 0
        if not manual or not run.started or not run.finished or run.finished < run.started:
            continue
        form_seconds = 60 if run.form_duration_seconds in (None, "") else int(run.form_duration_seconds)
        automated = ceil((int((run.finished - run.started).total_seconds()) + form_seconds) / 60.0)
        saved_minutes += max(manual - automated, 0)
    return {
        "runs_30d": total,
        "success_rate": round(100 * success / total) if total else None,
        "time_saved_hours": floor(saved_minutes / 60),
    }


def _mark_freeze_lock(user, workflow, active_freezes):
    """Set the lock badge attributes for one row of the Workflows list."""
    tag_ids = {tag.pk for tag in workflow.tags.all()}
    hits = [(freeze, window) for freeze, window in active_freezes if in_scope(freeze, workflow, tag_ids=tag_ids)]
    workflow.freeze_locked = bool(hits)
    workflow.freeze_name = ""
    workflow.freeze_message = ""
    workflow.freeze_can_override = False
    if hits:
        freeze, window = max(hits, key=lambda item: item[1].end)
        workflow.freeze_name = freeze.name
        text = f"Change freeze \u201c{freeze.name}\u201d until {window.end.strftime('%Y-%m-%d %H:%M')} UTC."
        workflow.freeze_message = f"{text} {freeze.message}".strip()
        workflow.freeze_can_override = can_override_freeze(user, workflow)


class WorkflowListView(ObjectPermissionRequiredMixin, TemplateView):
    """One workflows list: Run, Edit, and the Enabled switch."""

    template_name = "nautobot_workflow_engine/workflow_list.html"
    permission_required = "nautobot_workflow_engine.view_workflow"
    raise_exception = True
    queryset = _get_workflow_queryset().order_by("category", "name")  # Only show enabled workflows

    def get_required_permission(self):
        """Return the permission required to list workflows."""
        return self.permission_required

    def get_queryset(self):
        """Get workflows queryset with optional category filtering.

        Editors see unpublished and disabled workflows so they can edit and turn
        them on. Everyone else sees enabled workflows, which is what Run uses.
        """
        user = self.request.user
        if user.has_perm("nautobot_workflow_engine.change_workflow"):
            qs = Workflow.objects.filter(archived=False)
        else:
            qs = _get_workflow_queryset().filter(archived=False)
        qs = qs.select_related("published_revision", "source_repo").order_by("category", "name")
        permitted_ids = [wf.id for wf in qs if self.request.user.has_perm("nautobot_workflow_engine.view_workflow", wf)]
        qs = qs.filter(id__in=permitted_ids)
        # Filter by category if specified
        category = self.request.GET.get("category")
        if category:
            qs = qs.filter(category=category)
        git_status = self.request.GET.get("git_status")
        if git_status:
            qs = qs.filter(git_status=git_status)
        tags = [name for name in self.request.GET.getlist("tags") if name]
        if tags:
            filterset = WorkflowFilterSet({"tags": tags}, queryset=qs)
            # An unknown tag name matches nothing rather than being ignored.
            qs = filterset.qs if filterset.is_valid() else qs.none()
        qs = qs.prefetch_related("tags")
        # The header search, scoped "in: Workflows", submits ?q= here (Nautobot's list-page pattern).
        search = (self.request.GET.get("q") or "").strip()
        if search:
            qs = WorkflowFilterSet({"q": search}, queryset=qs).qs

        latest_workflow_run = WorkflowRun.objects.filter(workflow_id=OuterRef("pk")).order_by("-started", "-id")
        qs = qs.annotate(
            last_run_started=Subquery(latest_workflow_run.values("started")[:1]),
            last_run_requested_by=Subquery(latest_workflow_run.values("requested_by__username")[:1]),
            last_run_status=Subquery(latest_workflow_run.values("status")[:1]),
        )

        return qs

    def get_context_data(self, **kwargs):
        """Add context data including category grouping."""
        context = super().get_context_data(**kwargs)

        workflows = self.get_queryset()
        selected_category = self.request.GET.get("category", "")
        display = self.request.GET.get("display", "list")
        if display not in {"list", "tiles"}:
            display = "list"

        # Check if user can execute workflows
        can_execute = can_run(self.request.user)
        context["can_execute_workflows"] = can_execute
        can_change_workflows = self.request.user.has_perm("nautobot_workflow_engine.change_workflow")
        context["can_change_workflows"] = can_change_workflows
        context["can_add_workflows"] = self.request.user.has_perm("nautobot_workflow_engine.add_workflow")
        context["display"] = display
        context["is_tiles_display"] = display == "tiles"

        context["object_list"] = workflows
        context["workflow_list"] = workflows
        context["workflows"] = workflows

        # Group workflows by category
        workflows_by_category = {}
        for workflow in workflows:
            workflow.can_change = can_change_workflows and self.request.user.has_perm(
                "nautobot_workflow_engine.change_workflow", workflow
            )
            category = workflow.category or "Uncategorized"
            if category not in workflows_by_category:
                workflows_by_category[category] = []
            workflows_by_category[category].append(workflow)

        context["workflows_by_category"] = workflows_by_category
        context["workflow_group_count"] = len(workflows_by_category)

        # Get all available categories for filter dropdown
        all_categories = (
            _get_workflow_queryset()
            .exclude(category="")
            .exclude(category__isnull=True)
            .values_list("category", flat=True)
            .distinct()
            .order_by("category")
        )
        context["categories"] = list(all_categories)
        context["selected_category"] = selected_category
        selected_tags = [name for name in self.request.GET.getlist("tags") if name]
        context["selected_tags"] = selected_tags
        context["selected_tag"] = selected_tags[0] if selected_tags else ""
        context["tag_query"] = urlencode([("tags", name) for name in selected_tags])
        context["tag_choices"] = _tag_choices(self.request.user)
        # Row checkboxes and the Bulk edit button: tags only, the same as other Nautobot objects.
        context["can_bulk_edit"] = can_change_workflows
        context["return_url"] = self.request.get_full_path()
        context["manage"] = False
        drafts = {
            revision.workflow_id: revision
            for revision in WorkflowRevision.objects.filter(
                workflow__in=workflows, state=WorkflowRevision.STATE_DRAFT
            ).select_related("created_by")
        }
        since = timezone.now() - timedelta(days=30)
        workflows = workflows.annotate(runs_30d=Count("runs", filter=Q(runs__started__gte=since)))
        # Change freezes: banner and lock badges show to anyone who can see the workflow.
        freeze_now = timezone.now()
        freezes = enabled_freezes()
        active_freezes = [
            (freeze, window) for freeze in freezes if (window := window_at(freeze, freeze_now)) is not None
        ]
        context["freeze_banner"] = banner_rows(workflows, now=freeze_now, freezes=freezes)
        catalog = []
        counts = {"all": 0, "live": 0, "draft": 0, "new": 0}
        for workflow in workflows:
            text, kind = status_label(workflow, drafts.get(workflow.id))
            workflow.status_label = text
            workflow.status_kind = kind
            workflow.status_help = STATUS_HELP[kind]
            draft = drafts.get(workflow.id)
            workflow.draft_row = draft
            editor = ""
            when = ""
            if draft is not None and kind == "draft":
                editor = getattr(getattr(draft, "created_by", None), "username", "") or "Someone"
                if editor == self.request.user.username:
                    editor = "You"
                when = _relative_time(draft.created)
            workflow.draft_editor = editor
            workflow.draft_when = when
            definition = workflow.raw_definition if isinstance(workflow.raw_definition, dict) else {}
            schedule = definition.get("schedule") if isinstance(definition.get("schedule"), dict) else {}
            snow = schedule.get("servicenow") if isinstance(schedule.get("servicenow"), dict) else {}
            workflow.needs_approval = bool(workflow.approval_required)
            workflow.uses_snow = bool(snow.get("enabled") or snow.get("integration_name"))
            workflow.can_publish = self.request.user.has_perm("nautobot_workflow_engine.publish_workflow", workflow)
            workflow.can_change = can_change_workflows and self.request.user.has_perm(
                "nautobot_workflow_engine.change_workflow", workflow
            )
            workflow.can_delete = self.request.user.has_perm("nautobot_workflow_engine.delete_workflow", workflow)
            _mark_freeze_lock(self.request.user, workflow, active_freezes)
            counts["all"] += 1
            if kind == "new":
                counts["new"] += 1
            else:
                counts["live"] += 1
            if kind == "draft":
                counts["draft"] += 1
            catalog.append(workflow)
        selected_status = self.request.GET.get("status") or "all"
        if selected_status not in {"all", "live", "draft", "new"}:
            selected_status = "all"
        if selected_status == "live":
            catalog = [workflow for workflow in catalog if workflow.status_kind != "new"]
        elif selected_status != "all":
            catalog = [workflow for workflow in catalog if workflow.status_kind == selected_status]
        context["catalog"] = catalog
        context["status_counts"] = counts
        context["selected_status"] = selected_status
        context["search_query"] = (self.request.GET.get("q") or "").strip()
        # Lets Nautobot's header search show the "in: Workflows" scope, as on core list pages.
        context["content_type"] = ContentType.objects.get_for_model(Workflow)
        context["unsynced"] = [
            workflow for workflow in workflows if workflow.git_status in ("not_synced", "git_invalid")
        ]
        context["selected_git_status"] = self.request.GET.get("git_status", "")
        context["git_status_choices"] = GIT_STATUS_CHOICES
        cutoff = timezone.now() - timedelta(minutes=60)
        context["git_attention_count"] = workflows.filter(
            git_status__in=["not_synced", "git_invalid"],
            last_updated__lt=cutoff,
        ).count()

        list_display_params = {}
        tiles_display_params = {"display": "tiles"}
        if selected_category:
            list_display_params["category"] = selected_category
            tiles_display_params["category"] = selected_category
        context["list_display_query"] = urlencode(list_display_params)
        context["tiles_display_query"] = urlencode(tiles_display_params)

        clear_filter_params = {}
        if display == "tiles":
            clear_filter_params["display"] = "tiles"
        context["clear_filter_query"] = urlencode(clear_filter_params)

        all_categories_params = {}
        if display == "tiles":
            all_categories_params["display"] = "tiles"
        context["all_categories_query"] = urlencode(all_categories_params)

        categories_with_query = []
        for category in context["categories"]:
            params = {"category": category}
            if display == "tiles":
                params["display"] = "tiles"
            categories_with_query.append({"name": category, "query": urlencode(params)})
        context["categories_with_query"] = categories_with_query
        context["catalog_stats"] = _catalog_stats()
        context["can_publish_workflows"] = self.request.user.has_perm("nautobot_workflow_engine.publish_workflow")
        context["can_delete_workflows"] = self.request.user.has_perm("nautobot_workflow_engine.delete_workflow")
        if any(item.git_status in ("not_synced", "git_invalid") for item in workflows):
            context["git_indicator"] = "Not synced"
        elif any(item.git_status == "pending" for item in workflows):
            context["git_indicator"] = "Syncing…"
        elif any(item.git_status == "in_sync" for item in workflows):
            context["git_indicator"] = "Synced"
        else:
            context["git_indicator"] = ""

        return context


class WorkflowRunCreateView(ObjectPermissionRequiredMixin, TemplateView):
    """View for launching workflows with dynamic forms."""

    template_name = "nautobot_workflow_engine/workflow_launch.html"
    permission_required = "nautobot_workflow_engine.add_workflowrun"
    raise_exception = True
    queryset = WorkflowRun.objects.all()

    def get_required_permission(self):
        """Return the permission required to launch a workflow."""
        return self.permission_required

    def has_permission(self):
        """Run workflows (``run`` on a workflow) or the older ``add_workflowrun``."""
        return can_run(self.request.user)

    def get_context_data(self, **kwargs):
        """Add workflow and form to context.

        Optionally prefill form fields from a previous WorkflowRun when the
        request includes ?from_run=<pk>. Only prefill when the previous run
        belongs to the same workflow and the person may view that run.
        A missing, invalid, or unreadable run is ignored. Scheduling fields
        are intentionally not prefilled.
        """
        context = super().get_context_data(**kwargs)
        qs = _get_workflow_queryset()
        wf = get_object_or_404(qs, key=kwargs["key"])
        if not can_run(self.request.user, wf):
            raise Http404

        initial = {}
        from_run = self.request.GET.get("from_run")
        prev_run = None
        if from_run:
            try:
                prev_run = WorkflowRun.objects.restrict(self.request.user, "view").get(pk=from_run)
            except (WorkflowRun.DoesNotExist, ValidationError, ValueError):
                # Missing, not visible, or an invalid id: render an empty form.
                prev_run = None
        if prev_run is not None and prev_run.workflow_id == wf.id and prev_run.inputs:
            # Build initial mapping from workflow inputs to the values
            # stored in the previous run. Convert shapes where the form
            # expects specific types (JSON string for list, object id
            # string for object fields, list of strings for multichoice,
            # and string for single-choice fields).
            for wi in wf.inputs.all():
                if wi.key not in prev_run.inputs:
                    continue
                val = prev_run.inputs.get(wi.key)
                if val is None:
                    continue

                if wi.input_type == "list":
                    # List widget stores JSON string
                    initial[wi.key] = val if isinstance(val, str) else json.dumps(val)
                elif wi.input_type == "listdict":
                    # List-of-dicts widget stores JSON string
                    initial[wi.key] = val if isinstance(val, str) else json.dumps(val)
                elif wi.input_type == "boolean":
                    initial[wi.key] = bool(val)
                elif wi.input_type == "object":
                    # Store the object's PK as a string for the field
                    if isinstance(val, dict):
                        initial[wi.key] = str(val.get("id") or val.get("pk") or "")
                    else:
                        initial[wi.key] = str(val)
                elif wi.input_type == "multichoice":
                    # Ensure multichoice initial is a list of strings
                    if isinstance(val, (list, tuple)):
                        initial[wi.key] = [str(x) for x in val]
                    else:
                        initial[wi.key] = [str(val)]
                elif wi.input_type == "choice":
                    # Ensure choice initial is a string matching option values
                    initial[wi.key] = "" if val in (None, "") else str(val)
                else:
                    # Default: cast to string for safety where appropriate
                    initial[wi.key] = val if isinstance(val, (dict, list)) else val

        form = DynamicWorkflowForm(wf, initial=initial)
        context.update(launch_context(self.request, wf, form))
        return context

    def post(self, request, key):
        """Handle workflow launch form submission."""
        qs = _get_workflow_queryset()
        wf = get_object_or_404(qs, key=key)
        form = DynamicWorkflowForm(wf, data=request.POST)
        if form.is_valid():
            # Extract scheduling data
            execution_type = form.cleaned_data.pop("execution_type", "immediate")
            scheduled_datetime = form.cleaned_data.pop("scheduled_datetime", None)
            schedule_source = ""
            schedule_external_system = ""
            schedule_change_ticket = ""
            schedule_external_record_id = ""
            schedule_window_start = None
            schedule_window_end = None
            schedule_last_synced = None
            schedule_sync_error = ""

            if execution_type == "servicenow":
                change_input_key = wf.servicenow_change_input_key
                change_ticket = form.cleaned_data.get(change_input_key) if change_input_key else ""
                integration_name = integration_name_for_workflow(wf)
                try:
                    change_window = get_change_window(
                        change_ticket=change_ticket,
                        workflow=wf,
                        integration_name=integration_name,
                    )
                except ServiceNowValidationError as exc:
                    if change_input_key and change_input_key in form.fields:
                        form.add_error(change_input_key, str(exc))
                    else:
                        form.add_error(None, str(exc))
                    return render(
                        request,
                        "nautobot_workflow_engine/workflow_launch.html",
                        launch_context(request, wf, form),
                    )

                execution_type = "scheduled"
                scheduled_datetime = change_window.window_start
                schedule_source = "servicenow"
                schedule_external_system = integration_name
                schedule_change_ticket = change_window.change_number
                schedule_external_record_id = change_window.sys_id
                schedule_window_start = change_window.window_start
                schedule_window_end = change_window.window_end
                schedule_last_synced = timezone.now()

            elif execution_type == "scheduled":
                schedule_source = "manual"

            # Change freeze: nothing starts or is scheduled during a freeze. A schedule is checked now
            # too, because its pre-actions run now. Override holders must type a reason.
            override_reason = (request.POST.get("freeze_override_reason") or "").strip()
            launch_now = timezone.now()
            check_times = [launch_now] if execution_type != "scheduled" else [launch_now, scheduled_datetime]
            decision = check_launch(wf, request.user, override_reason=override_reason, times=check_times)
            if decision.blocked:
                form.add_error(None, _freeze_refusal(decision, launch_now, execution_type))
                return render(
                    request,
                    "nautobot_workflow_engine/workflow_launch.html",
                    launch_context(request, wf, form),
                )

            # Capture actual form-fill duration from client (in seconds)
            try:
                form_duration_seconds = max(int(request.POST.get("form_duration_seconds", "0") or "0"), 0)
            except ValueError:
                form_duration_seconds = 0

            # Create WorkflowRun with appropriate status
            # For scheduled workflows, start in "running" while pre-actions are prepared asynchronously,
            # then transition to "scheduled" once the future ScheduledJob is created.
            status = "running" if execution_type == "scheduled" else "pending"
            run_scheduled_for = scheduled_datetime if execution_type == "scheduled" else None

            run = WorkflowRun.objects.create(
                workflow=wf,
                requested_by=request.user,
                inputs=form.cleaned_data,
                status=status,
                scheduled_for=run_scheduled_for,
                schedule_source=schedule_source,
                schedule_external_system=schedule_external_system,
                schedule_change_ticket=schedule_change_ticket,
                schedule_external_record_id=schedule_external_record_id,
                schedule_window_start=schedule_window_start,
                schedule_window_end=schedule_window_end,
                schedule_last_synced=schedule_last_synced,
                schedule_sync_error=schedule_sync_error,
                form_duration_seconds=form_duration_seconds,
            )
            if decision.overridden:
                stamp_override(run, decision, request.user)
            _warn_freeze_soon(request, wf, scheduled_datetime if execution_type == "scheduled" else launch_now)

            if execution_type == "immediate":
                if wf.approval_required and nautobot_supports_approval_workflows():
                    # Route through a near-term ScheduledJob so Nautobot's approval pipeline applies.
                    run.scheduled_for = timezone.now()
                    run.status = "pending_approval"
                    append_log(run, "Awaiting Nautobot approval before execution...", tidy=True, level="INFO")
                    run.save(update_fields=["scheduled_for", "status", "log", "log_index"])
                    try:
                        create_approval_gated_immediate_schedule(run)
                    except Exception as exc:  # noqa: BLE001
                        logger.exception("Failed to create approval-gated schedule for run %s", run.pk)
                        run.status = "failed"
                        run.finished = timezone.now()
                        append_log(run, f"Failed to submit for approval: {exc}", tidy=True, level="ERROR")
                        run.save(update_fields=["status", "finished", "log", "log_index"])
                        messages.error(
                            request,
                            f"Unable to submit '{wf.name}' for approval: {exc}",
                        )
                        return redirect("plugins:nautobot_workflow_engine:workflow_run", pk=run.pk)

                    messages.info(
                        request,
                        f"'{wf.name}' was submitted for approval. Approve it under Approvals → Approval Dashboard "
                        "before it will run. Ensure the synced approval definition has at least one stage configured.",
                    )
                    return redirect("plugins:nautobot_workflow_engine:workflow_run", pk=run.pk)

                # Execute immediately using existing execution path
                # Set status to running immediately to avoid race condition with UI polling
                run.status = "running"
                run.save(update_fields=["status"])
                try:
                    run_workflow(wf, request.user, form.cleaned_data, run)
                except FreezeBlocked as exc:
                    messages.error(request, str(exc))
                return redirect("plugins:nautobot_workflow_engine:workflow_run", pk=run.pk)

            elif execution_type == "scheduled":
                from .tasks import prepare_scheduled_workflow_task

                append_log(
                    run,
                    "Preparing scheduled workflow (running pre-actions before final scheduling)...",
                    tidy=True,
                    level="INFO",
                    phase="pre",
                )
                run.save(update_fields=["status", "log", "log_index"])

                prepare_scheduled_workflow_task.delay(run.pk)

                # Redirect immediately so user can watch pre-action progress in the run detail UI.
                if schedule_source == "servicenow":
                    messages.info(
                        request,
                        f"Scheduling requested for '{wf.name}' from ServiceNow change {schedule_change_ticket} "
                        f"at {scheduled_datetime.strftime('%Y-%m-%d %H:%M')} UTC. Pre-actions are now running.",
                    )
                else:
                    messages.info(
                        request,
                        f"Scheduling requested for '{wf.name}' at {scheduled_datetime.strftime('%Y-%m-%d %H:%M')} UTC. "
                        "Pre-actions are now running.",
                    )
                return redirect("plugins:nautobot_workflow_engine:workflow_run", pk=run.pk)

        return render(request, "nautobot_workflow_engine/workflow_launch.html", launch_context(request, wf, form))


def _freeze_refusal(decision, now, execution_type):
    """Why a launch is refused, naming the freeze and what would have run inside it."""
    hit = decision.hits[0]
    if hit.window.contains(now) and execution_type == "scheduled":
        text = (
            f"{decision.message} Scheduling now would run this workflow's pre-actions during the freeze, "
            "so it can't be scheduled until the freeze ends."
        )
    elif hit.window.contains(now):
        text = decision.message
    else:
        text = f"{decision.message} The time you picked is inside it. Pick a time outside the freeze."
    if decision.can_override:
        text = f"{text} You can override it: type a reason in Override reason."
    return text


def _warn_freeze_soon(request, workflow, start):
    """Warn when a run starts within a freeze's warning lead time (it may still be going when the freeze begins)."""
    if start is None:
        return
    for hit in starting_soon_for(workflow, now=start):
        messages.warning(
            request,
            f"Change freeze \u201c{hit.freeze.name}\u201d starts {hit.start.strftime('%Y-%m-%d %H:%M')} UTC, "
            "soon after this run starts. A run still going then keeps running.",
        )


class InputOptionsView(View):
    """Return filtered options for a dependent object field."""

    def _build_enhanced_context(self, workflow, form_data):
        """Build context with both IDs and resolved object properties."""
        context = {"inputs": {}}
        request_user = getattr(self.request, "user", None)
        if request_user is not None and getattr(request_user, "is_authenticated", False):
            from nautobot_workflow_engine.executors import SafeUser

            context["user"] = SafeUser.from_user(request_user)

        for key, value in form_data.items():
            if not value:
                continue

            # Try to resolve object and add its properties
            try:
                wi = workflow.inputs.get(key=key)
                if wi.content_type:
                    model = wi.content_type.model_class()
                    obj = model.objects.restrict(self.request.user, "view").get(pk=value)

                    # Add object with all useful properties
                    context["inputs"][key] = {
                        "id": obj.pk,
                        "name": getattr(obj, "name", str(obj)),
                        "slug": getattr(obj, "slug", None),
                        "description": getattr(obj, "description", None),
                        "__str__": str(obj),  # Default string representation
                    }

                    # Also make the object accessible for template rendering as just the ID (backward compatibility)
                    # This ensures "{{ inputs.tenant }}" still works for ID-based filters
                    context["inputs"][f"{key}_id"] = value
                else:
                    # Non-object field, just use the value
                    context["inputs"][key] = value
            except Exception:
                # Fall back to just the value if resolution fails
                context["inputs"][key] = value

        return context

    def get(self, request, key, child):
        """Get filtered options for a dependent field (object or choice with Jinja)."""
        qs = _get_workflow_queryset().restrict(request.user, "view")
        wf = get_object_or_404(qs, key=key)
        try:
            wi = wf.inputs.get(key=child)
        except WorkflowInput.DoesNotExist:
            raise Http404

        # Handle object fields
        if wi.input_type in ("object", "multiobject") and wi.content_type:
            return self._handle_object_field(request, wf, wi)

        # Handle choice fields with Jinja templates
        if wi.input_type in ("choice", "multichoice") and wi.choices:
            return self._handle_choice_field(request, wf, wi)

        raise Http404

    def _handle_object_field(self, request, wf, wi):
        """Handle object field options with optional REST API search."""
        # Check if this is a server-side search request
        search_term = request.GET.get("search", "").strip()
        use_api_search = bool(search_term)

        if use_api_search:
            return self._handle_api_search(request, wf, wi, search_term)

        # For non-search requests, load first 200 entries using ORM
        return self._handle_orm_query(request, wf, wi, default_limit=200)

    def _handle_api_search(self, request, wf, wi, search_term):
        """Handle object field search using Nautobot REST API with proper authentication."""
        import requests

        try:
            # Get the model info
            app_label = wi.content_type.app_label

            api_endpoint = wi.content_type.model_class()._meta.verbose_name_plural.replace(" ", "-")

            # Build API URL
            api_path = f"/api/{app_label}/{api_endpoint}/"

            # Get the base URL
            base_url = request.build_absolute_uri("/").rstrip("/")
            api_url = f"{base_url}{api_path}"

            # Prepare API parameters
            params = {
                "q": search_term,
                "limit": int(request.GET.get("limit", 50)),
                "offset": int(request.GET.get("offset", 0)),
                "format": "json",
            }
            logger.info(f"Making API request to {api_url} with params: {params}")

            # Prepare headers with authentication
            headers = {
                "Content-Type": "application/json",
                "User-Agent": "Nautobot-Workflow-Engine/1.0",
            }

            # Add authentication headers from the original request
            if hasattr(request, "user") and request.user.is_authenticated:
                # For session-based auth, we need to include session cookies
                session_cookies = request.COOKIES

                # If we have a session cookie, use it
                if "sessionid" in session_cookies:
                    headers["Cookie"] = f"sessionid={session_cookies['sessionid']}"

                # Also add CSRF token if available
                if "csrftoken" in session_cookies:
                    headers["X-CSRFToken"] = session_cookies["csrftoken"]

            # Make the API request
            response = requests.get(api_url, params=params, headers=headers, timeout=120)
            response.raise_for_status()

            api_data = response.json()
            results = api_data.get("results", [])
            id_list = [item["id"] for item in results]
            model = wi.content_type.model_class()
            denied = _options_model_denied(model)
            if denied is not None:
                return denied
            qs = model.objects.restrict(request.user, "view").filter(id__in=id_list)

            # Apply additional filters from wi.filter_query
            context = self._build_enhanced_context(wf, request.GET)
            rendered_filters = {}
            if wi.filter_query:
                try:
                    rendered_filters = _render(
                        wi.filter_query, context, repo=wf.source_repo, max_output=WEB_RENDER_LIMIT
                    )
                except Exception as exc:
                    logger.exception("Error rendering filter query for API search")
                    return _options_error(str(exc))

            # Clean filters and apply
            clean_filters = {k: v for k, v in rendered_filters.items() if v not in (None, "")}
            denied = _options_lookup_denied(model, clean_filters)
            if denied is not None:
                return denied
            qs = _apply_option_filters(qs, clean_filters)

            # Use distinct() to prevent duplicates from JOIN operations (e.g., filtering by related models)
            qs = qs.distinct()

            # Convert API response to our expected format
            data = []

            for obj in qs:
                display_name = (
                    getattr(obj, "display", None)
                    or getattr(obj, "display_name", None)
                    or getattr(obj, "name", None)
                    or getattr(obj, "label", None)
                    or getattr(obj, "prefix", None)
                    or getattr(obj, "address", None)
                    or getattr(obj, "hostname", None)
                    or str(obj)
                )
                data.append({"value": str(obj.pk), "label": display_name, "meta": option_meta(obj)})

            # Count the matching objects before "Create New XXX" is added, as the ORM query does.
            total_count = len(data)

            # Keep "Create New XXX" first, also when the search matched nothing.
            create_new = create_new_option(wi)
            if create_new is not None and int(params["offset"] or 0) == 0:
                data.insert(0, create_new)

            response_data = {
                "options": data,
                "total_count": total_count,
                "has_more": bool(api_data.get("next")),
                "limit": params["limit"],
                "offset": params["offset"],
            }

            logger.info(f"API search returned {len(data)} results")
            return JsonResponse(response_data)

        except requests.RequestException as exc:
            logger.error(f"API request failed: {exc}")
            return _options_error("The search request failed.")
        except Exception as exc:
            logger.error(f"Error in API search: {exc}")
            return _options_error("The search request failed.")

    def _handle_orm_query(self, request, wf, wi, default_limit=50):
        """Handle object field options using direct ORM queries."""
        # Build enhanced context with resolved objects
        context = self._build_enhanced_context(wf, request.GET)

        # Render filter queries with enhanced context
        if wi.filter_query:
            try:
                rendered_filters = _render(wi.filter_query, context, repo=wf.source_repo, max_output=WEB_RENDER_LIMIT)
            except Exception as exc:
                logger.exception("Error rendering filter query for %s", wi.key)
                return _options_error(str(exc))
        else:
            rendered_filters = {}

        # Apply filters to queryset
        model = wi.content_type.model_class()
        denied = _options_model_denied(model)
        if denied is not None:
            return denied
        qs = model.objects.restrict(request.user, "view")
        if rendered_filters:
            # Filter out None values and empty strings
            clean_filters = {k: v for k, v in rendered_filters.items() if v not in (None, "")}
            denied = _options_lookup_denied(model, clean_filters)
            if denied is not None:
                return denied
            qs = _apply_option_filters(qs, clean_filters)

        # Use distinct() to prevent duplicates from JOIN operations (e.g., filtering by related models like devices__isnull)
        qs = qs.distinct()

        # Handle pagination
        limit = int(request.GET.get("limit", default_limit))
        offset = int(request.GET.get("offset", 0))
        total_count = qs.count()

        # Apply pagination
        related = related_for_meta(model)
        if related:
            qs = qs.select_related(*related)
        qs = qs[offset : offset + limit]

        # Use display field for consistency with API search results
        data = []
        for obj in qs:
            # Try to get a good display name, similar to API search logic
            display_name = (
                getattr(obj, "display", None)  # Nautobot's main display field
                or getattr(obj, "display_name", None)  # Alternative display field
                or getattr(obj, "name", None)  # Name field
                or getattr(obj, "label", None)  # Label field
                or getattr(obj, "prefix", None)  # For prefix objects
                or getattr(obj, "address", None)  # For IP address objects
                or getattr(obj, "hostname", None)  # For device objects
                or str(obj)  # Fallback to string representation
            )
            data.append({"value": str(obj.pk), "label": display_name, "meta": option_meta(obj)})

        # Check if we're supposed to prepend a "Create New XXX" to the dropdown
        create_new = create_new_option(wi)
        if create_new is not None:
            data.insert(0, create_new)

        response_data = {
            "options": data,
            "total_count": total_count,
            "has_more": offset + limit < total_count,
            "limit": limit,
            "offset": offset,
        }

        return JsonResponse(response_data)

    def _handle_choice_field(self, request, wf, wi):
        """Handle choice field options with Jinja templating."""
        # Build enhanced context with resolved objects
        context = self._build_enhanced_context(wf, request.GET)

        try:
            import json

            # Handle choices - could be a string (JSON) or already parsed list
            choices_value = wi.choices

            # If choices is a string, try to render it as Jinja template first
            if isinstance(choices_value, str):
                rendered_choices_str = _render(choices_value, context, repo=wf.source_repo, max_output=WEB_RENDER_LIMIT)

                # Try to parse as JSON
                try:
                    rendered_choices = json.loads(rendered_choices_str)
                except json.JSONDecodeError as exc:
                    logger.error(f"Failed to parse choices as JSON for {wi.key}: {exc}")
                    return _options_error("Choices did not render as a list.")
            else:
                # Choices is already a list/object, render it directly
                rendered_choices = _render(choices_value, context, repo=wf.source_repo, max_output=WEB_RENDER_LIMIT)

            # Convert to options format
            if isinstance(rendered_choices, list):
                data = []
                for choice in rendered_choices:
                    if isinstance(choice, dict):
                        # Choice is a dict with value/label
                        data.append(
                            {"value": choice.get("value", ""), "label": choice.get("label", choice.get("value", ""))}
                        )
                    else:
                        # Choice is a simple value
                        data.append({"value": str(choice), "label": str(choice)})
            else:
                logger.error(f"Rendered choices is not a list for {wi.key}: {rendered_choices}")
                return _options_error("Choices did not render as a list.")

            return JsonResponse({"options": data})

        except Exception as exc:
            logger.exception("Error rendering choices for %s", wi.key)
            return _options_error(str(exc))


def _run_log_context(user, run):
    """The logs, revision and definition snapshot for the run page, gated like the progress JSON."""
    show_debug_log = can_see_debug_log(user, run)
    current = current_revision(run.workflow)
    context = {
        "show_debug_log": show_debug_log,
        "user_log_text": readable_log(run.user_log),
        "debug_log_text": readable_log(run.log) if show_debug_log else "",
        "run_revision_number": run.revision_number,
        "current_revision_number": current.number if current is not None else None,
        "definition_snapshot_yaml": "",
        "code_used": None,
        "code_used_count": 0,
    }
    if show_debug_log and run.definition_snapshot:
        # Pattern-based redaction on the YAML text: key-name rules would hide the workflow's own "key".
        context["definition_snapshot_yaml"] = readable_log(definition_to_yaml(run.definition_snapshot))
    if show_debug_log:
        record = _code_used_view(user, run, with_content=True)
        context["code_used"] = record
        context["code_used_count"] = len(record["files"]) + len(record["awx_jobs"]) if record else 0
    return context


class WorkflowRunDetailView(ObjectView):
    """Detail view for individual workflow runs."""

    queryset = WorkflowRun.objects.select_related("workflow", "requested_by")
    template_name = "nautobot_workflow_engine/workflow_run.html"

    def get_extra_context(self, request, instance):
        """Add workflow availability context."""
        context = super().get_extra_context(request, instance)
        # Show workflow info in run view even if workflow is now disabled
        context["workflow_available"] = instance.workflow.enabled if instance.workflow else False
        context["can_cancel_run"] = can_cancel(request.user, instance)
        context["input_rows"] = run_input_rows(instance, request.user)
        context["steps_panel"] = run_step_panel(instance)
        context["report_problem_url"] = report_url(request.user, run=instance)
        context.update(_run_log_context(request.user, instance))
        context["status_badge"] = STATUS_BADGE_MAP.get(
            instance.status,
            {"label": instance.status.title(), "class": "bg-secondary", "icon": "mdi-help-circle"},
        )
        return context


class WorkflowRunCancelView(View):
    """Cancel a scheduled workflow run before execution starts."""

    def post(self, request, pk):
        """Cancel only scheduled runs and mark them as canceled."""
        workflow_run = get_object_or_404(WorkflowRun.objects.select_related("workflow", "scheduled_job"), pk=pk)

        # Keep behavior consistent with other run views: hide inaccessible objects.
        if not request.user.has_perm("nautobot_workflow_engine.view_workflowrun", workflow_run):
            raise Http404

        if not can_cancel(request.user, workflow_run):
            messages.error(request, "You do not have permission to cancel this workflow run.")
            return redirect("plugins:nautobot_workflow_engine:workflow_run", pk=workflow_run.pk)

        scheduled_job = None
        with transaction.atomic():
            # Lock only the WorkflowRun row itself. Avoid joining nullable relations
            # with FOR UPDATE, which PostgreSQL rejects on outer-joined nullable sides.
            locked_run = WorkflowRun.objects.select_for_update().get(pk=workflow_run.pk)

            if locked_run.status == "canceled":
                messages.info(request, "This workflow run is already canceled.")
                return redirect("plugins:nautobot_workflow_engine:workflow_run", pk=locked_run.pk)

            if locked_run.status not in ("scheduled", "pending_approval"):
                messages.info(request, "Only scheduled or pending-approval workflow runs can be canceled.")
                return redirect("plugins:nautobot_workflow_engine:workflow_run", pk=locked_run.pk)

            scheduled_job = locked_run.scheduled_job
            canceled_at = timezone.now()
            canceled_msg = (
                f"Workflow run canceled by {request.user.username} on {canceled_at.strftime('%Y-%m-%d %H:%M:%S %Z')} "
                "before execution."
            )

            locked_run.status = "canceled"
            locked_run.finished = canceled_at
            locked_run.scheduled_for = None
            locked_run.scheduled_job = None
            append_log(locked_run, canceled_msg, user=True, tidy=True, level="WARNING")
            locked_run.save(
                update_fields=["status", "finished", "scheduled_for", "scheduled_job", "log", "log_index", "user_log"]
            )

        if scheduled_job:
            try:
                scheduled_job.enabled = False
                scheduled_job.save(update_fields=["enabled"])
            except Exception as exc:
                logger.warning("Unable to disable scheduled job %s for run %s: %s", scheduled_job.pk, pk, exc)

            try:
                scheduled_job.delete()
            except Exception as exc:
                logger.warning("Unable to delete scheduled job %s for run %s: %s", scheduled_job.pk, pk, exc)

        messages.success(request, "Scheduled workflow run canceled.")
        return redirect("plugins:nautobot_workflow_engine:workflow_run", pk=pk)


class WorkflowRunProgressView(View):
    """Return live progress data for a workflow run detail page."""

    def get(self, request, pk):
        """Return JSON payload for partial run-detail updates."""
        workflow_run = get_object_or_404(
            WorkflowRun.objects.select_related("workflow", "requested_by").prefetch_related("awx_runs"),
            pk=pk,
        )

        if not request.user.has_perm("nautobot_workflow_engine.view_workflowrun", workflow_run):
            raise Http404

        return JsonResponse(_serialize_workflow_run_progress(workflow_run, request.user, request.GET.get("code_n")))


def _referenced_object_label(user, object_id, type_label):
    """Return a friendly name for the object a run-history filter is narrowed to.

    Uses the object's current name when the person may view it, otherwise the name recorded
    on one of the runs they may view, otherwise a neutral phrase.
    """
    if not object_id:
        return ""
    from .models import WorkflowRunObjectReference

    try:
        object_uuid = uuid.UUID(str(object_id))
    except (TypeError, ValueError):
        return "the selected object"
    content_type = content_type_for_label(type_label) if type_label else None
    model = content_type.model_class() if content_type else None
    if model is not None:
        manager = model._default_manager
        objects = manager.restrict(user, "view") if hasattr(manager, "restrict") else manager.none()
        obj = objects.filter(pk=object_uuid).first()
        if obj is not None:
            return f"{model._meta.verbose_name} {obj}"
    refs = WorkflowRunObjectReference.objects.filter(
        object_id=object_uuid,
        workflow_run__in=WorkflowRun.objects.restrict(user, "view"),
    ).exclude(object_display="")
    if content_type is not None:
        refs = refs.filter(content_type=content_type)
    ref = refs.first()
    return ref.object_display if ref else "the selected object"


class WorkflowRunListView(TemplateView):
    """List workflow execution history with filtering and pagination."""

    template_name = "nautobot_workflow_engine/workflow_run_list.html"
    # Nautobot's global search reads these three from the list view registered for the model.
    queryset = WorkflowRun.objects.select_related("workflow", "requested_by")
    filterset = WorkflowRunFilterSet
    table = WorkflowRunTable

    def _search_params(self):
        """Return the one-off search parameters (not remembered between visits)."""
        params = {}
        for key in RUN_HISTORY_SEARCH_KEYS:
            value = (self.request.GET.get(key) or "").strip()
            if value:
                params[key] = value
        return params

    def _get_filter_state(self):
        """Return persisted filter/page-size state, updated from current query parameters."""
        cache_attr = "_workflow_run_history_filter_state"
        cached = getattr(self.request, cache_attr, None)
        if cached is not None:
            return cached

        session_state = self.request.session.get(RUN_HISTORY_SESSION_KEY, {}).copy()
        if not isinstance(session_state, dict):
            session_state = {}

        changed = False
        if self.request.GET.get("reset") in {"1", "true", "yes"}:
            session_state = {}
            changed = True
        elif self._search_params() and not any(
            key in self.request.GET for key in RUN_HISTORY_PERSISTED_KEYS if key != "per_page"
        ):
            # Arriving from global search or an object's "View all" link: start from a clean
            # slate so remembered filters don't hide matches the link promised.
            if any(session_state.get(key) for key in RUN_HISTORY_PERSISTED_KEYS if key != "per_page"):
                session_state = {key: value for key, value in session_state.items() if key == "per_page"}
                changed = True

        for key in RUN_HISTORY_PERSISTED_KEYS:
            if key in self.request.GET:
                session_state[key] = self.request.GET.get(key, "")
                changed = True

        # A preset range (or "Any time") replaces a remembered custom start/end window.
        if (
            "time_range" in self.request.GET
            and self.request.GET.get("time_range") != "custom"
            and "start" not in self.request.GET
            and (session_state.get("start") or session_state.get("end"))
        ):
            session_state["start"] = ""
            session_state["end"] = ""
            changed = True

        if changed:
            self.request.session[RUN_HISTORY_SESSION_KEY] = session_state
            self.request.session.modified = True

        setattr(self.request, cache_attr, session_state)
        return session_state

    def _get_filter_value(self, key, default=""):
        """Return effective filter value from current request/session state."""
        state = self._get_filter_state()
        return state.get(key, default)

    def _get_per_page(self):
        """Validate and return page size requested by the user."""
        raw_per_page = self._get_filter_value("per_page", str(RUN_HISTORY_DEFAULT_PAGE_SIZE))
        try:
            per_page = int(raw_per_page)
        except (TypeError, ValueError):
            return RUN_HISTORY_DEFAULT_PAGE_SIZE

        return per_page if per_page in RUN_HISTORY_PAGE_SIZE_OPTIONS else RUN_HISTORY_DEFAULT_PAGE_SIZE

    def get_queryset(self):
        """Get workflow runs queryset with filtering."""
        qs = self.queryset.restrict(self.request.user, "view").order_by("-started")
        search = self._search_params()
        if search:
            qs = WorkflowRunFilterSet(search, queryset=qs).qs
        # Filter by workflow if specified
        workflow_key = self._get_filter_value("workflow", "")
        if workflow_key:
            qs = qs.filter(workflow__key=workflow_key)

        # Filter by status if specified
        status = self._get_filter_value("status", "")
        if status:
            qs = qs.filter(status=status)

        # Filter by user if specified
        user = self._get_filter_value("user", "")
        if user:
            qs = qs.filter(requested_by__username=user)

        # Optional category filter
        category = self._get_filter_value("category", "")
        if category:
            if category == "__uncategorized__":
                qs = qs.filter(Q(workflow__category__isnull=True) | Q(workflow__category=""))
            else:
                qs = qs.filter(workflow__category=category)

        # Optional time range filter
        time_range = self._get_filter_value("time_range", "")
        start = self._get_filter_value("start", "")
        end = self._get_filter_value("end", "")
        now = timezone.now()
        start_dt = None
        end_dt = None
        if start and end:
            sdt = parse_datetime(start)
            edt = parse_datetime(end)
            if sdt and edt:
                start_dt = sdt if sdt.tzinfo else timezone.make_aware(sdt, dt_timezone.utc)
                end_dt = edt if edt.tzinfo else timezone.make_aware(edt, dt_timezone.utc)
        if not start_dt or not end_dt:
            if time_range:
                days = 0
                if time_range == "7d":
                    days = 7
                elif time_range == "30d":
                    days = 30
                elif time_range == "90d":
                    days = 90
                elif time_range == "365d":
                    days = 365
                if days:
                    start_dt = now - timedelta(days=days)
                    end_dt = now
        if start_dt and end_dt:
            qs = qs.filter(started__gte=start_dt, started__lte=end_dt)

        return qs

    def get_context_data(self, **kwargs):
        """Add context data for the template."""
        context = super().get_context_data(**kwargs)

        # Add queryset with pagination
        queryset = self.get_queryset()
        total_runs = queryset.count()

        per_page = self._get_per_page()
        paginator = Paginator(queryset, per_page)
        page_obj = paginator.get_page(self.request.GET.get("page"))

        context["object_list"] = page_obj.object_list
        context["workflow_runs"] = page_obj.object_list
        context["show_scheduled_for_column"] = queryset.filter(scheduled_for__isnull=False).exists()
        context["page_obj"] = page_obj
        context["paginator"] = paginator
        context["is_paginated"] = page_obj.has_other_pages()
        context["per_page"] = per_page
        context["per_page_options"] = RUN_HISTORY_PAGE_SIZE_OPTIONS
        context["total_runs"] = total_runs

        query_params = {
            "per_page": str(per_page),
            "workflow": self._get_filter_value("workflow", ""),
            "status": self._get_filter_value("status", ""),
            "user": self._get_filter_value("user", ""),
            "category": self._get_filter_value("category", ""),
            "time_range": self._get_filter_value("time_range", ""),
            "start": self._get_filter_value("start", ""),
            "end": self._get_filter_value("end", ""),
        }
        search = self._search_params()
        query_params.update(search)
        context["querystring_without_page"] = urlencode({k: v for k, v in query_params.items() if v not in (None, "")})
        context["search_query"] = search.get("q", "")
        # Core's header search shows the "in: <nav item>" scope when a list page provides its
        # content type, and then submits ?q= to this list, just like Devices.
        context["content_type"] = ContentType.objects.get_for_model(WorkflowRun)
        context["referenced_object_param"] = search.get("referenced_object", "")
        context["referenced_object_type_param"] = search.get("referenced_object_type", "")
        context["referenced_object_label"] = _referenced_object_label(
            self.request.user, search.get("referenced_object"), search.get("referenced_object_type")
        )

        # Add filter options
        context["workflows"] = _get_workflow_queryset().order_by("name")
        context["status_choices"] = WorkflowRun.STATUS_CHOICES

        # Get users who have executed workflows
        context["users"] = (
            WorkflowRun.objects.select_related("requested_by")
            .values("requested_by__username", "requested_by__pk")
            .distinct()
            .order_by("requested_by__username")
        )

        context["selected_workflow"] = self._get_filter_value("workflow", "")
        context["selected_status"] = self._get_filter_value("status", "")
        context["selected_user"] = self._get_filter_value("user", "")
        context["selected_category"] = self._get_filter_value("category", "")
        context["selected_time_range"] = self._get_filter_value("time_range", "")
        context["selected_start"] = self._get_filter_value("start", "")
        context["selected_end"] = self._get_filter_value("end", "")

        context["categories"] = _category_choices(self.request.user)
        context.update(self._filter_links(context, query_params))

        return context

    def _history_url(self, params):
        """Run History URL for these parameters (empty values are kept so they clear a remembered filter)."""
        base = reverse("plugins:nautobot_workflow_engine:workflow_run_list")
        query = urlencode(params)
        return f"{base}?{query}" if query else base

    def _filter_links(self, context, query_params):
        """Status shortcuts, active-filter chips and the hidden fields the filter forms carry."""
        current = {k: v for k, v in query_params.items() if v not in (None, "")}
        search_keys = ("q", "referenced_object", "referenced_object_type")

        def with_changes(**changes):
            params = dict(current)
            for key, value in changes.items():
                if value in (None, ""):
                    # Send the key empty so the remembered value is cleared too.
                    params[key] = ""
                else:
                    params[key] = value
            params.pop("page", None)
            return self._history_url(params)

        # Status shortcuts keep every other filter.
        selected_status = current.get("status", "")
        chips = []
        for value, label in (("", "All"), ("failed", "Failed"), ("running", "Running"), ("pending", "Pending")):
            chips.append(
                {
                    "label": label,
                    "url": with_changes(status=value),
                    "active": selected_status == value,
                    "count": None,
                }
            )

        workflow_names = {wf.key: wf.name for wf in context["workflows"]}
        status_labels = dict(WorkflowRun.STATUS_CHOICES)
        range_labels = {
            "7d": "Last 7 days",
            "30d": "Last 30 days",
            "90d": "Last 90 days",
            "365d": "Last 365 days",
        }
        active = []

        def add(key, label, value, **clear):
            active.append({"key": key, "label": label, "value": value, "remove_url": with_changes(**clear)})

        if current.get("workflow"):
            key = current["workflow"]
            add("workflow", "Workflow", workflow_names.get(key, key), workflow="")
        if selected_status:
            add("status", "Status", status_labels.get(selected_status, selected_status.title()), status="")
        if current.get("user"):
            add("user", "User", current["user"], user="")
        if current.get("category"):
            cat = current["category"]
            add("category", "Category", "Uncategorized" if cat == "__uncategorized__" else cat, category="")
        time_range = current.get("time_range", "")
        start = current.get("start", "")
        end = current.get("end", "")
        if start and end:
            add(
                "time_range",
                "Time range",
                f"{start[:16].replace('T', ' ')} to {end[:16].replace('T', ' ')} UTC",
                time_range="",
                start="",
                end="",
            )
        elif time_range:
            add("time_range", "Time range", range_labels.get(time_range, time_range), time_range="", start="", end="")
        if current.get("q"):
            add("q", "Search", current["q"], q="")

        carried = {k: current[k] for k in search_keys if k in current}
        if time_range == "custom" or (start and end):
            if start:
                carried["start"] = start
            if end:
                carried["end"] = end
        pager = {k: v for k, v in current.items() if k != "per_page"}
        return {
            "status_chips": chips,
            "active_filters": active,
            "carried_params": carried,
            "pager_params": pager,
        }


class WorkflowReportView(TemplateView):
    """Dashboard view showing workflow execution statistics and recent runs."""

    template_name = "nautobot_workflow_engine/workflow_report.html"

    def get_context_data(self, **kwargs):
        """Add reporting data to context."""
        context = super().get_context_data(**kwargs)

        # Parse filters from GET
        selected_category = self.request.GET.get("category", "")
        selected_status = self.request.GET.get("status", "")
        selected_user = self.request.GET.get("user", "")
        selected_time_range = self.request.GET.get("time_range", "30d")
        selected_start = self.request.GET.get("start", "")
        selected_end = self.request.GET.get("end", "")

        # Compute time window
        now = timezone.now()
        start_dt = None
        end_dt = None
        if selected_start and selected_end:
            sdt = parse_datetime(selected_start)
            edt = parse_datetime(selected_end)
            if sdt and edt:
                start_dt = sdt if sdt.tzinfo else timezone.make_aware(sdt, dt_timezone.utc)
                end_dt = edt if edt.tzinfo else timezone.make_aware(edt, dt_timezone.utc)
        if not start_dt or not end_dt:
            # Fallback to presets
            days = 30
            if selected_time_range == "7d":
                days = 7
            elif selected_time_range == "90d":
                days = 90
            elif selected_time_range == "365d":
                days = 365
            start_dt = now - timedelta(days=days)
            end_dt = now

        # Build base queryset with permissions and filters
        base_qs = WorkflowRun.objects.select_related("workflow", "requested_by").filter(
            started__gte=start_dt, started__lte=end_dt
        )
        permitted_run_ids = [
            wf.id for wf in base_qs if self.request.user.has_perm("nautobot_workflow_engine.view_workflowrun", wf)
        ]
        base_qs = base_qs.filter(id__in=permitted_run_ids)

        # Apply category filter
        if selected_category:
            if selected_category == "__uncategorized__":
                base_qs = base_qs.filter(Q(workflow__category__isnull=True) | Q(workflow__category=""))
            else:
                base_qs = base_qs.filter(workflow__category=selected_category)

        # Apply status filter
        if selected_status:
            base_qs = base_qs.filter(status=selected_status)

        # Apply user filter (handle UUID or integer PKs; avoid casting)
        if selected_user:
            # Compare PK as string to support UUID-based User IDs
            base_qs = base_qs.filter(requested_by__pk=str(selected_user))

        # Status summary (filtered scope)
        status_summary = base_qs.values("status").annotate(count=Count("id")).order_by("status")
        context["status_summary"] = status_summary
        # Change freeze banner, for anyone who can see an affected workflow.
        context["freeze_banner"] = banner_rows(
            Workflow.objects.filter(archived=False).restrict(self.request.user, "view").prefetch_related("tags")
        )

        # Workflow popularity (filtered scope)
        workflow_summary = (
            base_qs.values("workflow__name", "workflow__key").annotate(count=Count("id")).order_by("-count")[:10]
        )
        context["workflow_summary"] = list(workflow_summary)

        # Category usage summary
        category_summary = base_qs.values("workflow__category").annotate(count=Count("id")).order_by("-count")
        context["category_summary"] = category_summary

        # Top users summary
        user_summary = (
            base_qs.values("requested_by__username", "requested_by__pk")
            .annotate(count=Count("id"))
            .order_by("-count")[:10]
        )
        context["user_summary"] = user_summary

        # Success rate by workflow within filtered scope
        workflows_with_stats = []
        for workflow in _get_workflow_queryset():
            wf_runs = base_qs.filter(workflow=workflow)
            total_runs = wf_runs.exclude(status__in=SUCCESS_RATE_EXCLUDED_STATUSES).count()
            successful_runs = wf_runs.filter(status="success").count()
            success_rate = (successful_runs / total_runs * 100.0) if total_runs else 0.0
            workflows_with_stats.append(
                {
                    "workflow": workflow,
                    "total_runs": total_runs,
                    "successful_runs": successful_runs,
                    "success_rate": success_rate,
                }
            )
        workflows_with_stats.sort(key=lambda x: x["total_runs"], reverse=True)
        context["workflows_with_stats"] = workflows_with_stats[:10]

        # Time savings calculation (filtered scope)
        time_savings_data = self._calculate_time_savings(base_qs.filter(status="success"))
        context["time_savings"] = time_savings_data

        # Monthly time savings (last 12 months; keep existing behavior)
        context["monthly_time_savings"] = self._calculate_monthly_time_savings()

        # Success vs failure by category breakdown
        success_by_category_raw = base_qs.values("workflow__category", "status").annotate(count=Count("id"))
        success_by_category = {}
        for row in success_by_category_raw:
            cat = row["workflow__category"] or "Uncategorized"
            success_by_category.setdefault(
                cat,
                {
                    "success": 0,
                    "failed": 0,
                    "running": 0,
                    "pending": 0,
                    "scheduled": 0,
                    "canceled": 0,
                    "partial": 0,
                    "blocked": 0,
                },
            )
            success_by_category[cat][row["status"]] = row["count"]
        success_by_category_list = []
        for cat, counts in success_by_category.items():
            total = sum(count for status, count in counts.items() if status not in SUCCESS_RATE_EXCLUDED_STATUSES)
            success_rate = (counts.get("success", 0) / total * 100.0) if total else 0.0
            success_by_category_list.append(
                {"category": cat, "counts": counts, "total": total, "success_rate": success_rate}
            )
        success_by_category_list.sort(key=lambda x: x["total"], reverse=True)
        context["success_by_category"] = success_by_category_list

        # Usage over time buckets (daily if <=90 days, else weekly)
        window_days = max((end_dt - start_dt).days, 1)
        if window_days > 90:
            time_buckets = (
                base_qs.annotate(bucket=TruncWeek("started"))
                .values("bucket")
                .annotate(count=Count("id"))
                .order_by("bucket")
            )
        else:
            time_buckets = (
                base_qs.annotate(bucket=TruncDay("started"))
                .values("bucket")
                .annotate(count=Count("id"))
                .order_by("bucket")
            )
        usage_over_time = [
            {"label": b["bucket"].strftime("%Y-%m-%d"), "count": b["count"]} for b in time_buckets if b.get("bucket")
        ]
        context["usage_over_time"] = usage_over_time

        # Filter options for template controls
        all_categories = (
            _get_workflow_queryset()
            .exclude(category="")
            .exclude(category__isnull=True)
            .values_list("category", flat=True)
            .distinct()
            .order_by("category")
        )
        context["categories"] = list(all_categories)
        context["status_choices"] = WorkflowRun.STATUS_CHOICES
        context["users"] = (
            WorkflowRun.objects.select_related("requested_by")
            .values("requested_by__username", "requested_by__pk")
            .distinct()
            .order_by("requested_by__username")
        )

        # Selected values for form persistence
        context["selected_category"] = selected_category
        context["selected_status"] = selected_status
        context["selected_user"] = selected_user
        context["selected_time_range"] = selected_time_range
        context["selected_start"] = selected_start
        context["selected_end"] = selected_end

        # Human-readable window label for templates
        if selected_start and selected_end and start_dt and end_dt and selected_time_range == "custom":
            context["window_label"] = f"{start_dt.strftime('%Y-%m-%d')} to {end_dt.strftime('%Y-%m-%d')}"
        else:
            range_map = {
                "7d": "Last 7 Days",
                "30d": "Last 30 Days",
                "90d": "Last 90 Days",
                "365d": "Last 365 Days",
            }
            context["window_label"] = range_map.get(selected_time_range, "Selected Period")

        summary = self._dashboard_summary(
            base_qs,
            status_summary,
            time_savings_data,
            {
                "category": selected_category,
                "user_pk": selected_user,
                "status": selected_status,
                "time_range": selected_time_range,
                "start": selected_start,
                "end": selected_end,
            },
        )
        links = summary.pop("workflow_links")
        manual = int(time_savings_data.get("total_manual_minutes") or 0)
        summary["manual_time_label"] = f"{manual // 60}h {manual % 60}m"
        summary["chart_data"] = {
            "monthly": [
                {"label": m["month_label"], "minutes": m["total_minutes"]} for m in context["monthly_time_savings"]
            ],
            "categories": [
                {
                    "label": row["category"],
                    "success": row["counts"].get("success", 0),
                    "failed": row["counts"].get("failed", 0),
                    "canceled": row["counts"].get("canceled", 0),
                    "other": sum(v for k, v in row["counts"].items() if k not in ("success", "failed", "canceled")),
                }
                for row in context["success_by_category"]
            ],
            "users": [
                {"label": row["requested_by__username"] or "", "count": row["count"]} for row in context["user_summary"]
            ],
            "usage": [{"label": row["label"], "count": row["count"]} for row in context["usage_over_time"]],
        }
        for row in context["workflow_summary"]:
            row["url"] = links.get(row["workflow__key"], "")
        for row in context["workflows_with_stats"]:
            row["url"] = links.get(row["workflow"].key, "")
        context.update(summary)

        return context

    def _runs_url(self, base, **changes):
        """Run History link that shows exactly the runs behind a dashboard number.

        Every remembered Run History filter is sent explicitly (empty when not wanted),
        so a filter left over from an earlier visit cannot hide the runs.
        """
        params = {"workflow": "", "status": "", "user": "", "category": "", "time_range": "", "start": "", "end": ""}
        params.update({k: v for k, v in base.items() if v})
        params.update(changes)
        return f"{reverse('plugins:nautobot_workflow_engine:workflow_run_list')}?{urlencode(params)}"

    def _dashboard_summary(self, base_qs, status_summary, time_savings, selected):
        """Summary tiles and drill-down links for the dashboard."""
        counts = {row["status"]: row["count"] for row in status_summary}
        total = sum(counts.values())
        rated = total - sum(counts.get(s, 0) for s in SUCCESS_RATE_EXCLUDED_STATUSES)
        success_rate = round(counts.get("success", 0) / rated * 100) if rated else None

        base = {"category": selected["category"], "time_range": selected["time_range"]}
        if selected["time_range"] == "custom" or (selected["start"] and selected["end"]):
            base["start"] = selected["start"]
            base["end"] = selected["end"]
        if selected["user_pk"]:
            username = (
                WorkflowRun.objects.filter(requested_by__pk=str(selected["user_pk"]))
                .values_list("requested_by__username", flat=True)
                .first()
            )
            if username:
                base["user"] = username
        if selected["status"]:
            base["status"] = selected["status"]

        saved = time_savings.get("time_saved_total_minutes", 0) if time_savings else 0
        tiles = {
            "runs": total,
            "runs_url": self._runs_url(base),
            "success_rate": success_rate,
            "success_url": self._runs_url(base, status="success"),
            "failed": counts.get("failed", 0),
            "failed_url": self._runs_url(base, status="failed"),
            "time_saved_minutes": saved,
            "time_saved_hours": saved // 60 if saved > 0 else 0,
            "time_saved_rest": saved % 60 if saved > 0 else 0,
            "time_saved_runs": time_savings.get("runs_with_duration_count", 0) if time_savings else 0,
        }

        status_links = []
        labels = dict(WorkflowRun.STATUS_CHOICES)
        for status, count in counts.items():
            status_links.append(
                {
                    "status": status,
                    "label": labels.get(status, status.title()),
                    "count": count,
                    "url": self._runs_url(base, status=status),
                }
            )
        order = ["success", "failed", "partial", "running", "pending", "pending_approval", "scheduled", "canceled"]
        status_links.sort(key=lambda row: order.index(row["status"]) if row["status"] in order else len(order))

        workflow_links = {
            row["workflow__key"]: self._runs_url(base, workflow=row["workflow__key"])
            for row in base_qs.values("workflow__key").distinct()
        }
        return {"tiles": tiles, "status_links": status_links, "workflow_links": workflow_links}

    def _calculate_time_savings(self, recent_runs):
        """Calculate time savings from workflow automation over the last 30 days."""
        # Get runs with manual duration data and calculate totals
        runs_with_duration = recent_runs.select_related("workflow").filter(
            workflow__manual_duration_minutes__isnull=False
        )

        # Calculate total manual time that would have been required
        total_manual_minutes = 0
        total_automation_minutes = 0
        runs_count = 0

        for run in runs_with_duration:
            if run.workflow.manual_duration_minutes:
                total_manual_minutes += run.workflow.manual_duration_minutes
                runs_count += 1

                # Calculate actual workflow execution time and measured form-fill duration
                if run.started and run.finished and run.finished >= run.started:
                    execution_seconds = int((run.finished - run.started).total_seconds())
                    # Fallback to 60s (1 minute) for legacy runs without measured form duration
                    form_seconds = 60 if run.form_duration_seconds in (None, "") else int(run.form_duration_seconds)
                    total_automation_minutes += ceil((execution_seconds + form_seconds) / 60.0)

        # Calculate savings
        time_saved_minutes = total_manual_minutes - total_automation_minutes

        return {
            "total_manual_minutes": total_manual_minutes,
            "total_automation_time": total_automation_minutes,
            "total_automation_minutes": total_automation_minutes % 60,
            "total_automation_hours": floor(total_automation_minutes / 60),
            "time_saved_minutes": time_saved_minutes % 60,
            "time_saved_hours": floor(time_saved_minutes / 60),
            "time_saved_total_minutes": time_saved_minutes,
            "runs_with_duration_count": runs_count,
        }

    def _calculate_monthly_time_savings(self):
        """Aggregate time saved per month over the last 12 months.

        Returns a list of dicts sorted by month ascending (oldest to newest) with:
        - month_label: e.g. 'Jan 2025'
        - total_minutes: total time saved in that month (manual - automation)
        - hours, minutes: breakdown of total_minutes
        - percent_of_max: percent relative to maximum monthly saved minutes in the period
        """
        now = timezone.now()
        # Start from beginning of current month
        current_month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

        # Collect month boundaries (12 months back including current)
        month_starts = []
        cursor = current_month_start
        for _ in range(12):
            month_starts.append(cursor)
            # Move back one month: subtract one day from the first of month then set day=1
            prev_month_last_day = cursor - timedelta(days=1)
            cursor = prev_month_last_day.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        # Reverse to oldest -> newest
        month_starts.reverse()

        # Helper to get next month start
        def next_month(dt):
            if dt.month == 12:
                return dt.replace(year=dt.year + 1, month=1)
            return dt.replace(month=dt.month + 1)

        monthly = []
        # Pre-fetch successful runs in the 12-month span for efficiency
        earliest_start = month_starts[0]
        all_runs = WorkflowRun.objects.filter(started__gte=earliest_start, status="success").select_related("workflow")

        for start in month_starts:
            end = next_month(start)
            runs = [
                r for r in all_runs if r.started >= start and r.started < end and r.workflow.manual_duration_minutes
            ]
            total_manual = 0
            total_automation = 0
            for run in runs:
                total_manual += run.workflow.manual_duration_minutes or 0
                if run.started and run.finished and run.finished >= run.started:
                    execution_seconds = int((run.finished - run.started).total_seconds())
                    form_seconds = 60 if run.form_duration_seconds in (None, "") else int(run.form_duration_seconds)
                    total_automation += ceil((execution_seconds + form_seconds) / 60.0)
            time_saved = max(total_manual - total_automation, 0)
            monthly.append(
                {
                    "month_label": start.strftime("%b %Y"),
                    "total_minutes": time_saved,
                    "hours": floor(time_saved / 60),
                    "minutes": time_saved % 60,
                }
            )

        max_saved = max((m["total_minutes"] for m in monthly), default=0)
        for m in monthly:
            if max_saved > 0:
                m["percent_of_max"] = (m["total_minutes"] / max_saved) * 100
            else:
                m["percent_of_max"] = 0

            # Determine a simple CSS class for coloring in the template
            pct = m["percent_of_max"]
            if pct >= 70:
                m["bar_class"] = "best"
            elif pct >= 40:
                m["bar_class"] = "high"
            elif pct >= 20:
                m["bar_class"] = "med"
            else:
                m["bar_class"] = "low"

        return monthly


def _options_error(message):
    """Return an empty options payload instead of an unrestricted queryset."""
    return JsonResponse({"options": [], "error": message})


def _options_model_denied(model):
    """Refuse models on the builder denylist, including ones already stored on an input."""
    if model is None:
        return _options_error("That model is not available.")
    label = f"{model._meta.app_label}.{model.__name__}"
    if not content_type_allowed(label):
        return _options_error("That model is not available.")
    return None


def _options_lookup_denied(model, clean_filters):
    """Reject lookups that traverse off the allowlist or use an unsupported transform."""
    for lookup in expanded_lookups(clean_filters):
        if not isinstance(lookup, str) or "{{" in lookup or "{%" in lookup:
            return _options_error(f"Filter lookup '{lookup}' is not allowed.")
        if not lookup_allowed(model, lookup):
            return _options_error(f"Filter lookup '{lookup}' is not allowed.")
    return None


def _apply_option_filters(queryset, clean_filters):
    """Apply a filter.query, translating the visual-builder abbreviations."""
    include, exclude = split_filter(clean_filters or {})
    if include:
        queryset = queryset.filter(**include)
    if exclude:
        queryset = queryset.exclude(**exclude)
    return queryset


def _editor_base_number(workflow):
    """Return the revision number a save must name, or None when nothing is stored yet."""
    if workflow is None:
        return None
    draft = workflow.draft_revision
    if draft is not None:
        return draft.number
    if workflow.published_revision_id and workflow.published_revision is not None:
        return workflow.published_revision.number
    return None


def _posted_enable(request):
    """Return the enable flag when the form sent one. Omitted means leave it unchanged."""
    if "enable" not in request.POST:
        return None
    return request.POST.get("enable") in ("1", "true", "True", "on")


def _payload_from_request(request):
    """Return the posted builder payload and an optional error object."""
    if request.content_type == "application/json":
        try:
            raw = request.body.decode() or "{}"
        except UnicodeDecodeError:
            return None, {"path": "", "message": "The builder payload was not valid text."}
    else:
        raw = request.POST.get("payload") or ""
        if not raw:
            return None, {"path": "", "message": "The builder did not submit a workflow."}
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return None, {"path": "", "message": "The builder payload was not valid JSON."}
    if not isinstance(payload, dict):
        return None, {"path": "", "message": "The builder payload must be an object."}
    return payload, None


def _repository_for_payload(payload, definition, user=None):
    """Resolve the source Git repository required by Nautobot script actions."""
    repo_id = str(payload.get("source_repo") or "").strip()
    if actions_require_repository(definition) and not repo_id:
        return None, [
            {
                "path": "source_repo",
                "message": "Select the Git repository that contains the Nautobot action scripts.",
            }
        ]
    if not repo_id:
        return None, []
    try:
        uuid.UUID(repo_id)
    except ValueError:
        return None, [{"path": "source_repo", "message": "That Git repository no longer exists."}]
    repositories = GitRepository.objects.all()
    if user is not None:
        repositories = repositories.restrict(user, "view")
    repository = repositories.filter(pk=repo_id).first()
    if repository is None:
        return None, [{"path": "source_repo", "message": "That Git repository no longer exists."}]
    return repository, []


def _owner_config(user, workflow):
    """Owners of the open workflow, who can be picked, and where to save them (saved straight away)."""
    from .owners import owner_choices, owner_rows

    if workflow is None:
        return {"owners": [], "owner_choices": [], "owners_url": ""}
    can_change = Workflow.objects.restrict(user, "change").filter(pk=workflow.pk).exists() and user.has_perm(
        "nautobot_workflow_engine.change_workflow"
    )
    return {
        "owners": owner_rows(workflow),
        "owner_choices": owner_choices() if can_change else [],
        "owners_url": reverse("plugins-api:nautobot_workflow_engine-api:workflow-owners", kwargs={"key": workflow.key}),
        "owners_can_change": can_change,
    }


def _tag_choices(user):
    """Nautobot tags this user can see that are allowed on workflows. Tags stay in the database, not the YAML."""
    from nautobot.extras.models import Tag

    queryset = Tag.objects.get_for_model(Workflow).restrict(user, "view").order_by("name")
    return [{"id": str(tag.pk), "name": tag.name, "color": tag.color or ""} for tag in queryset[:500]]


def _tag_urls(user):
    """Links the builder's Tags picker offers for inline tag creation and listing."""
    urls = {"tag_list_url": "", "tag_add_url": ""}
    if user.has_perm("extras.view_tag"):
        urls["tag_list_url"] = reverse("extras:tag_list")
    if user.has_perm("extras.add_tag"):
        ct_pk = ContentType.objects.get_for_model(Workflow).pk
        urls["tag_add_url"] = f"{reverse('extras:tag_add')}?content_types={ct_pk}"
    return urls


def _category_choices(user):
    """Distinct non-empty categories from workflows visible to this user."""
    return list(
        Workflow.objects.restrict(user, "view")
        .exclude(category="")
        .values_list("category", flat=True)
        .distinct()
        .order_by("category")[:200]
    )


def _script_label(path):
    """Turn ``scripts/check_reachability.py`` into ``Check reachability``."""
    stem = str(path or "").rsplit("/", 1)[-1]
    if stem.endswith(".py"):
        stem = stem[:-3]
    words = stem.replace("_", " ").replace("-", " ").strip()
    return words[:1].upper() + words[1:] if words else path


def _create_new_models():
    """Models whose single-object pickers offer "Create New <Model>", keyed by app_label.model."""
    from .launch_ui import create_new_label
    from .settings_helpers import content_type_matches, content_type_setting_value

    configured = get_setting("show_add_new_item", [])
    if not configured:
        return {}
    return {
        content_type_setting_value(content_type): create_new_label(content_type)
        for content_type in ContentType.objects.all()
        if content_type_matches(content_type, configured)
    }


def _builder_config(request, payload, workflow=None, is_edit=False):
    """Return JSON-serializable data for the builder page.

    Repositories, integrations, scripts, and models are limited to what this user
    is allowed to see. Helper source is parsed here for parameter names; only those
    names and hints reach the page.
    """
    user = request.user
    from nautobot_workflow_engine.utilities.git_publish import publish_blocker

    repositories = [
        {"id": str(repo.pk), "name": repo.name, "problem": publish_blocker(repo)}
        for repo in GitRepository.objects.restrict(user, "view").select_related("secrets_group").order_by("name")
    ]
    visible_repo_ids = [repo["id"] for repo in repositories]
    scripts_by_repo = {}
    script_params = {}
    from nautobot_workflow_engine.script_files import SCRIPT_PERMISSION, scripts_dir

    helper_rows = WorkflowHelper.objects.filter(source_repo_id__in=visible_repo_ids).values_list(
        "source_repo_id", "file_path", "content"
    )
    for repo_id, file_path, content in helper_rows:
        if not script_path_allowed(file_path):
            continue
        scripts_by_repo.setdefault(str(repo_id), []).append(file_path)
        # Only parameter names and hints are sent to the page, never the source.
        script_params[(str(repo_id), file_path)] = script_parameters(content)
    scripts = []
    for repo_id, paths in scripts_by_repo.items():
        for file_path in paths:
            meta = script_params.get((repo_id, file_path)) or {"declared": False, "params": []}
            scripts.append(
                {
                    "repo": repo_id,
                    "path": file_path,
                    "name": _script_label(file_path),
                    "params": meta["params"],
                    "declared": meta["declared"],
                }
            )
    content_types = []
    for content_type in ContentType.objects.order_by("app_label", "model"):
        model = content_type.model_class()
        if model is None:
            continue
        label = f"{content_type.app_label}.{model.__name__}"
        if not content_type_allowed(label):
            continue
        verbose = str(model._meta.verbose_name)
        friendly = verbose[:1].upper() + verbose[1:]
        try:
            app_name = str(apps.get_app_config(content_type.app_label).verbose_name)
        except LookupError:
            app_name = content_type.app_label
        content_types.append(
            {
                "value": label,
                "label": friendly,
                "app": str(app_name),
            }
        )
    read_only = workflow is not None and not user.has_perm("nautobot_workflow_engine.change_workflow", workflow)
    duplicate_url = ""
    if workflow is not None and user.has_perm("nautobot_workflow_engine.add_workflow"):
        duplicate_url = reverse(
            "plugins:nautobot_workflow_engine:workflow_builder_duplicate", kwargs={"key": workflow.key}
        )
    target = workflow
    if target is None:
        can_author_code = can_build(user)
        can_publish = user.has_perm("nautobot_workflow_engine.publish_workflow")
    else:
        can_author_code = can_build(user, target)
        can_publish = user.has_perm("nautobot_workflow_engine.publish_workflow", target)
    if isinstance(payload, dict):
        # Tags live in Nautobot, not in the definition, so the database is always the source.
        if workflow is not None:
            payload["tags"] = list(workflow.tags.order_by("name").values_list("name", flat=True))
        payload.setdefault("tags", [])
    stages = approval_stage_summary(workflow) if workflow is not None else []
    draft = workflow.draft_revision if workflow is not None else None
    published = workflow.published_revision if workflow is not None and workflow.published_revision_id else None
    label, kind = status_label(workflow, draft) if workflow is not None else ("Draft", "new")
    published_definition = (
        published.definition if published is not None and isinstance(published.definition, dict) else {}
    )
    published_keys = [
        item.get("key")
        for item in (published_definition.get("inputs") or [])
        if isinstance(item, dict) and item.get("key")
    ]
    published_steps = []
    for phase_key in ("pre_actions", "actions", "post_actions"):
        for item in published_definition.get(phase_key) or []:
            if isinstance(item, dict) and item.get("name"):
                published_steps.append(item.get("name"))
    draft_user = getattr(draft, "created_by", None) if draft is not None else None
    return {
        "payload": payload,
        "repositories": repositories,
        "scripts_by_repo": scripts_by_repo,
        "scripts": scripts,
        "content_types": content_types,
        "timezones": timezone_choices(),
        "validator_presets": builder_presets(),
        "snow_states": [
            "New",
            "Assess",
            "Authorize",
            "Scheduled",
            "Implement",
            "Review",
            "Closed",
            "Canceled",
        ],
        "integrations": [
            {"name": item.name, "url": getattr(item, "remote_url", "") or ""}
            for item in ExternalIntegration.objects.restrict(user, "view").order_by("name")
        ],
        "yaml_url": reverse("plugins:nautobot_workflow_engine:workflow_builder_yaml"),
        "list_url": reverse("plugins:nautobot_workflow_engine:workflows_list"),
        "schema_url": reverse("plugins-api:nautobot_workflow_engine-api:builder-schema"),
        "validate_url": reverse("plugins-api:nautobot_workflow_engine-api:builder-validate"),
        "refactor_url": reverse("plugins-api:nautobot_workflow_engine-api:builder-refactor"),
        "launch_preview_url": reverse("plugins-api:nautobot_workflow_engine-api:builder-launch-preview"),
        "dry_run_url": reverse("plugins-api:nautobot_workflow_engine-api:builder-dry-run"),
        "render_url": reverse("plugins-api:nautobot_workflow_engine-api:builder-render"),
        "yaml_apply_url": reverse("plugins-api:nautobot_workflow_engine-api:builder-yaml-apply"),
        "tag_choices": _tag_choices(user),
        "category_choices": _category_choices(user),
        # Models whose single-object pickers offer "Create New <Model>", for the Launch form preview.
        "create_new_models": _create_new_models(),
        **_tag_urls(user),
        **_owner_config(user, workflow),
        "csrf_token": get_token(request),
        "create_api_url": reverse("plugins-api:nautobot_workflow_engine-api:workflow-list"),
        "draft_url": (
            reverse("plugins-api:nautobot_workflow_engine-api:workflow-draft", kwargs={"key": workflow.key})
            if workflow is not None
            else ""
        ),
        "publish_url": (
            reverse("plugins-api:nautobot_workflow_engine-api:workflow-publish", kwargs={"key": workflow.key})
            if workflow is not None
            else ""
        ),
        "publish_url_template": reverse(
            "plugins-api:nautobot_workflow_engine-api:workflow-publish", kwargs={"key": "__KEY__"}
        ),
        "edit_url_template": reverse(
            "plugins:nautobot_workflow_engine:workflow_builder_edit", kwargs={"key": "__KEY__"}
        ),
        "base_revision": _editor_base_number(workflow),
        "base_git_commit": workflow.git_commit if workflow is not None else "",
        "base_content_hash": workflow.git_content_hash if workflow is not None else "",
        "refresh_url": (
            reverse("plugins-api:nautobot_workflow_engine-api:workflow-git-refresh", kwargs={"key": workflow.key})
            if workflow is not None and workflow.source_repo_id
            else ""
        ),
        "git_status_url": (
            reverse("plugins-api:nautobot_workflow_engine-api:workflow-git-status", kwargs={"key": workflow.key})
            if workflow is not None
            else ""
        ),
        "key": workflow.key if workflow is not None else "",
        "git_status": workflow.git_status if workflow is not None else "",
        "git_error": workflow.git_error if workflow is not None else "",
        "git_next_retry_at": (
            workflow.git_next_retry_at.isoformat() if workflow is not None and workflow.git_next_retry_at else ""
        ),
        "enabled": bool(workflow.enabled) if workflow is not None else False,
        "username": getattr(user, "username", "") or "",
        "status_text": label,
        "status_kind": kind,
        "status_help": STATUS_HELP,
        "has_draft_changes": kind != "live",
        "draft_by": getattr(draft_user, "username", "") or "",
        "draft_at": draft.created.isoformat() if draft is not None and draft.created else "",
        "published_yaml": published.yaml if published is not None else "",
        "published_payload": builder_from_definition(published_definition, enabled=workflow.enabled)
        if published is not None
        else None,
        "published_input_keys": published_keys,
        "published_step_names": published_steps,
        "stale": git_stale_banner(workflow, draft) if workflow is not None else None,
        "repository_name": workflow.source_repo.name if workflow is not None and workflow.source_repo_id else "",
        "draft_number": draft.number if draft is not None else None,
        "published_number": (
            workflow.published_revision.number if workflow is not None and workflow.published_revision_id else None
        ),
        "push_url": (
            reverse("plugins-api:nautobot_workflow_engine-api:workflow-git-push", kwargs={"key": workflow.key})
            if workflow is not None
            else ""
        ),
        "is_edit": is_edit,
        "read_only": read_only,
        "banner": "",
        "duplicate_url": duplicate_url,
        "adopt_url": "",
        "filter_count_url": reverse("plugins-api:nautobot_workflow_engine-api:builder-filter-count"),
        "filter_fields_url": reverse("plugins-api:nautobot_workflow_engine-api:builder-filter-fields"),
        "load_git_url": (
            reverse("plugins-api:nautobot_workflow_engine-api:workflow-load-git", kwargs={"key": workflow.key})
            if workflow is not None
            else ""
        ),
        "revisions_url": (
            reverse("plugins-api:nautobot_workflow_engine-api:workflow-revisions", kwargs={"key": workflow.key})
            if workflow is not None
            else ""
        ),
        "enable_url": (
            reverse("plugins-api:nautobot_workflow_engine-api:workflow-enable", kwargs={"key": workflow.key})
            if workflow is not None
            else ""
        ),
        "disable_url": (
            reverse("plugins-api:nautobot_workflow_engine-api:workflow-disable", kwargs={"key": workflow.key})
            if workflow is not None
            else ""
        ),
        "restore_url_template": (
            reverse(
                "plugins-api:nautobot_workflow_engine-api:workflow-revision-restore",
                kwargs={"key": workflow.key, "number": 0},
            ).replace("/0/", "/__N__/")
            if workflow is not None
            else ""
        ),
        "can_author_code": can_author_code,
        "can_write_scripts": user.has_perm(SCRIPT_PERMISSION),
        "scripts_dir": scripts_dir(),
        "script_preview_url": reverse("plugins-api:nautobot_workflow_engine-api:builder-script-preview"),
        "script_create_url": reverse("plugins-api:nautobot_workflow_engine-api:builder-script-create"),
        "can_publish": can_publish,
        "approval_stages": stages,
        "pending_approvals": pending_approval_count(workflow) if workflow is not None else 0,
        "approval_was_required": bool(workflow.approval_required) if workflow is not None else False,
        "approvals_supported": nautobot_supports_approval_workflows(),
    }


class WorkflowBuilderView(ObjectPermissionRequiredMixin, TemplateView):
    """Create or edit a workflow without a Git sync."""

    template_name = "nautobot_workflow_engine/workflow_builder.html"
    permission_required = "nautobot_workflow_engine.add_workflow"
    raise_exception = True
    queryset = Workflow.objects.all()

    def dispatch(self, request, *args, **kwargs):
        """Hide missing and out-of-scope workflows before the permission check."""
        self.request = request
        key = kwargs.get("key")
        if key:
            action = "change" if request.method == "POST" else "view"
            if not Workflow.objects.restrict(request.user, action).filter(key=key).exists():
                raise Http404
        return super().dispatch(request, *args, **kwargs)

    def get_required_permission(self):
        """Creating needs add. Editing needs change. Opening a page needs view."""
        if not self.kwargs.get("key"):
            return "nautobot_workflow_engine.add_workflow"
        if self.request.method == "POST":
            return "nautobot_workflow_engine.change_workflow"
        return "nautobot_workflow_engine.view_workflow"

    def get_object(self):
        """Return the workflow being edited, or None when creating one."""
        key = self.kwargs.get("key")
        if not key:
            return None
        action = "change" if self.request.method == "POST" else "view"
        try:
            return Workflow.objects.restrict(self.request.user, action).get(key=key)
        except Workflow.DoesNotExist:
            raise Http404

    def has_permission(self):
        """Model-level gate. Object scope is applied by ``get_object``."""
        return self.request.user.has_perm(self.get_required_permission())

    def get_context_data(self, **kwargs):
        """Add the builder payload and reference data to the template."""
        context = super().get_context_data(**kwargs)
        workflow = self.get_object()
        if workflow is None:
            payload = empty_builder_payload()
        else:
            source = (
                workflow.draft_revision.definition if workflow.draft_revision is not None else workflow.raw_definition
            )
            payload = builder_from_definition(source, enabled=workflow.enabled)
        if workflow is not None and workflow.source_repo_id:
            payload["source_repo"] = str(workflow.source_repo_id)
        context.update(self._page_context(workflow, payload, [], is_edit=workflow is not None))
        return context

    def post(self, request, key=None):
        """Validate the builder payload and save both workflow representations."""
        workflow = self.get_object()
        payload, parse_error = _payload_from_request(request)
        if parse_error:
            return self._render(workflow, empty_builder_payload(), [parse_error], is_edit=bool(key), status=400)

        try:
            definition = definition_from_builder(payload)
        except BuilderValidationError as exc:
            return self._render(workflow, payload, exc.errors, is_edit=bool(key))

        if key and definition["key"] != key:
            return self._render(
                workflow,
                payload,
                [{"path": "key", "message": "The workflow key cannot be changed."}],
                is_edit=True,
            )
        if not key and Workflow.objects.filter(key=definition["key"]).exists():
            return self._render(
                workflow,
                payload,
                [{"path": "key", "message": "A workflow with this key already exists."}],
                is_edit=False,
            )

        policy_errors = builder_policy_errors(definition)
        if policy_errors:
            return self._render(workflow, payload, policy_errors, is_edit=bool(key))

        if workflow is not None and workflow.draft_revision is not None:
            prior_definition = copy.deepcopy(workflow.draft_revision.definition or {})
        elif workflow is not None and workflow.raw_definition:
            prior_definition = copy.deepcopy(workflow.raw_definition)
        else:
            prior_definition = {}
        permission_errors = self._permission_errors(request, workflow, payload, definition, prior_definition)
        if permission_errors:
            return self._render(workflow, payload, permission_errors, is_edit=bool(key), status=403)

        repository, repo_errors = _repository_for_payload(payload, definition, user=request.user)
        if repo_errors:
            return self._render(workflow, payload, repo_errors, is_edit=bool(key), status=400)

        action = request.POST.get("action") or "publish"
        sent_base = "base_revision" in request.POST
        base_revision = request.POST.get("base_revision")
        enable = _posted_enable(request)
        try:
            if action == "draft":
                if workflow is None:
                    from .services import create_draft

                    saved, _revision = create_draft(
                        user=request.user,
                        definition=definition,
                        repository=repository,
                        source="builder",
                    )
                else:
                    _revision = update_draft(
                        user=request.user,
                        workflow=workflow,
                        definition=definition,
                        base_revision=base_revision,
                        require_base=sent_base,
                    )
                    saved = workflow
            else:
                saved, _revision = publish(
                    user=request.user,
                    workflow=workflow,
                    definition=definition,
                    base_revision=base_revision,
                    enable=enable,
                    approval_confirm=_approval_confirmed(request, payload),
                    repository=repository,
                    require_base=sent_base,
                    source="builder",
                )
        except ServiceError as exc:
            errors = exc.payload.get("errors") or [{"path": "", "message": exc.payload.get("detail") or str(exc)}]
            return self._render(workflow, payload, errors, is_edit=bool(key), status=exc.status)
        except Exception as exc:
            logger.exception("Workflow builder save failed")
            return self._render(
                workflow,
                payload,
                [{"path": "", "message": f"Could not save the workflow: {exc}"}],
                is_edit=bool(key),
                status=400,
            )

        messages.success(request, f"Saved workflow {saved.name}.")
        return redirect("plugins:nautobot_workflow_engine:workflow_builder_edit", key=saved.key)

    def _permission_errors(self, request, workflow, payload, definition, prior_definition):
        """Return 403 field errors for publish and author_code denials."""
        errors = []
        user = request.user
        old_enabled = bool(workflow.enabled) if workflow is not None else False
        new_enabled = bool(definition.get("enabled"))
        enabled_changed = workflow is None and new_enabled or workflow is not None and old_enabled != new_enabled
        old_approval = bool(workflow.approval_required) if workflow is not None else False
        new_approval = bool(definition.get("approval_required"))
        turning_approval_off = workflow is not None and old_approval and not new_approval
        if enabled_changed or turning_approval_off:
            if workflow is None:
                allowed = user.has_perm("nautobot_workflow_engine.publish_workflow")
            else:
                allowed = user.has_perm("nautobot_workflow_engine.publish_workflow", workflow)
            if not allowed:
                errors.append(
                    {
                        "path": "enabled" if enabled_changed else "approval_required",
                        "message": "You need the *Publish workflows* permission to change this field.",
                    }
                )
        if turning_approval_off:
            pending = pending_approval_count(workflow)
            if pending:
                errors.append(
                    {
                        "path": "approval_required",
                        "message": f"{pending} runs are waiting for approval. Resolve them first.",
                    }
                )
            elif approval_stage_summary(workflow) and not _approval_confirmed(request, payload):
                errors.append(
                    {
                        "path": "approval_required",
                        "message": "Confirm turning approval off. Stages will be saved and restored if you turn it back on.",
                    }
                )
        for pointer in code_changes(prior_definition, definition):
            if not can_build(user, workflow):
                errors.append({"path": pointer, "message": AUTHOR_CODE_MESSAGE})
        return errors

    def _render(self, workflow, payload, errors, is_edit=False, status=200):
        """Re-render the builder with validation errors."""
        return render(
            self.request,
            self.template_name,
            self._page_context(workflow, payload, errors, is_edit=is_edit),
            status=status,
        )

    def _page_context(self, workflow, payload, errors, is_edit=False):
        """Build the template context for a create or edit page."""
        return {
            "workflow": workflow,
            "errors": errors,
            "builder_config": _builder_config(self.request, payload, workflow=workflow, is_edit=is_edit),
        }


class WorkflowDuplicateView(ObjectPermissionRequiredMixin, View):
    """Copy a Git-managed workflow into a disabled Nautobot-managed workflow."""

    permission_required = "nautobot_workflow_engine.add_workflow"
    raise_exception = True
    queryset = Workflow.objects.all()

    def get_required_permission(self):
        """Duplicating creates a workflow, so it requires add."""
        return self.permission_required

    def post(self, request, key):
        """Create ``{key}-copy`` from a workflow the user can view."""
        try:
            source = Workflow.objects.restrict(request.user, "view").get(key=key)
        except Workflow.DoesNotExist:
            raise Http404
        try:
            saved, _revision = duplicate_workflow(
                user=request.user,
                source=source,
                key=_duplicate_key(source.key),
                name=f"Copy of {source.name}"[:200],
            )
        except ServiceError as exc:
            raise PermissionDenied(exc.payload.get("detail") or str(exc))
        messages.success(request, f"Duplicated {source.name} as {saved.name}.")
        return redirect("plugins:nautobot_workflow_engine:workflow_builder_edit", key=saved.key)


def _duplicate_key(source_key):
    """Return a free ``{key}-copy`` slug, truncated to the field limit."""
    suffix = "-copy"
    base = source_key or "workflow"
    candidate = (base[: 50 - len(suffix)] + suffix)[:50]
    if not Workflow.objects.filter(key=candidate).exists():
        return candidate
    for number in range(2, 100):
        extra = f"-{number}"
        trimmed = base[: 50 - len(suffix) - len(extra)]
        candidate = f"{trimmed}{suffix}{extra}"
        if not Workflow.objects.filter(key=candidate).exists():
            return candidate
    raise ValueError("Could not choose a key for the duplicate workflow.")


def _approval_confirmed(request, payload):
    """Return True when the confirm modal set the hidden approval flag."""
    if request.POST.get("approval_confirm") == "1":
        return True
    return payload.get("approval_confirm") in (1, "1", True)


class WorkflowBuilderYamlView(ObjectPermissionRequiredMixin, View):
    """Return the YAML generated from a builder payload."""

    permission_required = "nautobot_workflow_engine.add_workflow"
    raise_exception = True
    queryset = Workflow.objects.all()

    def get_required_permission(self):
        """Return the permission required to export workflow YAML."""
        return self.permission_required

    def has_permission(self):
        """Creators and editors can both preview YAML."""
        user = self.request.user
        return user.has_perm("nautobot_workflow_engine.add_workflow") or user.has_perm(
            "nautobot_workflow_engine.change_workflow"
        )

    def post(self, request):
        """Serialize the posted builder payload to YAML text."""
        payload, parse_error = _payload_from_request(request)
        if parse_error:
            return JsonResponse({"errors": [parse_error]}, status=400)
        try:
            definition = definition_from_builder(payload)
        except BuilderValidationError as exc:
            return JsonResponse({"errors": exc.errors}, status=400)

        response = HttpResponse(definition_to_yaml(definition), content_type="text/plain; charset=utf-8")
        if request.GET.get("download") == "1":
            filename = definition.get("key") or "workflow"
            response["Content-Disposition"] = f'attachment; filename="{filename}.yaml"'
        return response


EMAIL_TEST_RESULT_SESSION_KEY = "nwe_email_test_result"
EMAIL_TEST_TO_SESSION_KEY = "nwe_email_test_to"


def _email_delivery_status():
    """Saved email delivery facts for the read-only Email delivery card on the Settings page."""
    from django.conf import settings as django_settings

    from .tables import DELIVERY_RESULT_BADGES

    name = issue_email_channel_name() or EMAIL_CHANNEL_DEFAULT
    channel = None
    missing = False
    if name != EMAIL_CHANNEL_DEFAULT:
        channel = IssueEmailChannel.objects.filter(name=name).first()
        missing = channel is None
    if channel is not None:
        sender = channel.from_address or django_settings.DEFAULT_FROM_EMAIL
    else:
        sender = django_settings.DEFAULT_FROM_EMAIL
    last = IssueDelivery.objects.order_by("-created").first()
    return {
        "issues_on": bool(get_setting("issues_enabled", False)),
        "notifications_on": bool(get_setting("issues_enabled", False)) and issue_email_enabled(),
        "channel_name": name,
        "channel": channel,
        "channel_missing": missing,
        "from_address": sender,
        "last": last,
        "last_badge": DELIVERY_RESULT_BADGES.get(last.result, ("nwe-badge-neutral", ""))[0] if last else "",
    }


class WorkflowEngineSettingsView(AdminRequiredMixin, GenericView):
    """The Settings page, opened from the gear next to Workflow Engine under Installed Apps."""

    template_name = "nautobot_workflow_engine/settings.html"

    @staticmethod
    def _tabs(form):
        """`[{"slug", "label", "groups", "has_error", "active"}]`: the setting groups split over the page's tabs."""
        by_title = dict(form.grouped_fields())
        titles = dict(SETTING_GROUPS)
        tabs = []
        for slug, label, groups in SETTINGS_TABS:
            cards = [(titles[group], by_title[titles[group]]) for group in groups if by_title.get(titles[group])]
            has_error = any(field.errors for _, fields in cards for field in fields)
            tabs.append({"slug": slug, "label": label, "groups": cards, "has_error": has_error})
        return tabs

    @staticmethod
    def _requested_tab(request):
        """The tab named in `?tab=` or in the form's hidden field, or "" when missing or unknown."""
        for value in (request.GET.get("tab"), request.POST.get("settings_tab")):
            if value in SETTINGS_TAB_SLUGS:
                return value
        return ""

    def _render(self, request, form):
        saved = current_policy()
        tabs = self._tabs(form)
        # A POST with a validation error opens the tab holding the first error, so the message is in view.
        active = next((tab["slug"] for tab in tabs if tab["has_error"]), "") or self._requested_tab(request)
        active = active or tabs[0]["slug"]
        for tab in tabs:
            tab["active"] = tab["slug"] == active
        last = last_cleanup()
        job = JobModel.objects.filter(
            module_name="nautobot_workflow_engine.jobs", job_class_name="WorkflowRunRetentionCleanup"
        ).first()
        return render(
            request,
            self.template_name,
            {
                "form": form,
                "groups": form.grouped_fields(),
                "tabs": tabs,
                "active_tab": active,
                "error_tab_labels": [tab["label"] for tab in tabs if tab["has_error"]],
                "file_locked_keys": form.file_locked_keys,
                "retention_preview": preview_text(preview(saved)),
                "retention_preview_url": reverse("plugins:nautobot_workflow_engine:retention_preview"),
                "retention_last": last,
                "retention_job_url": job.get_absolute_url() if job else "",
                "issues_list_url": reverse("plugins:nautobot_workflow_engine:workflowissue_list")
                if get_setting("issues_enabled", False)
                else "",
                "email_channels_url": reverse("plugins:nautobot_workflow_engine:issueemailchannel_list")
                if get_setting("issues_enabled", False)
                else "",
                "email_log_url": reverse("plugins:nautobot_workflow_engine:issuedelivery_list")
                if get_setting("issues_enabled", False)
                else "",
                "email_channel_count": IssueEmailChannel.objects.count(),
                "email_status": _email_delivery_status(),
                "email_test_result": request.session.pop(EMAIL_TEST_RESULT_SESSION_KEY, None),
                "email_test_to": request.session.pop(EMAIL_TEST_TO_SESSION_KEY, None),
            },
        )

    def get(self, request):
        """Show every setting with its current value."""
        # Keeps scheduled jobs in step when settings are pinned in nautobot_config.py.
        from .issue_alerts import ensure_issue_schedules

        ensure_schedule()
        ensure_issue_schedules()
        return self._render(request, WorkflowEngineSettingsForm())

    def post(self, request):
        """Save the settings that changed. Settings set in nautobot_config.py stay as they are."""
        from constance import config

        form = WorkflowEngineSettingsForm(request.POST)
        if not form.is_valid():
            return self._render(request, form)
        changed = form.changed_settings()
        for key, value in changed.items():
            setattr(config, constance_key(key), value)
        if "git_sync_interval_minutes" in changed:
            apply_git_sync_interval(changed["git_sync_interval_minutes"])
        if "run_retention_enabled" in changed:
            ensure_schedule(bool(changed["run_retention_enabled"]))
        if any(
            key in changed
            for key in (
                "issues_enabled",
                "issues_email_enabled",
                "issues_digest_enabled",
                "issues_digest_hour",
                "issues_escalate_after_hours",
            )
        ):
            from .issue_alerts import ensure_issue_schedules

            ensure_issue_schedules()
        if changed.get("issues_enabled"):
            # The Issues permissions are created the first time the feature is turned on, unassigned.
            from .default_permissions import ensure_issue_permissions

            ensure_issue_permissions(force=True)
        if changed:
            messages.success(request, "Settings saved.")
        else:
            messages.info(request, "Nothing changed.")
        url = reverse("plugins:nautobot_workflow_engine:config")
        tab = self._requested_tab(request)
        if tab and tab != SETTINGS_TAB_SLUGS[0]:
            url = f"{url}?tab={tab}"
        return redirect(url)


class RunRetentionPreviewView(AdminRequiredMixin, GenericView):
    """Counts the runs a cleanup with the values on the Settings form would remove. Deletes nothing."""

    def get(self, request):
        """Return ``{"text": ..., "total": ...}`` for the age, unit, statuses and keep-newest in the query string."""
        saved = current_policy()
        raw_statuses = request.GET.getlist("statuses") if "statuses" in request.GET else list(saved.statuses)
        policy = build_policy(
            enabled=saved.enabled,
            age=request.GET.get("age", saved.age),
            unit=request.GET.get("unit", saved.unit),
            statuses=raw_statuses,
            keep_latest=request.GET.get("keep_latest", saved.keep_latest),
        )
        result = preview(policy)
        return JsonResponse({"text": preview_text(result), "total": result["total"]})
