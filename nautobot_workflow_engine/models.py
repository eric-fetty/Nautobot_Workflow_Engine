"""Database models for the workflow engine plugin."""

from django.conf import settings as dj_settings
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.db import models
from nautobot.apps.models import BaseModel, ChangeLoggedModel, TagsField

from nautobot_workflow_engine.schema import action_type_choices, input_type_choices, phase_choices

MANAGED_BY_NAUTOBOT = "nautobot"
MANAGED_BY_GIT = "git"
MANAGED_BY_CHOICES = (
    (MANAGED_BY_NAUTOBOT, "Nautobot"),
    (MANAGED_BY_GIT, "Git"),
)

GIT_STATUS_NOT_CONFIGURED = "not_configured"
GIT_STATUS_PENDING = "pending"
GIT_STATUS_IN_SYNC = "in_sync"
GIT_STATUS_NOT_SYNCED = "not_synced"
GIT_STATUS_GIT_INVALID = "git_invalid"
GIT_STATUS_DISABLED_REPO = "disabled_repo"
GIT_STATUS_CHOICES = (
    (GIT_STATUS_NOT_CONFIGURED, "Not in Git"),
    (GIT_STATUS_PENDING, "Syncing to Git"),
    (GIT_STATUS_IN_SYNC, "In Git"),
    (GIT_STATUS_NOT_SYNCED, "Not synced to Git"),
    (GIT_STATUS_GIT_INVALID, "Git version invalid"),
    (GIT_STATUS_DISABLED_REPO, "Publishing off"),
)
# Older builds registered a second "Workflow publishing" provider. It is no longer registered;
# migration 0012 removes it from repositories and nothing reads it.
LEGACY_PUBLISH_CONTENT = "nautobot_workflow_engine.workflow_publish"
WORKFLOWS_CONTENT = "nautobot_workflow_engine.workflows"


class Workflow(ChangeLoggedModel, BaseModel):
    """A workflow definition with inputs and actions.

    ``managed_by`` records who owns the definition. Git sync updates and disables
    only Git-managed workflows. Nautobot-managed workflows stay as saved in the UI
    until two-way sync lands.

    ``tags`` are Nautobot tags (``extras.Tag``); using ``TagsField`` is what lets a Tag
    list Workflow under its content types. Tags are Nautobot metadata, so they are
    never written to the workflow YAML and a Git sync leaves them alone.
    """

    # Nautobot 3.3's Import Objects job offers every app model by default. Definitions come from the builder, YAML and Git sync, which validate them. Keep it out of bulk import.
    is_importable_model = False

    key = models.SlugField(unique=True)
    name = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    category = models.CharField(max_length=100, blank=True)
    enabled = models.BooleanField(
        default=False,
        help_text="Whether this workflow is available for execution. Disabled workflows preserve run history.",
    )
    approval_required = models.BooleanField(
        default=False,
        help_text=(
            "When True on Nautobot 3.2+, git sync maintains a scoped ApprovalWorkflowDefinition for this "
            "workflow and immediate launches use a near-term ScheduledJob so they enter the approval pipeline."
        ),
    )
    tags = TagsField()
    # Blank until the first publish: unpublished drafts keep their definition on the revision.
    raw_definition = models.JSONField(blank=True)
    source_repo = models.ForeignKey("extras.GitRepository", null=True, blank=True, on_delete=models.SET_NULL)
    managed_by = models.CharField(
        max_length=16,
        choices=MANAGED_BY_CHOICES,
        default=MANAGED_BY_NAUTOBOT,
        help_text="nautobot: edited in the UI and kept in sync with Git. git: the repository file is the source of truth until adopted.",
    )
    git_path = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text="Path of this workflow's YAML file relative to the repository root.",
    )
    git_status = models.CharField(
        max_length=20,
        choices=GIT_STATUS_CHOICES,
        default=GIT_STATUS_NOT_CONFIGURED,
        help_text="Whether the database copy matches the file in Git.",
    )
    git_commit = models.CharField(
        max_length=40,
        blank=True,
        default="",
        help_text="Commit at the last moment the database and Git were equal.",
    )
    git_content_hash = models.CharField(
        max_length=64,
        blank=True,
        default="",
        help_text="SHA-256 of the file bytes at that same moment.",
    )
    git_error = models.TextField(blank=True, default="", help_text="Sanitized reason the last Git operation failed.")
    git_job_result = models.ForeignKey(
        "extras.JobResult",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    git_retry_count = models.PositiveSmallIntegerField(default=0)
    git_next_retry_at = models.DateTimeField(null=True, blank=True)
    approval_stage_snapshot = models.JSONField(
        null=True,
        blank=True,
        help_text="Approval stages saved when approval is turned off, so they can be restored.",
    )
    archived = models.BooleanField(
        default=False,
        help_text="Hidden from launch and builder lists unless archived workflows are requested.",
    )
    published_revision = models.ForeignKey(
        "WorkflowRevision",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        help_text="The revision that raw_definition reflects. Drafts do not change this.",
    )
    manual_duration_minutes = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Duration in minutes it would take to perform this workflow manually without automation",
    )

    def get_absolute_url(self, **kwargs):
        """Return URL to launch this workflow."""
        from django.urls import reverse

        return reverse("plugins:nautobot_workflow_engine:workflow_launch", kwargs={"key": self.key})

    @property
    def is_available(self):
        """Check if workflow is available for execution."""
        return self.enabled

    @property
    def schedule_config(self):
        """Return workflow-level scheduling configuration from the raw definition."""
        schedule = (self.raw_definition or {}).get("schedule")
        return schedule if isinstance(schedule, dict) else {}

    @property
    def servicenow_schedule_config(self):
        """Return ServiceNow-specific scheduling configuration from the raw definition."""
        schedule = self.schedule_config
        servicenow = schedule.get("servicenow")
        config = servicenow.copy() if isinstance(servicenow, dict) else {}

        legacy_change_key = schedule.get("change_ticket_input_key")
        if legacy_change_key and "change_input_key" not in config:
            config["change_input_key"] = legacy_change_key

        return config

    @property
    def servicenow_change_input_key(self):
        """Return the workflow input key used as the ServiceNow change ticket source."""
        change_input_key = self.servicenow_schedule_config.get("change_input_key")
        return change_input_key.strip() if isinstance(change_input_key, str) and change_input_key.strip() else None

    def servicenow_integration_name(self, default="ServiceNow"):
        """Return the External Integration name stored on this workflow."""
        return integration_name_from_definition(self.raw_definition, default=default)

    @property
    def draft_revision(self):
        """Return the single shared draft, if this workflow has one."""
        return self.revisions.filter(state=WorkflowRevision.STATE_DRAFT).first()

    def __str__(self):
        """Return the workflow name as string representation."""
        return self.name


