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
    default = models.JSONField(null=True, blank=True)
    depends_on = models.JSONField(default=list, blank=True)
    filter_query = models.JSONField(null=True, blank=True)
    choices = models.JSONField(null=True, blank=True)
    columns = models.JSONField(null=True, blank=True)
    visible_when = models.JSONField(null=True, blank=True)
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
