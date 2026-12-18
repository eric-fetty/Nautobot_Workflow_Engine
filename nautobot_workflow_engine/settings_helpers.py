"""Read and write the Workflow Engine settings.

Every setting can be changed on the app's Settings page (the gear next to Workflow
Engine under Installed Apps), which stores it with Nautobot's Constance config. A key
that is also set in ``PLUGINS_CONFIG`` in ``nautobot_config.py`` wins and is shown
locked on the page.
"""

import os

from django.conf import settings

APP_NAME = "nautobot_workflow_engine"

DEFAULT_MODEL_ALLOWLIST = [
    "dcim.*",
    "ipam.*",
    "circuits.*",
    "tenancy.*",
    "virtualization.*",
    "cloud.*",
    "wireless.*",
    "vpn.*",
    "load_balancers.*",
    "extras.tag",
    "extras.status",
    "extras.role",
    "extras.dynamicgroup",
]

# Object types whose detail pages show the "Workflow runs" panel, until changed on the Settings page.
DEFAULT_RUN_HISTORY_OBJECT_TYPES = ("dcim.device", "virtualization.virtualmachine")
# Apps whose models never get the panel: Django/third-party internals and this app's own models.
RUN_HISTORY_EXCLUDED_APPS = frozenset(
    {
        "admin",
        "auth",
        "contenttypes",
        "sessions",
        "constance",
        "django_celery_beat",
        "django_celery_results",
        "social_django",
        "taggit",
        "silk",
        "users",
        APP_NAME,
    }
)


def run_history_eligible_models():
    """Models that may show the "Workflow runs" panel: Nautobot object types with their own detail page.

    Read from the app registry (no database), so it can be used when the app loads to register
    one detail-page extension per model; the Settings page then picks which of them show the panel.
    """
    from django.apps import apps
    from nautobot.apps.models import OrganizationalModel, PrimaryModel

    eligible = []
    for model in apps.get_models():
        meta = model._meta
        if meta.app_label in RUN_HISTORY_EXCLUDED_APPS or meta.abstract or meta.proxy:
            continue
        if not issubclass(model, (PrimaryModel, OrganizationalModel)):
            continue
        if not hasattr(model, "get_absolute_url"):
            continue
        eligible.append(model)
    return sorted(eligible, key=lambda model: (model._meta.app_label, model._meta.model_name))


def normalize_object_type_labels(configured):
    """Return ``app_label.model`` labels, lower-cased and de-duplicated, from a stored value."""
    if configured is None:
        return []
    if isinstance(configured, str):
        configured = [item for item in configured.replace("\n", ",").split(",")]
    labels = []
    for label in configured or ():
        text = str(label).strip().lower()
        if text.count(".") == 1 and text not in labels:
            labels.append(text)
    return labels


def run_history_object_types():
    """The ``app_label.model`` labels that show the "Workflow runs" panel right now.

    Read on every page view, so a change on the Settings page applies without a restart.
    ``PLUGINS_CONFIG["nautobot_workflow_engine"]["run_history_object_types"]`` wins (and locks the
    setting on the page), like every other Workflow Engine setting.
    """
    return normalize_object_type_labels(get_setting("run_history_object_types", list(DEFAULT_RUN_HISTORY_OBJECT_TYPES)))


DEFAULTS = {
    "workflow_dir": "workflows",
    "filters_dir": "filters",
    "scripts_dir": "scripts",
    "show_disabled": False,
    "show_add_new_item": [item.strip() for item in os.getenv("SHOW_ADD_NEW_ITEM", "").split(",") if item.strip()],
    "builder_model_allowlist": list(DEFAULT_MODEL_ALLOWLIST),
    "git_committer_name": "Nautobot Workflow Engine",
    "git_committer_email": "nautobot-workflow-engine@localhost",
    "git_author_email_domain": "users.noreply.nautobot.local",
    "git_sync_interval_minutes": 5,
    "git_remote_timeout_seconds": 10,
    "git_push_lock_timeout": 300,
    "git_push_retry_backoff_minutes": [1, 5, 15, 60],
    "awx_external_integration_name": "AWX",
    "awx_poll_seconds": 5,
    "run_history_object_types": list(DEFAULT_RUN_HISTORY_OBJECT_TYPES),
    "debug_log_visible_to_all": False,
    "debug_log_default_level": "normal",
    "run_retention_enabled": False,
    "run_retention_age": 365,
    "run_retention_unit": "days",
    "run_retention_statuses": ["success", "canceled", "blocked"],
    "run_retention_keep_latest": 0,
    "retention_keep_open_issue_runs": True,
    "retention_open_issue_hold_days": 0,
    "retention_issue_delivery_days": 90,
    "retention_closed_issue_days": 0,
    "issues_enabled": False,
    "issues_allow_feature_requests": True,
    "issues_log_excerpt_lines": 200,
    "issues_user_reports_per_hour": 10,
    "issues_auto_report_enabled": False,
    "issues_auto_report_statuses": ["failed", "partial"],
    "issues_email_enabled": False,
    "issues_email_channel": "default",
    "issues_email_detail": "summary",
    "issues_email_link_base": "",
    "issues_notify_cooldown_minutes": 60,
    "issues_max_emails_per_hour": 30,
    "issues_digest_enabled": False,
    "issues_digest_hour": 8,
    "issues_escalate_after_hours": 0,
}