def integration_name_from_definition(definition, default="ServiceNow"):
    """Return the ServiceNow External Integration name stored on a definition."""
    schedule = definition.get("schedule") if isinstance(definition, dict) else None
    servicenow = schedule.get("servicenow") if isinstance(schedule, dict) else None
    if not isinstance(servicenow, dict):
        return default
    name = servicenow.get("integration_name")
    if isinstance(name, str) and name.strip():
        return name.strip()
    return default


class WorkflowRevision(BaseModel):
    """One saved copy of a workflow definition.

    Revisions are the audit history, so this model is not change-logged.
    ``published_at`` is T_db for the M3 latest-wins comparison. ``git_commit`` and
    ``git_author`` are filled when a Git commit is applied. There is at most one
    draft per workflow; a draft whose ``base_revision`` is no longer the published
    revision is outdated.
    """

    # Nautobot 3.3's Import Objects job offers every app model by default. Revisions are written by the builder and Git sync. Keep it out of bulk import.
    is_importable_model = False

    STATE_DRAFT = "draft"
    STATE_PUBLISHED = "published"
    STATE_SUPERSEDED = "superseded"
    STATE_DISCARDED = "discarded"
    STATE_CHOICES = (
        (STATE_DRAFT, "Draft"),
        (STATE_PUBLISHED, "Published"),
        (STATE_SUPERSEDED, "Superseded"),
        (STATE_DISCARDED, "Discarded"),
    )
    SOURCE_BUILDER = "builder"
    SOURCE_YAML = "yaml"
    SOURCE_API = "api"
    SOURCE_GIT = "git"
    SOURCE_GIT_IMPORT = "git_import"
    SOURCE_DUPLICATE = "duplicate"
    SOURCE_CHOICES = (
        (SOURCE_BUILDER, "Builder"),
        (SOURCE_YAML, "YAML"),
        (SOURCE_API, "API"),
        (SOURCE_GIT, "Git"),
        (SOURCE_GIT_IMPORT, "Git import"),
        (SOURCE_DUPLICATE, "Duplicate"),
    )

    workflow = models.ForeignKey("Workflow", related_name="revisions", on_delete=models.CASCADE)
    number = models.PositiveIntegerField()
    state = models.CharField(max_length=20, choices=STATE_CHOICES)
    source = models.CharField(max_length=20, choices=SOURCE_CHOICES)
    definition = models.JSONField()
    yaml = models.TextField(blank=True)
    content_hash = models.CharField(max_length=64, blank=True)
    base_revision = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="derived_revisions",
    )
    comment = models.CharField(max_length=200, blank=True)
    created_by = models.ForeignKey(
        dj_settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    created = models.DateTimeField(auto_now_add=True)
    published_by = models.ForeignKey(
        dj_settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    published_at = models.DateTimeField(null=True, blank=True)
    git_commit = models.CharField(max_length=40, blank=True)
    git_author = models.CharField(max_length=200, blank=True)
    superseded_reason = models.CharField(max_length=300, blank=True)

    class Meta:
        """One number per workflow, and one draft."""

        ordering = ["number"]
        constraints = [
            models.UniqueConstraint(fields=["workflow", "number"], name="unique_revision_number"),
            models.UniqueConstraint(
                fields=["workflow"],
                condition=models.Q(state="draft"),
                name="one_draft_per_workflow",
            ),
        ]

    def __str__(self):
        """Return a short revision label."""
        return f"{self.workflow_id} r{self.number} {self.state}"

    @property
    def is_outdated(self):
        """A draft is outdated when a newer published revision landed under it."""
        if self.state != self.STATE_DRAFT:
            return False
        published_id = getattr(self.workflow, "published_revision_id", None)
        if published_id is None:
            return False
        return self.base_revision_id != published_id


class WorkflowInput(BaseModel):
    """Input field definition for a workflow."""

    # Nautobot 3.3's Import Objects job offers every app model by default. Inputs belong to a workflow definition that the builder, YAML and Git sync write. Keep it out of bulk import.
    is_importable_model = False

    TYPE_CHOICES = input_type_choices()

    workflow = models.ForeignKey(Workflow, related_name="inputs", on_delete=models.CASCADE)
    key = models.SlugField()
    label = models.CharField(max_length=200)
    input_type = models.CharField(max_length=50, choices=TYPE_CHOICES)
    content_type = models.ForeignKey(ContentType, null=True, blank=True, on_delete=models.SET_NULL)
    required = models.BooleanField(default=False)
    sensitive = models.BooleanField(default=False)
    default = models.JSONField(null=True, blank=True)
    depends_on = models.JSONField(default=list, blank=True)
    filter_query = models.JSONField(null=True, blank=True)
    choices = models.JSONField(null=True, blank=True)
    columns = models.JSONField(null=True, blank=True)
    visible_when = models.JSONField(null=True, blank=True)
    section = models.CharField(max_length=120, blank=True, default="")
    section_when = models.JSONField(null=True, blank=True)
    help_text = models.CharField(max_length=500, blank=True)
    placeholder = models.CharField(max_length=200, blank=True, default="")
    min_value = models.FloatField(null=True, blank=True)
    max_value = models.FloatField(null=True, blank=True)
    min_items = models.PositiveIntegerField(null=True, blank=True)
    max_items = models.PositiveIntegerField(null=True, blank=True)
    min_rows = models.PositiveIntegerField(null=True, blank=True)
    max_rows = models.PositiveIntegerField(null=True, blank=True)
    csv_import = models.BooleanField(default=True)
    validators = models.JSONField(
        null=True, blank=True
    )  # e.g. [{"regex": "...", "flags": ["IGNORECASE"], "message": "..."}]
    order = models.PositiveIntegerField(default=0)

    class Meta:
        """Meta class for WorkflowInput model."""

        unique_together = ("workflow", "key")
        ordering = ["order", "key"]

    def get_absolute_url(self, **kwargs):
        """Return URL to the parent workflow (no dedicated detail view)."""
        return self.workflow.get_absolute_url(**kwargs)

    def __str__(self):
        """Return string representation of the workflow input."""
        return f"{self.workflow}:{self.key}"


class WorkflowAction(BaseModel):
    """An action definition within a workflow."""

    # Nautobot 3.3's Import Objects job offers every app model by default. Actions belong to a workflow definition that the builder, YAML and Git sync write. Keep it out of bulk import.
    is_importable_model = False

    ACTION_TYPES = action_type_choices()
    PHASE_CHOICES = phase_choices()

    workflow = models.ForeignKey(Workflow, related_name="actions", on_delete=models.CASCADE)
    phase = models.CharField(max_length=20, choices=PHASE_CHOICES, default="main")
    order = models.PositiveIntegerField(default=0)
    action_type = models.CharField(max_length=20, choices=ACTION_TYPES)
    name = models.CharField(max_length=200)
    when = models.TextField(blank=True)
    block = models.CharField(max_length=120, blank=True, default="")
    block_when = models.TextField(blank=True, default="")

    # Nautobot - simplified to just reference the path
    script_path = models.CharField(max_length=255, blank=True)
    with_vars = models.JSONField(null=True, blank=True)

    # AWX
    awx_template_id = models.IntegerField(null=True, blank=True)
    awx_extra_vars = models.JSONField(null=True, blank=True)
    monitor = models.BooleanField(default=True)
    order = models.PositiveIntegerField(default=0)

    class Meta:
        """Meta class for WorkflowAction model."""

        ordering = ["phase", "order", "id"]

    def get_absolute_url(self, **kwargs):
        """Return URL to the parent workflow since WorkflowAction doesn't have its own detail view."""
        return self.workflow.get_absolute_url(**kwargs)

    def __str__(self):
        """Return string representation of the workflow action."""
        return f"{self.workflow}:{self.name}"


class WorkflowRun(BaseModel):
    """A workflow execution instance."""

    # Nautobot 3.3's Import Objects job offers every app model by default. Runs are written by the engine when a workflow is launched. Keep it out of bulk import.
    is_importable_model = False

    SCHEDULE_SOURCE_CHOICES = [
        ("", "None"),
        ("manual", "Manual Schedule"),
        ("servicenow", "ServiceNow Change Window"),
    ]

    STATUS_CHOICES = [
        ("pending", "Pending"),
        ("pending_approval", "Pending Approval"),
        ("scheduled", "Scheduled"),
        ("running", "Running"),
        ("success", "Success"),
        ("failed", "Failed"),
        ("canceled", "Canceled"),
        ("partial", "Partial"),
        ("blocked", "Blocked by freeze"),
    ]

    workflow = models.ForeignKey(Workflow, related_name="runs", on_delete=models.PROTECT)
    requested_by = models.ForeignKey(dj_settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    inputs = models.JSONField()
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="pending")
    started = models.DateTimeField(auto_now_add=True)
    finished = models.DateTimeField(null=True, blank=True)
    log = models.TextField(blank=True)
    log_index = models.JSONField(
        default=list,
        blank=True,
        help_text="Structured index of Debug Log entries (time, level, phase, step, run, start_line, end_line).",
    )
    # User-facing output captured from print() calls in executed scripts
    user_log = models.TextField(blank=True)
    phase_results = models.JSONField(
        default=dict,
        blank=True,
        help_text="Per-phase execution results and metadata for pre/main/post action orchestration",
    )

    # Actual time the user spent filling out the launch form (in seconds)
    form_duration_seconds = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Measured duration, in seconds, that the user spent filling out the workflow launch form",
    )

    # Scheduling fields
    scheduled_for = models.DateTimeField(null=True, blank=True, help_text="When this workflow is scheduled to execute")
    scheduled_job = models.ForeignKey(
        "extras.ScheduledJob",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        help_text="Associated Nautobot scheduled job for delayed execution",
    )
    schedule_source = models.CharField(max_length=32, choices=SCHEDULE_SOURCE_CHOICES, default="", blank=True)
    schedule_external_system = models.CharField(max_length=64, blank=True)
    schedule_change_ticket = models.CharField(max_length=128, blank=True)
    schedule_external_record_id = models.CharField(max_length=128, blank=True)
    schedule_window_start = models.DateTimeField(null=True, blank=True)
    schedule_window_end = models.DateTimeField(null=True, blank=True)
    schedule_last_synced = models.DateTimeField(null=True, blank=True)
    schedule_sync_error = models.TextField(blank=True)
    search_text = models.TextField(
        blank=True,
        default="",
        editable=False,
        help_text="Input values and the names of picked objects, kept for run history search.",
    )
    # Change freezes: the freeze that blocked this run, or that an override was used against.
    freeze = models.ForeignKey(
        "nautobot_workflow_engine.ChangeFreeze",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="runs",
        help_text="The change freeze that blocked this run, or that was overridden to start it.",
    )
    freeze_name = models.CharField(max_length=100, blank=True, help_text="Kept if the freeze is deleted.")
    freeze_override_by = models.ForeignKey(
        dj_settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        help_text="Who overrode a change freeze to start or schedule this run.",
    )
    freeze_override_reason = models.TextField(blank=True, help_text="The reason typed when overriding a freeze.")
    # What ran (Issues & Feedback, Q19). Set when the run is created and again when it starts
    # executing; see run_log.record_definition. Empty on runs from before 1.8.
    revision = models.ForeignKey(
        "nautobot_workflow_engine.WorkflowRevision",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="runs",
        help_text="The published revision this run used.",
    )
    revision_number = models.PositiveIntegerField(
        null=True, blank=True, help_text="The revision's number, kept if the revision is deleted."
    )
    definition_snapshot = models.JSONField(
        null=True,
        blank=True,
        help_text="A copy of the workflow definition this run used, for exact replay.",
    )

    # Debug re-runs (Issues & Feedback phase 2, PR 8). Empty/False on every normal run.
    debug_logging = models.BooleanField(
        default=False, help_text="This run writes the verbose Debug Log (a debug re-run)."
    )
    rerun_of = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="debug_reruns",
        help_text="The original run this debug re-run repeats.",
    )
    issue = models.ForeignKey(
        "nautobot_workflow_engine.WorkflowIssue",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="debug_reruns",
        help_text="The issue this debug re-run was started from.",
    )
    approval_bypassed = models.BooleanField(
        default=False, help_text="Approval was skipped because this is a debug re-run."
    )

    code_used = models.JSONField(
        null=True,
        blank=True,
        help_text="The Git commit and the repository files and AWX jobs this run used (see code_used.py).",
    )

    def save(self, *args, **kwargs):
        """Record the revision and definition on a new run (see ``run_log.record_definition``)."""
        if self._state.adding and self.workflow_id and self.definition_snapshot is None:
            from .run_log import record_definition

            record_definition(self)
        super().save(*args, **kwargs)

    def get_absolute_url(self, **kwargs):
        """Return URL to this workflow run detail."""
        from django.urls import reverse

        return reverse("plugins:nautobot_workflow_engine:workflow_run", kwargs={"pk": self.pk})

    def __str__(self):
        """Return string representation of the workflow run."""
        return f"Run {self.pk} - {self.workflow.name}"


