"""A run's two logs: the one way to write them, and the one rule for who may read the Debug Log.

Every line the engine adds to WorkflowRun.log (the Debug Log) or WorkflowRun.user_log
(the User Log) goes through append_log or append_user_output. Both run the text through
redaction.redact_text first, so secrets are removed before they reach the database.
tests/test_run_log.py fails if code appends to either field any other way.

Structured Debug Log lines (Issues & Feedback Phase 2 PR 7): every Debug Log entry starts with
a fixed, readable prefix (UTC ISO timestamp, level, [phase/step], run=<id>) and appends a
compact entry to WorkflowRun.log_index with its 1-indexed line range. Existing historical logs
are never rewritten; readers stay backward-compatible when log_index is empty.

Who sees the Debug Log (Issues & Feedback, Q14 and Q15): superusers and people with the
"View debug logs" permission always do. Everyone else who can see the run does only while
the debug_log_visible_to_all setting is on. It is off on new installs; upgrades from 1.7
or earlier turn it on in migration 0022, so nothing changes until an admin decides.
"""

import copy
import logging
import re
from datetime import timezone as dt_timezone

from django.utils import timezone

from . import redaction
from .settings_helpers import constance_key, get_setting, is_file_locked

logger = logging.getLogger(__name__)

APP = "nautobot_workflow_engine"
VIEW_RUN = f"{APP}.view_workflowrun"
VIEW_DEBUG_LOG = f"{APP}.view_debug_log_workflowrun"
VISIBLE_TO_ALL_SETTING = "debug_log_visible_to_all"
DEFAULT_LEVEL_SETTING = "debug_log_default_level"
DEBUG_LOG_LEVEL_NORMAL = "normal"
DEBUG_LOG_LEVEL_VERBOSE = "verbose"
DEBUG_LOG_LEVEL_CHOICES = [
    (DEBUG_LOG_LEVEL_NORMAL, "Normal"),
    (DEBUG_LOG_LEVEL_VERBOSE, "Verbose"),
]
LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")
_VALID_LEVELS = frozenset(LOG_LEVELS)
MAX_LOG_INDEX_ENTRIES = 5000
_TOKEN_SANITIZE = re.compile(r"[\s\]/|]+")
STRUCTURED_PREFIX_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z (?:DEBUG|INFO|WARNING|ERROR) \[[^\]]+\] run=\S+ \| "
)


def _join(existing, line, tidy):
    if tidy:
        # The older "a\nb".strip() style a few callers used: no blank first line.
        return f"{existing}\n{line}".strip() if existing else line
    return f"{existing or ''}\n{line}"


def _clean_token(value, default=""):
    text = _TOKEN_SANITIZE.sub("_", str(value or "").strip()).strip("_")
    return text or default