# Label, help text and the group each setting is shown in on the Settings page.
SETTING_META = {
    "workflow_dir": ("Workflows folder", "Folder in each repository that holds the workflow files.", "repository"),
    "filters_dir": ("Filters folder", "Folder in each repository that holds custom template filters.", "repository"),
    "scripts_dir": (
        "Scripts folder",
        "Folder in each repository that holds the scripts workflow steps can run. New scripts from the builder are saved here.",
        "repository",
    ),
    "show_disabled": (
        "Show switched-off workflows",
        "List workflows that are switched off as well, so people can see them but not run them.",
        "builder",
    ),
    "show_add_new_item": (
        "Offer “Create new” for",
        "Object types whose pickers on the run form start with a “Create new” choice.",
        "builder",
    ),
    "builder_model_allowlist": (
        "Object types the builder offers",
        "One per line. Use app.model, or app.* for a whole app, for example dcim.* or extras.tag. Leave empty for the usual set.",
        "builder",
    ),
    "git_committer_name": (
        "Committer name",
        "Name shown as the committer on changes published to Git. The author is always the person who published.",
        "publishing",
    ),
    "git_committer_email": (
        "Committer email",
        "Email shown as the committer on changes published to Git.",
        "publishing",
    ),
    "git_author_email_domain": (
        "Author email domain",
        "Used to make an author email for people who have no email address in Nautobot.",
        "publishing",
    ),
    "git_sync_interval_minutes": (
        "Check repositories every (minutes)",
        "How often Nautobot checks repositories for new changes and retries publishes that are waiting.",
        "publishing",
    ),
    "git_remote_timeout_seconds": (
        "Give up reaching a repository after (seconds)",
        "How long to wait for a repository server before saying it can't be reached.",
        "publishing",
    ),
    "git_push_lock_timeout": (
        "Longest a publish may take (seconds)",
        "A publish that takes longer is treated as stuck, so the next one can go ahead.",
        "publishing",
    ),
    "git_push_retry_backoff_minutes": (
        "Retry a waiting publish after (minutes)",
        "Comma-separated waits between retries when the repository can't be reached, for example 1, 5, 15, 60.",
        "publishing",
    ),
    "awx_external_integration_name": (
        "AWX connection",
        "The External Integration used for steps that run AWX job templates.",
        "awx",
    ),
    "awx_poll_seconds": ("Check AWX jobs every (seconds)", "How often a running AWX job is checked.", "awx"),
    "run_history_object_types": (
        "Show “Workflow runs” on",
        "Object types whose pages list the workflow runs that used the object. Changes apply straight away.",
        "runs",
    ),
    "debug_log_visible_to_all": (
        "Show the Debug Log to everyone who can see a run",
        "Off on new installs: only superusers and people with the “View debug logs” permission see a run's "
        "Debug Log. Everyone still sees the User Log. Upgrades from 1.7 or earlier start with this on, so nothing "
        "changes until you decide.",
        "runs",
    ),
    "debug_log_default_level": (
        "Default Debug Log detail",
        "Normal omits the verbose inputs dump and full step results on regular runs (failures and tracebacks "
        "are always kept). Verbose logs full redacted inputs and step results on every run.",
        "runs",
    ),
    "run_retention_enabled": (
        "Delete old runs automatically",
        "Off by default. When on, a daily job deletes finished runs older than the age below, with their logs. "
        "Runs that are running, pending, waiting for approval or scheduled are never deleted.",
        "retention",
    ),
    "run_retention_age": (
        "Delete runs older than",
        "How long a finished run is kept. At least 7 days.",
        "retention",
    ),
    "run_retention_unit": ("Unit", "Days, weeks or calendar months.", "retention"),
    "run_retention_statuses": (
        "Delete runs that ended as",
        "Only runs with these results are deleted. Keep Failed and Partial runs longer by leaving them unticked.",
        "retention",
    ),
    "run_retention_keep_latest": (
        "Always keep the newest runs of each workflow",
        "Per workflow, this many of the most recent runs are kept however old they are. 0 turns it off.",
        "retention",
    ),
    "retention_keep_open_issue_runs": (
        "Keep runs that open issues point to",
        "While Issues & Feedback is on, the cleanup skips runs linked to an issue that is still open (its first or "
        "last run, or one of its repeats). Once the issue is closed, the run follows the normal rules.",
        "retention",
    ),
    "retention_open_issue_hold_days": (
        "Longest time to keep them (days)",
        "A run linked to an open issue is still deleted once it is this many days old, so an issue left open for "
        "ever can't keep runs for ever. 0 means no limit.",
        "retention",
    ),
    "retention_issue_delivery_days": (
        "Keep the issue email log (days)",
        "While the cleanup is on, entries in the Issues & Feedback email log older than this are deleted. "
        "0 keeps them.",
        "retention",
    ),
    "retention_closed_issue_days": (
        "Delete closed issues after (days)",
        "While the cleanup is on, issues that were resolved, marked won't fix or duplicate this many days ago are "
        "deleted with their comments. 0, the default, keeps them.",
        "retention",
    ),
    "issues_enabled": (
        "Turn on Issues & Feedback",
        "Off by default. When on, people with the Issues permissions can report problems, see issues and triage "
        "them, and agents can read issue bundles through the REST API. Nothing is sent outside Nautobot.",
        "issues",
    ),
    "issues_allow_feature_requests": (
        "Accept feature requests",
        "Offer “Feature request” alongside “Problem” and “Question” when someone reports an issue.",
        "issues",
    ),
    "issues_log_excerpt_lines": (
        "Log lines shown on an issue",
        "How many lines of the run's Debug Log an issue shows, for people allowed to see it. 0 shows none. Up to 2000.",
        "issues",
    ),
    "issues_user_reports_per_hour": (
        "Reports one person can send per hour",
        "Stops a runaway script or a stuck button from filling the list. Counted per person, for the form and the "
        "REST API. 0 means no limit.",
        "issues",
    ),
    "issues_auto_report_enabled": (
        "Report failed runs automatically",
        "Off by default. When on, a run that ends with one of the results below opens an issue, or adds a repeat to "
        "the open issue with the same failure, so ten identical failures are one issue with a count.",
        "issues",
    ),
    "issues_auto_report_statuses": (
        "Runs that count as failed",
        "Which run results open or update an issue.",
        "issues",
    ),
    "issues_email_enabled": (
        "Send email notifications",
        "Off by default. Emails workflow owners about new reports and failures, assignees when they are given an "
        "issue, and reporters when their issue's status changes. Emails carry a link, never log lines.",
        "email",
    ),
    "issues_email_channel": (
        "Send email through",
        "Nautobot's mail settings (EMAIL_HOST and the related settings in nautobot_config.py), or an email "
        "channel with its own SMTP server.",
        "email",
    ),
    "issues_email_detail": (
        "Email detail",
        "Summary sends the title, workflow, counts and a link. Full adds the description, the failing step and "
        "the error type. Log lines and inputs are never emailed.",
        "email",
    ),
    "issues_email_link_base": (
        "Address of this Nautobot",
        "Used to make full links in emails, for example https://nautobot.example.com. Left empty, emails give "
        "the path to the issue only.",
        "email",
    ),
    "issues_notify_cooldown_minutes": (
        "Quiet time per issue (minutes)",
        "After an email about an issue, the same kind of email about it isn't sent to the same person again "
        "for this long. 0 turns it off.",
        "email",
    ),
    "issues_max_emails_per_hour": (
        "Most emails per hour",
        "A limit for the whole feature, so a storm of failures can't flood anyone's inbox. Emails over it are "
        "held back and rolled into the daily digest when enabled. 0 means no limit.",
        "email",
    ),
    "issues_digest_enabled": (
        "Send a daily issue digest",
        "Off by default. Sends one daily summary email per workflow owner with open and new issues plus any "
        "alerts held back by the hourly limit. Skips owners with no open issues.",
        "email",
    ),
    "issues_digest_hour": (
        "Daily digest hour (0–23)",
        "Hour of the day (24-hour clock in Nautobot's server time) when the daily digest job runs. Default is 8.",
        "email",
    ),
    "issues_escalate_after_hours": (
        "Escalate unacknowledged issues after (hours)",
        "0 turns escalation off. When set, open issues still in New status after this many hours are escalated "
        "once to the workflow's escalation contacts (falling back to owners, then backups).",
        "email",
    ),
}