class WorkflowRunObjectReference(BaseModel):
    """One Nautobot object a run's form picked, for "runs that used this object" lookups.

    Written from the run's ``object`` and ``multiobject`` inputs when the run is saved
    (see ``run_index.py``). It is generic on purpose: any model can be a target, so
    showing runs on another object type's page needs no schema change. There is no
    foreign key to the object itself, so history survives the object being deleted;
    ``object_display`` keeps the name it had when the run was recorded.
    """

    # Nautobot 3.3's Import Objects job offers every app model by default. Run object references are written by the engine from a run's inputs. Keep it out of bulk import.
    is_importable_model = False

    workflow_run = models.ForeignKey(WorkflowRun, related_name="object_references", on_delete=models.CASCADE)
    content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE, related_name="+")
    object_id = models.UUIDField()
    referenced_object = GenericForeignKey("content_type", "object_id")
    input_key = models.CharField(max_length=100)
    object_display = models.CharField(max_length=255, blank=True, default="")

    class Meta:
        """One row per run, input and object; indexed for lookups by object."""

        constraints = [
            models.UniqueConstraint(
                fields=["workflow_run", "input_key", "content_type", "object_id"],
                name="nwe_unique_run_object_reference",
            ),
        ]
        indexes = [models.Index(fields=["content_type", "object_id"], name="nwe_runref_object_idx")]

    def get_absolute_url(self, **kwargs):
        """Return URL to the run (no dedicated detail view)."""
        return self.workflow_run.get_absolute_url(**kwargs)

    def __str__(self):
        """Return the object's recorded name and the input that picked it."""
        return f"{self.object_display or self.object_id} ({self.input_key})"