def _iso_utc(timestamp=None):
    moment = timestamp or timezone.now()
    if timezone.is_naive(moment):
        moment = moment.replace(tzinfo=dt_timezone.utc)
    else:
        moment = moment.astimezone(dt_timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def strip_log_prefix(line):
    """Remove the structured Debug Log prefix from a line if present."""
    return STRUCTURED_PREFIX_RE.sub("", line or "", count=1)


def format_log_entry(text, *, level="INFO", phase="", step="", run_id="", timestamp=None):
    """Format one Debug Log entry with its fixed prefix and return (formatted_text, metadata)."""
    norm_level = str(level or "INFO").strip().upper()
    if norm_level not in _VALID_LEVELS:
        norm_level = "INFO"
    norm_phase = _clean_token(phase, default="")
    norm_step = _clean_token(step, default="")
    norm_run = _clean_token(run_id, default="")
    ts = _iso_utc(timestamp)
    prefix = f"{ts} {norm_level} [{norm_phase or '-'}/{norm_step or '-'}] run={norm_run or '-'} | "
    body = ("" if text is None else str(text)).rstrip("\r\n")
    parts = body.split("\n")
    parts[0] = f"{prefix}{parts[0]}"
    formatted = "\n".join(parts)
    meta = {
        "time": ts,
        "level": norm_level,
        "phase": norm_phase,
        "step": norm_step,
        "run": norm_run,
    }
    return formatted, meta


def append_log(
    run,
    text,
    *,
    debug=True,
    user=False,
    tidy=False,
    level="INFO",
    phase="",
    step="",
    timestamp=None,
):
    """Add text as a new entry to the run's Debug Log and/or User Log, with secrets redacted.

    Debug Log entries get a fixed structured prefix and append a compact line-range entry to
    run.log_index (when the run object has that attribute). User Log entries stay plain.
    Only changes the instance; the caller saves. tidy drops the leading blank line when the
    log was empty. Returns the redacted message text.
    """
    extra_keys = _run_sensitive_keys(run)
    clean = redaction.redact_text("" if text is None else str(text), extra_secret_keys=extra_keys)
    if debug:
        run_id = str(run.pk) if getattr(run, "pk", None) else ""
        formatted, meta = format_log_entry(
            clean, level=level, phase=phase, step=step, run_id=run_id, timestamp=timestamp
        )
        new_log = _join(run.log, formatted, tidy)
        run.log = new_log
        if hasattr(run, "log_index"):
            entry_lines = max(1, len(formatted.splitlines()))
            end_line = len(new_log.splitlines())
            start_line = max(1, end_line - entry_lines + 1)
            index = list(run.log_index) if isinstance(run.log_index, list) else []
            index.append({**meta, "start_line": start_line, "end_line": end_line})
            if len(index) > MAX_LOG_INDEX_ENTRIES:
                index = index[-MAX_LOG_INDEX_ENTRIES:]
            run.log_index = index
    if user:
        run.user_log = _join(run.user_log, clean, tidy)
    return clean


def _run_sensitive_keys(run):
    """Return cached sensitive input keys for ``run`` without repeated DB lookups."""
    cached = getattr(run, "_sensitive_input_keys", None)
    if cached is not None:
        return cached
    keys = redaction.sensitive_input_keys(run=run)
    try:
        run._sensitive_input_keys = keys
    except Exception:  # noqa: BLE001 - immutable or slotted mocks
        pass
    return keys


def append_user_output(run, chunk):
    """Add raw script output (print()) to the User Log as it streams, with secrets redacted."""
    clean = redaction.redact_text("" if chunk is None else str(chunk), extra_secret_keys=_run_sensitive_keys(run))
    run.user_log = (run.user_log or "") + clean
    return clean


def readable_log(text):
    """A log body ready to show. Runs written before 1.8 were not redacted when written, so redact again."""
    return redaction.redact_text(text or "")


def debug_log_visible_to_all():
    """True while the setting shows the Debug Log to everyone who can see a run."""
    return bool(get_setting(VISIBLE_TO_ALL_SETTING, False))


def debug_log_default_level():
    """Return the configured default Debug Log detail level: 'normal' or 'verbose'."""
    value = str(get_setting(DEFAULT_LEVEL_SETTING, DEBUG_LOG_LEVEL_NORMAL) or DEBUG_LOG_LEVEL_NORMAL).strip().lower()
    return DEBUG_LOG_LEVEL_VERBOSE if value == DEBUG_LOG_LEVEL_VERBOSE else DEBUG_LOG_LEVEL_NORMAL


def is_verbose_debug_log(run=None):
    """True when this run should emit verbose debug details (inputs context and full step results).

    A run may force verbose logging via run.debug_logging (used by debug re-runs) or an
    ephemeral _verbose_debug_log flag.
    """
    if run is not None and (getattr(run, "debug_logging", False) or getattr(run, "_verbose_debug_log", False)):
        return True
    return debug_log_default_level() == DEBUG_LOG_LEVEL_VERBOSE


def can_see_debug_log(user, run):
    """True when user may read this run's Debug Log on the run page and its progress JSON."""
    if run is None or not getattr(user, "is_authenticated", False):
        return False
    if user.has_perm(VIEW_DEBUG_LOG, run):  # also true for superusers
        return True
    return debug_log_visible_to_all() and user.has_perm(VIEW_RUN, run)


def can_view_run_debug_log(user, run):
    """True when user may read this run's Debug Log via the structured run log API.

    Requires View runs plus either View debug logs, workflow ownership, or the
    debug_log_visible_to_all setting (superusers always pass).
    """
    if run is None or not getattr(user, "is_authenticated", False):
        return False
    if can_see_debug_log(user, run):
        return True
    if not user.has_perm(VIEW_RUN, run):
        return False
    from . import owners

    return owners.is_owner(user, run.workflow)


def current_revision(workflow):
    """The published revision a run of workflow uses right now, or None (for example a file-only workflow)."""
    if workflow is None:
        return None
    revision = getattr(workflow, "published_revision", None)
    if revision is not None:
        return revision
    from .models import WorkflowRevision

    return (
        WorkflowRevision.objects.filter(workflow=workflow, state=WorkflowRevision.STATE_PUBLISHED)
        .order_by("-number")
        .first()
    )


def record_definition(run):
    """Stamp the revision and a copy of the definition the run uses (Q19). Only changes the instance.

    Called when the run is created and again when it starts executing, because a scheduled run
    executes whatever is published by then.
    """
    workflow = run.workflow
    revision = current_revision(workflow)
    run.revision = revision
    run.revision_number = revision.number if revision is not None else None
    definition = workflow.raw_definition if workflow is not None else None
    if not definition and revision is not None:
        definition = revision.definition
    run.definition_snapshot = copy.deepcopy(definition) if definition else None


def keep_debug_log_visible_on_upgrade(apps, schema_editor):  # pylint: disable=unused-argument
    """Migration 0022: an install that already has runs keeps showing the Debug Log to everyone.

    New installs (no runs yet) keep the default, hidden. nautobot_config.py still wins when it
    sets the key. Uses the live settings store because Constance has no historical model state.
    """
    workflow_run = apps.get_model(APP, "WorkflowRun")
    if not workflow_run.objects.exists() or is_file_locked(VISIBLE_TO_ALL_SETTING):
        return False
    try:
        from constance import config

        setattr(config, constance_key(VISIBLE_TO_ALL_SETTING), True)
    except Exception:  # pylint: disable=broad-except
        logger.warning(
            "Could not keep the Debug Log visible after the upgrade; turn on “Show the Debug Log to everyone "
            "who can see a run” on the Settings page if you want the old behaviour.",
            exc_info=True,
        )
        return False
    logger.info("Existing runs found: the Debug Log stays visible to everyone who can see a run.")
    return True