SETTING_GROUPS = (
    ("repository", "Repository folders"),
    ("builder", "Builder and run form"),
    ("publishing", "Publishing to Git"),
    ("awx", "AWX"),
    ("runs", "Run history"),
    ("retention", "Run history cleanup"),
    ("issues", "Issues & Feedback"),
    ("email", "Email notifications"),
)

# Tabs on the Settings page: (slug used in ?tab=, label, setting groups shown on it), in page order.
SETTINGS_TABS = (
    ("general", "General", ("repository", "builder")),
    ("publishing", "Publishing", ("publishing",)),
    ("runs", "Runs", ("awx", "runs")),
    ("cleanup", "Cleanup", ("retention",)),
    ("issues", "Issues & Feedback", ("issues",)),
    ("email", "Email", ("email",)),
)
SETTINGS_TAB_SLUGS = tuple(slug for slug, _, _ in SETTINGS_TABS)


SETTING_KEYS = tuple(SETTING_META)

FILE_OVERRIDE_HELP = "Set in nautobot_config.py, so it can't be changed here."


def constance_key(key):
    """Return the Constance attribute name for an app setting."""
    return f"{APP_NAME}__{key}"


def is_file_locked(key):
    """True when ``key`` is set in ``PLUGINS_CONFIG``, which then wins over the Settings page."""
    return key in (settings.PLUGINS_CONFIG.get(APP_NAME) or {})