class RunRetentionRecord(ChangeLoggedModel, BaseModel):
    """What one run history cleanup removed, kept after the runs themselves are gone.

    Written only when a cleanup actually deleted runs, so a quiet schedule adds no rows.
    It holds counts and dates, never run contents, and is in Nautobot's change log too.
    The cleanup itself lives in ``run_retention.py``.
    """

    # Nautobot 3.3's Import Objects job offers every app model by default. Cleanup records are written by the cleanup job. Keep it out of bulk import.
    is_importable_model = False

    TRIGGER_CHOICES = [("scheduled", "Scheduled"), ("manual", "Run by hand")]

    trigger = models.CharField(max_length=16, choices=TRIGGER_CHOICES, default="scheduled")
    runs_removed = models.PositiveIntegerField(default=0)
    by_status = models.JSONField(default=dict, blank=True, help_text="Runs removed, by status.")
    cutoff = models.DateTimeField(help_text="Runs that finished before this were eligible.")
    oldest_removed = models.DateTimeField(null=True, blank=True)
    newest_removed = models.DateTimeField(null=True, blank=True)
    policy = models.JSONField(default=dict, blank=True, help_text="The settings the cleanup ran with.")

    class Meta:
        """Newest first."""

        ordering = ["-created"]

    def get_absolute_url(self, **kwargs):
        """Return the Settings page, where the latest cleanup is shown (no detail view)."""
        from django.urls import reverse

        return reverse("plugins:nautobot_workflow_engine:config")

    def __str__(self):
        """Return a short summary."""
        return f"{self.runs_removed} runs removed on {self.created:%Y-%m-%d}" if self.created else "Run cleanup"


class AwxRun(BaseModel):
    """An AWX job execution record associated with a workflow run."""

    # Nautobot 3.3's Import Objects job offers every app model by default. AWX run records are written by the engine. Keep it out of bulk import.
    is_importable_model = False

    workflow_run = models.ForeignKey(WorkflowRun, related_name="awx_runs", on_delete=models.CASCADE)
    template_id = models.IntegerField()
    job_id = models.IntegerField(null=True, blank=True)
    url = models.URLField(blank=True)
    status = models.CharField(max_length=30, default="pending")
    raw = models.JSONField(null=True, blank=True)

    def get_absolute_url(self, **kwargs):
        """Return URL to the parent workflow run (no dedicated detail view)."""
        return self.workflow_run.get_absolute_url(**kwargs)

    def __str__(self):
        """Return string representation of the AWX run."""
        return f"AWX job {self.job_id or '?'} for run {self.workflow_run_id}"


class WorkflowHelper(BaseModel):
    """Store helper Python files from Git repositories for modular script support."""

    # Nautobot 3.3's Import Objects job offers every app model by default. Helper script source is synced from Git. Keep it out of bulk import.
    is_importable_model = False
    # Keep this file's Python source out of Nautobot 3.3's Export Object List job.
    is_exportable_model = False

    source_repo = models.ForeignKey("extras.GitRepository", on_delete=models.CASCADE)
    file_path = models.CharField(max_length=500)  # e.g., "scripts/utils.py"
    content = models.TextField()

    class Meta:
        """Meta class for WorkflowHelper model."""

        unique_together = ("source_repo", "file_path")

    def get_absolute_url(self, **kwargs):
        """Return URL to the source Git repository (no dedicated detail view).

        Required so Nautobot change-logging can serialize create/delete events during git sync.
        """
        return self.source_repo.get_absolute_url(**kwargs)

    def __str__(self):
        """Return string representation of the WorkflowHelper."""
        return f"{self.source_repo.name}:{self.file_path}"


