"""A run's two logs: the one way to write them, and the one rule for who may read the Debug Log.

Every line the engine adds to ``WorkflowRun.log`` (the Debug Log) or ``WorkflowRun.user_log``
(the User Log) goes through ``append_log`` or ``append_user_output``. Both run the text through
``redaction.redact_text`` first, so secrets are removed before they reach the database.
``tests/test_run_log.py`` fails if code appends to either field any other way.

Who sees the Debug Log (Issues & Feedback, Q14 and Q15): superusers and people with the
"View debug logs" permission always do. Everyone else who can see the run does only while
the ``debug_log_visible_to_all`` setting is on. It is off on new installs; upgrades from 1.7
or earlier turn it on in migration 0022, so nothing changes until an admin decides.
"""

import copy
import logging

from . import redaction
from .settings_helpers import constance_key, get_setting, is_file_locked

logger = logging.getLogger(__name__)

APP = "nautobot_workflow_engine"
VIEW_RUN = f"{APP}.view_workflowrun"
VIEW_DEBUG_LOG = f"{APP}.view_debug_log_workflowrun"
VISIBLE_TO_ALL_SETTING = "debug_log_visible_to_all"


def _join(existing, line, tidy):
    if tidy:
        # The older "a\nb".strip() style a few callers used: no blank first line.
        return f"{existing}\n{line}".strip() if existing else line
    return f"{existing or ''}\n{line}"


def append_log(run, text, *, debug=True, user=False, tidy=False):
    """Add ``text`` as a new line to the run's Debug Log and/or User Log, with secrets redacted.

    Only changes the instance; the caller saves. ``tidy`` drops the leading blank line when the
    log was empty. Returns the redacted text.
    """
    clean = redaction.redact_text("" if text is None else str(text))
    if debug:
        run.log = _join(run.log, clean, tidy)
    if user:
        run.user_log = _join(run.user_log, clean, tidy)
    return clean


def append_user_output(run, chunk):
    """Add raw script output (print()) to the User Log as it streams, with secrets redacted."""
    clean = redaction.redact_text("" if chunk is None else str(chunk))
    run.user_log = (run.user_log or "") + clean
    return clean


def readable_log(text):
    """A log body ready to show. Runs written before 1.8 were not redacted when written, so redact again."""
    return redaction.redact_text(text or "")


def debug_log_visible_to_all():
    """True while the setting shows the Debug Log to everyone who can see a run."""
    return bool(get_setting(VISIBLE_TO_ALL_SETTING, False))


def can_see_debug_log(user, run):
    """True when ``user`` may read this run's Debug Log on the run page and its progress JSON."""
    if run is None or not getattr(user, "is_authenticated", False):
        return False
    if user.has_perm(VIEW_DEBUG_LOG, run):  # also true for superusers
        return True
    return debug_log_visible_to_all() and user.has_perm(VIEW_RUN, run)


def current_revision(workflow):
    """The published revision a run of ``workflow`` uses right now, or None (for example a file-only workflow)."""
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

    New installs (no runs yet) keep the default, hidden. ``nautobot_config.py`` still wins when it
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