def get_setting(key, fallback=None):
    """Return one setting: ``PLUGINS_CONFIG`` first, then the Settings page, then the default."""
    plugin_config = settings.PLUGINS_CONFIG.get(APP_NAME) or {}
    if key in plugin_config:
        return plugin_config[key]
    if key in DEFAULTS:
        try:
            from constance import config

            return getattr(config, constance_key(key))
        except Exception:  # pylint: disable=broad-except
            # The Constance table may not exist yet, for example during the first migrate.
            return DEFAULTS[key]
    return fallback


def content_type_setting_value(content_type):
    """Return the stored value for a ContentType, ``app_label.model``."""
    return f"{content_type.app_label}.{content_type.model}"


def content_type_matches(content_type, configured):
    """True when a ContentType is listed, by ``app_label.model`` or ``app_label.<verbose name>``."""
    labels = {str(item).strip().lower() for item in (configured or []) if str(item).strip()}
    if not labels:
        return False
    return bool(
        {content_type_setting_value(content_type).lower(), f"{content_type.app_label}.{content_type.name}".lower()}
        & labels
    )


def apply_git_sync_interval(minutes):
    """Point the Git sync schedule at a new interval. Returns True when it changed."""
    from nautobot.extras.models import ScheduledJob

    from .signals import GIT_SCHEDULE_NAME, git_sync_crontab

    crontab = git_sync_crontab(minutes)
    changed = False
    # save() rather than update(), so the scheduler notices the change.
    for scheduled in ScheduledJob.objects.filter(name=GIT_SCHEDULE_NAME).exclude(crontab=crontab):
        scheduled.crontab = crontab
        scheduled.save()
        changed = True
    return changed


MAX_ISSUE_LOG_EXCERPT_LINES = 2000


def issues_enabled():
    """True when an admin has turned Issues & Feedback on. Read on every request, so no restart is needed."""
    return bool(get_setting("issues_enabled", False))


MAX_ISSUE_REPORTS_PER_HOUR = 1000


def issue_reports_per_hour():
    """Reports one person may send per hour; 0 means no limit."""
    try:
        value = int(get_setting("issues_user_reports_per_hour", DEFAULTS["issues_user_reports_per_hour"]))
    except (TypeError, ValueError):
        value = DEFAULTS["issues_user_reports_per_hour"]
    return max(0, min(value, MAX_ISSUE_REPORTS_PER_HOUR))


def issue_log_excerpt_lines():
    """Lines of log an issue shows, between 0 and ``MAX_ISSUE_LOG_EXCERPT_LINES``."""
    try:
        value = int(get_setting("issues_log_excerpt_lines", DEFAULTS["issues_log_excerpt_lines"]))
    except (TypeError, ValueError):
        value = DEFAULTS["issues_log_excerpt_lines"]
    return max(0, min(value, MAX_ISSUE_LOG_EXCERPT_LINES))