class WorkflowFilterModule(BaseModel):
    """Store Jinja filter Python files synced from Git repositories."""

    # Nautobot 3.3's Import Objects job offers every app model by default. Jinja filter source is synced from Git. Keep it out of bulk import.
    is_importable_model = False
    # Keep this file's Python source out of Nautobot 3.3's Export Object List job.
    is_exportable_model = False

    source_repo = models.ForeignKey("extras.GitRepository", on_delete=models.CASCADE)
    file_path = models.CharField(max_length=500)  # e.g., "filters/networking.py"
    content = models.TextField()

    class Meta:
        """Meta class for WorkflowFilterModule model."""

        unique_together = ("source_repo", "file_path")

    def get_absolute_url(self, **kwargs):
        """Return URL to the source Git repository (no dedicated detail view).

        Required so Nautobot change-logging can serialize create/delete events during git sync.
        """
        return self.source_repo.get_absolute_url(**kwargs)

    def __str__(self):
        """Return string representation of the WorkflowFilterModule."""
        return f"{self.source_repo.name}:{self.file_path}"


FREEZE_KIND_ONE_TIME = "one_time"
FREEZE_KIND_RECURRING = "recurring"
FREEZE_KIND_CHOICES = (
    (FREEZE_KIND_ONE_TIME, "One time"),
    (FREEZE_KIND_RECURRING, "Recurring"),
)


class ChangeFreeze(ChangeLoggedModel, BaseModel):
    """A window when some or all workflows can't start, such as a holiday freeze.

    One-time freezes store absolute start and end instants. Recurring freezes store a
    local wall-clock start (date + time in ``timezone``), an RFC 5545 RRULE and a length,
    so a Friday 17:00 freeze stays at 17:00 across daylight saving changes.

    Scope: every workflow (``applies_to_all``), or any workflow whose category, tags or
    key match, minus ``excluded_workflows``. There is no per-workflow exempt flag.
    The schedule math and enforcement live in ``freezes.py``.
    """

    # Nautobot 3.3's Import Objects job offers every app model by default. Freezes are created and validated on the Change Freezes pages. Keep it out of bulk import.
    is_importable_model = False

    name = models.CharField(max_length=100, unique=True)
    message = models.TextField(
        max_length=500,
        blank=True,
        help_text="Shown on banners, the launch page and blocked runs.",
    )
    enabled = models.BooleanField(default=True)
    timezone = models.CharField(max_length=64, default="UTC", help_text="The freeze's own time zone.")
    kind = models.CharField(max_length=16, choices=FREEZE_KIND_CHOICES, default=FREEZE_KIND_ONE_TIME)
    # One time: absolute instants.
    starts_at = models.DateTimeField(null=True, blank=True)
    ends_at = models.DateTimeField(null=True, blank=True)
    # Recurring: a local wall-clock start, the rule and the length of each window.
    recur_start_date = models.DateField(null=True, blank=True, help_text="First day the rule may start on.")
    recur_start_time = models.TimeField(null=True, blank=True, help_text="Local start time of each window.")
    rrule = models.CharField(max_length=500, blank=True, help_text="RFC 5545 rule, for example FREQ=WEEKLY;BYDAY=FR")
    duration_minutes = models.PositiveIntegerField(null=True, blank=True)
    recur_until = models.DateField(null=True, blank=True, help_text="Last day a window may start on.")
    warning_lead_minutes = models.PositiveIntegerField(
        default=120,
        help_text="Show a “freeze starts soon” warning this many minutes before it starts. 0 turns it off.",
    )
    # Scope.
    applies_to_all = models.BooleanField(default=False)
    categories = models.JSONField(default=list, blank=True, help_text="Workflow categories this freeze covers.")
    match_tags = models.ManyToManyField("extras.Tag", blank=True, related_name="+")
    workflows = models.ManyToManyField(Workflow, blank=True, related_name="change_freezes")
    excluded_workflows = models.ManyToManyField(Workflow, blank=True, related_name="change_freeze_exclusions")
    created_by = models.ForeignKey(
        dj_settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )

    class Meta:
        """Freezes sort by name."""

        ordering = ("name",)

    def __str__(self):
        """Return the freeze name."""
        return self.name

    def get_absolute_url(self, api=False):
        """Return the freeze detail page."""
        from django.urls import reverse

        if api:
            return reverse("plugins-api:nautobot_workflow_engine-api:changefreeze-detail", kwargs={"pk": self.pk})
        return reverse("plugins:nautobot_workflow_engine:changefreeze", kwargs={"pk": self.pk})

    def clean(self):
        """Check the schedule, time zone and warning lead time."""
        super().clean()
        from nautobot_workflow_engine.freezes import schedule_errors

        errors = schedule_errors(self)
        if errors:
            from django.core.exceptions import ValidationError

            raise ValidationError(errors)


# Issues & Feedback. The feature is off until an admin turns it on (settings key issues_enabled).
ISSUE_KIND_PROBLEM = "problem"
ISSUE_KIND_AUTO_FAILURE = "auto_failure"
ISSUE_KIND_FEATURE_REQUEST = "feature_request"
ISSUE_KIND_QUESTION = "question"
ISSUE_KIND_CHOICES = (
    (ISSUE_KIND_PROBLEM, "Problem"),
    (ISSUE_KIND_AUTO_FAILURE, "Failed run"),
    (ISSUE_KIND_FEATURE_REQUEST, "Feature request"),
    (ISSUE_KIND_QUESTION, "Question"),
)

