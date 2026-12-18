"""App declaration for nautobot_workflow_engine."""

# Metadata is inherited from Nautobot. If not including Nautobot in the environment, this should be added
import re
from importlib import metadata
from pathlib import Path

from nautobot.apps import ConstanceConfigItem, NautobotAppConfig

from .settings_helpers import DEFAULTS as _SETTING_DEFAULTS
from .settings_helpers import SETTING_META as _SETTING_META


def _package_version():
    """Return the package version for Installed Apps and similar surfaces.

    Prefer ``pyproject.toml`` when running from a source checkout (including the
    Docker ``/source`` volume mount). Editable installs keep a stale
    ``*.dist-info`` Version until ``poetry install`` / image rebuild, which would
    otherwise show the wrong version in Nautobot's Installed Apps list.
    """
    pyproject = Path(__file__).resolve().parent.parent / "pyproject.toml"
    if pyproject.is_file():
        match = re.search(
            r'(?m)^version\s*=\s*["\']([^"\']+)["\']',
            pyproject.read_text(encoding="utf-8"),
        )
        if match:
            return match.group(1)
    return metadata.version(__name__)


__version__ = _package_version()

_CONSTANCE_FIELD_TYPES = {
    "show_disabled": bool,
    "awx_poll_seconds": int,
    "git_sync_interval_minutes": int,
    "git_remote_timeout_seconds": int,
    "git_push_lock_timeout": int,
    "show_add_new_item": "optional_json_field",
    "builder_model_allowlist": "optional_json_field",
    "git_push_retry_backoff_minutes": "optional_json_field",
    "run_history_object_types": "optional_json_field",
    "debug_log_visible_to_all": bool,
    "run_retention_enabled": bool,
    "run_retention_age": int,
    "run_retention_keep_latest": int,
    "run_retention_statuses": "optional_json_field",
    "issues_enabled": bool,
    "issues_allow_feature_requests": bool,
    "issues_log_excerpt_lines": int,
    "issues_user_reports_per_hour": int,
    "issues_auto_report_enabled": bool,
    "issues_auto_report_statuses": "optional_json_field",
    "retention_keep_open_issue_runs": bool,
    "retention_open_issue_hold_days": int,
    "retention_issue_delivery_days": int,
    "retention_closed_issue_days": int,
    "issues_email_enabled": bool,
    "issues_notify_cooldown_minutes": int,
    "issues_max_emails_per_hour": int,
    "issues_digest_enabled": bool,
    "issues_digest_hour": int,
    "issues_escalate_after_hours": int,
}


class WorkflowEngineConfig(NautobotAppConfig):
    """App configuration for the nautobot_workflow_engine app."""

    name = "nautobot_workflow_engine"
    verbose_name = "Workflow Engine"
    version = __version__
    author = "Eric Fetty"
    description = "General-purpose workflow engine for Nautobot"
    base_url = "workflow-engine"
    required_settings = []
    # Every runtime setting is on the Settings page (Constance). Keys listed in
    # constance_config are not copied into PLUGINS_CONFIG, so setting one in
    # nautobot_config.py is an explicit override that locks it on the page.
    default_settings = {"allow_db_only_workflows": True}
    constance_config = {
        key: ConstanceConfigItem(
            default=_SETTING_DEFAULTS[key],
            help_text=_SETTING_META[key][1],
            field_type=_CONSTANCE_FIELD_TYPES.get(key, str),
        )
        for key in _SETTING_META
    }
    caching_config = {}
    config_view_name = "plugins:nautobot_workflow_engine:config"
    docs_view_name = "plugins:nautobot_workflow_engine:docs"
    searchable_models = ["workflow", "workflowrun"]

    def ready(self):
        """Connect database-ready handlers after the app is fully loaded."""
        super().ready()
        from django.db.models.signals import post_delete, post_init, post_migrate, post_save, pre_delete
        from nautobot.apps import nautobot_database_ready

        from .auto_report import remember_status, report_on_save, snapshot_before_delete
        from .default_permissions import ensure_default_permissions, ensure_issue_permissions
        from .models import WorkflowOwnership, WorkflowRun
        from .owners import owners_changed
        from .run_index import reindex_on_save, remember_inputs
        from .signals import enable_required_jobs

        post_init.connect(remember_inputs, sender=WorkflowRun, dispatch_uid="nwe_run_index_remember")
        post_save.connect(reindex_on_save, sender=WorkflowRun, dispatch_uid="nwe_run_index_save")
        # Issues & Feedback: automatic issues (own switch, off by default) and kept excerpts.
        post_init.connect(remember_status, sender=WorkflowRun, dispatch_uid="nwe_auto_report_remember")
        post_save.connect(report_on_save, sender=WorkflowRun, dispatch_uid="nwe_auto_report_save")
        pre_delete.connect(snapshot_before_delete, sender=WorkflowRun, dispatch_uid="nwe_issue_snapshot")
        post_delete.connect(owners_changed, sender=WorkflowOwnership, dispatch_uid="nwe_owners_changed")

        nautobot_database_ready.connect(enable_required_jobs, sender=self)
        nautobot_database_ready.connect(ensure_default_permissions, sender=self)
        # nautobot_database_ready fires from nautobot.core's post_migrate, before Django has
        # created this app's content types on a fresh database, so the permissions would only
        # appear on a second migrate. Run again once this app's own post_migrate has them.
        post_migrate.connect(ensure_default_permissions, sender=self, dispatch_uid="nwe_default_permissions")
        # Issues & Feedback permissions exist only once the feature has been turned on.
        nautobot_database_ready.connect(ensure_issue_permissions, sender=self, dispatch_uid="nwe_issue_permissions")


config = WorkflowEngineConfig  # pylint:disable=invalid-name