AUTO_REPORT_STATUS_CHOICES = (("failed", "Failed"), ("partial", "Partial"))
MAX_ISSUE_HOLD_DAYS = 3660


def auto_report_statuses():
    """Run results that open or update an automatic issue (only failed and partial are allowed)."""
    configured = get_setting("issues_auto_report_statuses", DEFAULTS["issues_auto_report_statuses"])
    if isinstance(configured, str):
        configured = configured.replace("\n", ",").split(",")
    wanted = {str(item).strip().lower() for item in (configured or ())}
    return tuple(value for value, _label in AUTO_REPORT_STATUS_CHOICES if value in wanted)


def auto_report_enabled():
    """True when Issues & Feedback and its automatic reports are both on."""
    return issues_enabled() and bool(get_setting("issues_auto_report_enabled", False))


EMAIL_DETAIL_CHOICES = (("summary", "Summary"), ("full", "Full"))
EMAIL_CHANNEL_DEFAULT = "default"
MAX_NOTIFY_COOLDOWN_MINUTES = 10080
MAX_EMAILS_PER_HOUR = 1000
MAX_ESCALATE_AFTER_HOURS = 7200
MAX_RETENTION_ISSUE_DAYS = 3660


def _bounded_int(key, low, high):
    try:
        value = int(get_setting(key, DEFAULTS[key]))
    except (TypeError, ValueError):
        value = DEFAULTS[key]
    return max(low, min(value, high))


def issue_email_enabled():
    """True when Issues & Feedback and its email notifications are both on."""
    return issues_enabled() and bool(get_setting("issues_email_enabled", False))


def issue_email_channel_name():
    """``"default"`` for Nautobot's EMAIL_* settings, or the name of an email channel."""
    return str(get_setting("issues_email_channel", EMAIL_CHANNEL_DEFAULT) or EMAIL_CHANNEL_DEFAULT).strip()


def issue_email_full_detail():
    """True when emails should carry the description, failing step and error type too."""
    return str(get_setting("issues_email_detail", "summary")).strip().lower() == "full"


def issue_email_link_base():
    """The configured site address without a trailing slash, or ''."""
    return str(get_setting("issues_email_link_base", "") or "").strip().rstrip("/")


def issue_notify_cooldown_minutes():
    """Per issue, event and person; 0 turns it off."""
    return _bounded_int("issues_notify_cooldown_minutes", 0, MAX_NOTIFY_COOLDOWN_MINUTES)


def issue_max_emails_per_hour():
    """Emails the whole feature may send per hour; 0 means no limit."""
    return _bounded_int("issues_max_emails_per_hour", 0, MAX_EMAILS_PER_HOUR)


def issue_digest_enabled():
    """True when Issues & Feedback, email notifications, and daily digests are all on."""
    return issue_email_enabled() and bool(get_setting("issues_digest_enabled", False))


def issue_digest_hour():
    """Hour of day (0..23) when the daily digest job runs."""
    return _bounded_int("issues_digest_hour", 0, 23)


def issue_escalate_after_hours():
    """Hours before an unacknowledged issue is escalated; 0 turns escalation off."""
    return _bounded_int("issues_escalate_after_hours", 0, MAX_ESCALATE_AFTER_HOURS)


def issue_escalation_enabled():
    """True when Issues & Feedback is on and an escalation threshold is configured."""
    return issues_enabled() and issue_escalate_after_hours() > 0


def issue_cleanup_days():
    """``(delivery_days, closed_issue_days)`` for the run history cleanup; 0 keeps them."""
    return (
        _bounded_int("retention_issue_delivery_days", 0, MAX_RETENTION_ISSUE_DAYS),
        _bounded_int("retention_closed_issue_days", 0, MAX_RETENTION_ISSUE_DAYS),
    )


def open_issue_hold():
    """``(on, days)`` for the retention hold on runs of open issues. Off while Issues & Feedback is off."""
    on = issues_enabled() and bool(get_setting("retention_keep_open_issue_runs", True))
    try:
        days = int(get_setting("retention_open_issue_hold_days", DEFAULTS["retention_open_issue_hold_days"]))
    except (TypeError, ValueError):
        days = DEFAULTS["retention_open_issue_hold_days"]
    return on, max(0, min(days, MAX_ISSUE_HOLD_DAYS))