ISSUE_STATUS_NEW = "new"
ISSUE_STATUS_ACKNOWLEDGED = "acknowledged"
ISSUE_STATUS_IN_PROGRESS = "in_progress"
ISSUE_STATUS_FIX_PUBLISHED = "fix_published"
ISSUE_STATUS_RESOLVED = "resolved"
ISSUE_STATUS_WONT_FIX = "wont_fix"
ISSUE_STATUS_DUPLICATE = "duplicate"
ISSUE_STATUS_CHOICES = (
    (ISSUE_STATUS_NEW, "New"),
    (ISSUE_STATUS_ACKNOWLEDGED, "Acknowledged"),
    (ISSUE_STATUS_IN_PROGRESS, "In progress"),
    (ISSUE_STATUS_FIX_PUBLISHED, "Fix published"),
    (ISSUE_STATUS_RESOLVED, "Resolved"),
    (ISSUE_STATUS_WONT_FIX, "Won't fix"),
    (ISSUE_STATUS_DUPLICATE, "Duplicate"),
)
# Statuses that close an issue. Everything else is open.
ISSUE_CLOSED_STATUSES = (ISSUE_STATUS_RESOLVED, ISSUE_STATUS_WONT_FIX, ISSUE_STATUS_DUPLICATE)

ISSUE_SEVERITY_CHOICES = (
    ("low", "Low"),
    ("medium", "Medium"),
    ("high", "High"),
    ("critical", "Critical"),
)

ISSUE_LOG_SOURCE_DEBUG = "debug"
ISSUE_LOG_SOURCE_USER = "user"
ISSUE_LOG_SOURCE_CHOICES = (
    ("", "None"),
    (ISSUE_LOG_SOURCE_DEBUG, "Debug Log"),
    (ISSUE_LOG_SOURCE_USER, "User Log"),
)


class WorkflowIssue(ChangeLoggedModel, BaseModel):
    """A problem, failed run, feature request or question about a workflow, shown as WFI-<number>.

    The issue keeps a pointer into its run's log (``log_source`` with a first and last line)
    rather than a second copy of the log. ``log_excerpt_snapshot`` is a capped, redacted copy,
    filled only when the run itself is about to be deleted. ``inputs`` are stored redacted.
    Evidence is always captured on the server, never taken from the client.
    Only a person sets ``resolved``; nothing resolves an issue automatically.
    """

    # Nautobot 3.3's Import Objects job offers every app model by default. Issues are reported from the app's pages and API, which capture their evidence on the server. Keep it out of bulk import.
    is_importable_model = False

    # Filled on first save; null only until then.
    number = models.PositiveIntegerField(
        unique=True, null=True, blank=True, editable=False, help_text="Shown as WFI-<number>."
    )
    kind = models.CharField(max_length=20, choices=ISSUE_KIND_CHOICES, default=ISSUE_KIND_PROBLEM)
    status = models.CharField(max_length=20, choices=ISSUE_STATUS_CHOICES, default=ISSUE_STATUS_NEW)
    severity = models.CharField(max_length=10, choices=ISSUE_SEVERITY_CHOICES, default="medium")
    title = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    expected = models.TextField(blank=True, help_text="What the reporter expected to happen.")
    actual = models.TextField(blank=True, help_text="What happened instead.")
    # The workflow, with name and key kept if it is deleted.
    workflow = models.ForeignKey(Workflow, null=True, blank=True, on_delete=models.SET_NULL, related_name="issues")
    workflow_key = models.CharField(max_length=100, blank=True)
    workflow_name = models.CharField(max_length=200, blank=True)
    revision_number = models.PositiveIntegerField(null=True, blank=True, help_text="The revision that ran.")
    first_run = models.ForeignKey(
        WorkflowRun, null=True, blank=True, on_delete=models.SET_NULL, related_name="issues_first_seen"
    )
    last_run = models.ForeignKey(
        WorkflowRun, null=True, blank=True, on_delete=models.SET_NULL, related_name="issues_last_seen"
    )
    step_name = models.CharField(max_length=100, blank=True)
    phase = models.CharField(max_length=20, blank=True)
    error_type = models.CharField(max_length=200, blank=True)
    fingerprint = models.CharField(max_length=64, blank=True, db_index=True)
    occurrence_count = models.PositiveIntegerField(default=1)
    first_seen = models.DateTimeField(null=True, blank=True)
    last_seen = models.DateTimeField(null=True, blank=True)
    reporter = models.ForeignKey(
        dj_settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    assignee = models.ForeignKey(
        dj_settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    duplicate_of = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.SET_NULL, related_name="duplicates"
    )
    fixed_in_revision = models.PositiveIntegerField(null=True, blank=True)
    acknowledged_at = models.DateTimeField(null=True, blank=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolved_by = models.ForeignKey(
        dj_settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    inputs = models.JSONField(default=dict, blank=True, help_text="The run's inputs, redacted.")
    # Pointer into the run's log. Line numbers are 1-based and inclusive.
    log_source = models.CharField(max_length=10, choices=ISSUE_LOG_SOURCE_CHOICES, blank=True, default="")
    log_first_line = models.PositiveIntegerField(null=True, blank=True)
    log_last_line = models.PositiveIntegerField(null=True, blank=True)
    log_excerpt_snapshot = models.TextField(
        blank=True, help_text="A capped, redacted copy of the excerpt, kept only once the run is deleted."
    )

    class Meta:
        """Newest first."""

        ordering = ["-number"]
        indexes = [models.Index(fields=["status", "workflow"], name="nwe_issue_status_wf_idx")]

    def __str__(self):
        """WFI-42: title."""
        return f"{self.reference}: {self.title}" if self.number else self.title

    @property
    def reference(self):
        """The human number, for example WFI-42."""
        return f"WFI-{self.number}" if self.number else "WFI-?"

    @property
    def is_open(self):
        """True until the issue is resolved, won't fix or a duplicate."""
        return self.status not in ISSUE_CLOSED_STATUSES

    def get_absolute_url(self, api=False):
        """Return the issue detail page (or its REST URL)."""
        from django.urls import reverse

        if api:
            return reverse("plugins-api:nautobot_workflow_engine-api:workflowissue-detail", kwargs={"pk": self.pk})
        return reverse("plugins:nautobot_workflow_engine:workflowissue", kwargs={"pk": self.pk})

    def save(self, *args, **kwargs):
        """Give a new issue the next number, and keep the workflow name, key and revision."""
        if self.workflow_id and not self.workflow_key:
            self.workflow_key = self.workflow.key
            self.workflow_name = self.workflow.name
        if self.revision_number is None:
            # The revision the run used (recorded on runs since 1.8), so the bundle names what failed.
            run = self.last_run or self.first_run
            if run is not None and run.revision_number:
                self.revision_number = run.revision_number
        if self.number:
            return super().save(*args, **kwargs)
        from django.db import IntegrityError, transaction

        # Two reports at the same moment can pick the same number; the unique index catches it and we retry.
        for attempt in range(5):
            self.number = (WorkflowIssue.objects.aggregate(top=models.Max("number"))["top"] or 0) + 1
            try:
                with transaction.atomic():
                    return super().save(*args, **kwargs)
            except IntegrityError:
                if attempt == 4:
                    raise
                self.number = None
        return None


ISSUE_COMMENT_KIND_CHOICES = (
    ("comment", "Comment"),
    ("status_change", "Status change"),
    ("system", "System"),
)


class IssueComment(ChangeLoggedModel, BaseModel):
    """A comment on an issue, or a record of a status change. Together they are the issue's audit trail.

    ``author`` is empty for system entries. ``agent_name`` labels a comment an AI agent posted
    through the REST API; the person whose token it used is still the author.
    """

    # Nautobot 3.3's Import Objects job offers every app model by default. Comments are added on the issue page and API. Keep it out of bulk import.
    is_importable_model = False

    issue = models.ForeignKey(WorkflowIssue, on_delete=models.CASCADE, related_name="comments")
    author = models.ForeignKey(
        dj_settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    kind = models.CharField(max_length=20, choices=ISSUE_COMMENT_KIND_CHOICES, default="comment")
    agent_name = models.CharField(max_length=100, blank=True, help_text="Set when an AI agent posted it.")
    body = models.TextField()

    class Meta:
        """Oldest first, so the timeline reads top to bottom."""

        ordering = ["created"]

    def __str__(self):
        """Short summary."""
        return f"{self.issue.reference} {self.get_kind_display().lower()}"

    def get_absolute_url(self, **kwargs):
        """Return the issue page (comments have no page of their own)."""
        return self.issue.get_absolute_url()


class IssueOccurrence(BaseModel):
    """One repeat of an automatic issue's failure: which run, when, and on which revision.

    Light and not change-logged, because a failing schedule can add many. Only the latest
    ``MAX_OCCURRENCES_KEPT`` are kept per issue; ``WorkflowIssue.occurrence_count`` keeps the total.
    The run links are what the run history cleanup checks before deleting a run.
    """

    MAX_OCCURRENCES_KEPT = 50

    # Nautobot 3.3's Import Objects job offers every app model by default. Occurrences are written by the engine. Keep it out of bulk import.
    is_importable_model = False

    issue = models.ForeignKey(WorkflowIssue, on_delete=models.CASCADE, related_name="occurrences")
    run = models.ForeignKey(
        WorkflowRun, null=True, blank=True, on_delete=models.SET_NULL, related_name="issue_occurrences"
    )
    occurred_at = models.DateTimeField(db_index=True)
    revision_number = models.PositiveIntegerField(null=True, blank=True)

    class Meta:
        """Newest first."""

        ordering = ["-occurred_at"]

    def __str__(self):
        """WFI-42 at <time>."""
        return f"{self.issue.reference} at {self.occurred_at:%Y-%m-%d %H:%M}"


OWNER_ROLE_OWNER = "owner"
OWNER_ROLE_CHOICES = (
    (OWNER_ROLE_OWNER, "Owner"),
    ("backup", "Backup"),
    ("escalation", "Escalation"),
)


class WorkflowOwnership(ChangeLoggedModel, BaseModel):
    """A person or a group who looks after a workflow. Nautobot metadata, like tags: never in the YAML.

    Owners can read the Debug Log of their workflow's runs and see their workflow's issues, through
    the managed "Workflow Engine: Workflow owners" permission that is kept in step with these rows.
    """

    # Nautobot 3.3's Import Objects job offers every app model by default. Owners are set in the builder and the REST API. Keep it out of bulk import.
    is_importable_model = False

    workflow = models.ForeignKey(Workflow, on_delete=models.CASCADE, related_name="ownerships")
    user = models.ForeignKey(
        dj_settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.CASCADE, related_name="+"
    )
    group = models.ForeignKey("auth.Group", null=True, blank=True, on_delete=models.CASCADE, related_name="+")
    role = models.CharField(max_length=20, choices=OWNER_ROLE_CHOICES, default=OWNER_ROLE_OWNER)

    class Meta:
        """One row per person or group per workflow."""

        ordering = ["workflow", "role", "pk"]
        constraints = [
            models.CheckConstraint(
                check=(
                    models.Q(user__isnull=False, group__isnull=True) | models.Q(user__isnull=True, group__isnull=False)
                ),
                name="nwe_owner_user_xor_group",
            ),
            models.UniqueConstraint(
                fields=["workflow", "user"], condition=models.Q(user__isnull=False), name="nwe_owner_unique_user"
            ),
            models.UniqueConstraint(
                fields=["workflow", "group"], condition=models.Q(group__isnull=False), name="nwe_owner_unique_group"
            ),
        ]

    def __str__(self):
        """Who, and their role."""
        who = self.user.get_username() if self.user_id else f"group {self.group.name}"
        return f"{who} ({self.get_role_display()}) of {self.workflow}"


EMAIL_SECURITY_STARTTLS = "starttls"
EMAIL_SECURITY_CHOICES = (
    (EMAIL_SECURITY_STARTTLS, "STARTTLS"),
    ("ssl", "SSL/TLS from the start"),
    ("none", "None (plain text)"),
)

EMAIL_EVENT_NEW_REPORT = "new_report"
EMAIL_EVENT_NEW_FAILURE = "new_failure"
EMAIL_EVENT_REPEAT = "repeat"
EMAIL_EVENT_REGRESSION = "regression"
EMAIL_EVENT_ASSIGNED = "assigned"
EMAIL_EVENT_STATUS_CHANGED = "status_changed"
EMAIL_EVENT_FIX_LINKED = "fix_linked"
EMAIL_EVENT_ESCALATED = "escalated"
EMAIL_EVENT_DIGEST = "digest"
EMAIL_EVENT_TEST = "test"
# Events an issue can send. "test" is only for the Send test buttons; "digest" is for daily summaries.
EMAIL_EVENT_CHOICES = (
    (EMAIL_EVENT_NEW_REPORT, "New report"),
    (EMAIL_EVENT_NEW_FAILURE, "New failed-run issue"),
    (EMAIL_EVENT_REPEAT, "Failure seen 10 or 100 times"),
    (EMAIL_EVENT_REGRESSION, "Reopened as a regression"),
    (EMAIL_EVENT_ASSIGNED, "Assigned"),
    (EMAIL_EVENT_STATUS_CHANGED, "Status changed"),
    (EMAIL_EVENT_FIX_LINKED, "Fix linked"),
    (EMAIL_EVENT_ESCALATED, "Escalated (unacknowledged)"),
)
EMAIL_DELIVERY_EVENT_CHOICES = (
    *EMAIL_EVENT_CHOICES,
    (EMAIL_EVENT_DIGEST, "Daily digest"),
    (EMAIL_EVENT_TEST, "Test email"),
)

EMAIL_RESULT_SENT = "sent"
EMAIL_RESULT_FAILED = "failed"
EMAIL_RESULT_COOLDOWN = "cooldown"
EMAIL_RESULT_CAPPED = "capped"
EMAIL_RESULT_NO_ADDRESS = "no_address"
EMAIL_RESULT_CHOICES = (
    (EMAIL_RESULT_SENT, "Sent"),
    (EMAIL_RESULT_FAILED, "Failed"),
    (EMAIL_RESULT_COOLDOWN, "Held back: cooldown"),
    (EMAIL_RESULT_CAPPED, "Held back: hourly limit"),
    (EMAIL_RESULT_NO_ADDRESS, "Not sent: no email address"),
)


class IssueEmailChannel(ChangeLoggedModel, BaseModel):
    """A named SMTP server for Issues & Feedback email, used instead of Nautobot's own EMAIL_* settings.

    Only non-secret settings are stored here. The user name and password come from a Nautobot
    Secrets Group (Generic access, Username and Password secrets), the same way AWX credentials do.
    The Settings page picks which channel sends; ``events`` and ``min_severity`` narrow what it sends.
    """

    # Nautobot 3.3's Import Objects job offers every app model by default. Channels hold mail server settings that are tested from their own page. Keep it out of bulk import.
    is_importable_model = False

    name = models.CharField(max_length=100, unique=True)
    description = models.CharField(max_length=200, blank=True)
    enabled = models.BooleanField(default=True)
    host = models.CharField(max_length=255, help_text="The SMTP server, for example smtp.example.com.")
    port = models.PositiveIntegerField(default=587)
    security = models.CharField(max_length=10, choices=EMAIL_SECURITY_CHOICES, default=EMAIL_SECURITY_STARTTLS)
    verify_tls = models.BooleanField(
        default=True,
        help_text="Check the server's certificate. Turn off only for a test server with its own certificate.",
    )
    from_address = models.EmailField(max_length=254, help_text="The sender address, for example nautobot@example.com.")
    secrets_group = models.ForeignKey(
        "extras.SecretsGroup",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        help_text="Optional. A Secrets Group with Generic Username and Password secrets for SMTP sign-in.",
    )
    timeout_seconds = models.PositiveSmallIntegerField(default=10)
    events = models.JSONField(default=list, blank=True, help_text="Events this channel sends. Empty sends all of them.")
    min_severity = models.CharField(
        max_length=10,
        choices=(("", "Any"), *ISSUE_SEVERITY_CHOICES),
        blank=True,
        default="",
        help_text="Send only for issues at this severity or higher.",
    )

    class Meta:
        """By name."""

        ordering = ["name"]

    def __str__(self):
        """The channel's name."""
        return self.name

    def get_absolute_url(self, api=False):
        """Return the channel page (or its REST URL)."""
        from django.urls import reverse

        if api:
            return reverse("plugins-api:nautobot_workflow_engine-api:issueemailchannel-detail", kwargs={"pk": self.pk})
        return reverse("plugins:nautobot_workflow_engine:issueemailchannel", kwargs={"pk": self.pk})


class IssueDelivery(BaseModel):
    """One email the Issues feature sent, held back or failed to send: who, why and what happened.

    Not change-logged, like IssueOccurrence. Read by the hourly limit and the cooldown, and kept
    for ``retention_issue_delivery_days`` by the run history cleanup. ``error`` is redacted and short.
    """

    # Nautobot 3.3's Import Objects job offers every app model by default. Deliveries are written by the engine. Keep it out of bulk import.
    is_importable_model = False

    issue = models.ForeignKey(
        WorkflowIssue, null=True, blank=True, on_delete=models.CASCADE, related_name="email_deliveries"
    )
    created = models.DateTimeField(auto_now_add=True, db_index=True)
    event = models.CharField(max_length=20, choices=EMAIL_DELIVERY_EVENT_CHOICES)
    user = models.ForeignKey(
        dj_settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    recipient = models.CharField(max_length=254, blank=True)
    channel_name = models.CharField(max_length=100, blank=True, help_text="The channel used, or 'default'.")
    result = models.CharField(max_length=20, choices=EMAIL_RESULT_CHOICES)
    subject = models.CharField(max_length=200, blank=True)
    error = models.CharField(max_length=500, blank=True)

    class Meta:
        """Newest first."""

        ordering = ["-created"]
        verbose_name_plural = "issue deliveries"
        indexes = [models.Index(fields=["result", "created"], name="nwe_delivery_result_idx")]

    def __str__(self):
        """Event, recipient and result."""
        who = self.recipient or (self.user.get_username() if self.user_id else "nobody")
        return f"{self.get_event_display()} to {who}: {self.get_result_display()}"

    def get_absolute_url(self, api=False):
        """The email log, filtered to this issue (deliveries have no page of their own), or the REST URL."""
        from django.urls import reverse

        if api:
            return reverse("plugins-api:nautobot_workflow_engine-api:issuedelivery-detail", kwargs={"pk": self.pk})
        url = reverse("plugins:nautobot_workflow_engine:issuedelivery_list")
        return f"{url}?issue={self.issue_id}" if self.issue_id else url
