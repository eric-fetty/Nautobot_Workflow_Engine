"""The Steps panel on a run's page: what each step did, read from the stored results.

The executor keeps a run's per-step results in ``WorkflowRun.phase_results``:

    {"pre": {"executed": True, "any_failed": False, "results": {"<step name>": {...}}}, "main": {...}, ...}

A phase that is still going also carries ``"current"``, the name of the step that is
running now, and the results of the steps that already finished. This module lines those
results up with the workflow's steps and says, for each one, whether it is pending,
running, skipped, succeeded, failed or never ran. Nothing here runs a script.

Errors and outputs are shown with secret-looking values redacted, like the run's logs. The
stored results are left as they are, because later steps' conditions read them.
"""

import json
import posixpath

from .redaction import redact_text

TERMINAL_RUN_STATUSES = frozenset({"success", "failed", "partial", "canceled", "blocked"})

# (phase key in phase_results, key in the workflow definition, heading, what the phase does)
PHASES = (
    ("pre", "pre_actions", "Before", "Runs first. If a step fails, the run stops here."),
    ("main", "actions", "Main", "Runs in order. A failed step is recorded and the rest still run."),
    ("post", "post_actions", "After", "Runs last, even after a failure. A failure here doesn’t fail the run."),
)

STATE_SUCCEEDED = "succeeded"
STATE_FAILED = "failed"
STATE_SKIPPED = "skipped"
STATE_RUNNING = "running"
STATE_PENDING = "pending"
STATE_NOT_RUN = "not_run"

# state -> (label, mdi icon, CSS class on the timeline row)
STATE_META = {
    STATE_SUCCEEDED: ("Succeeded", "check", "done"),
    STATE_FAILED: ("Failed", "alert-circle-outline", "bad"),
    STATE_SKIPPED: ("Skipped", "debug-step-over", "skip"),
    STATE_RUNNING: ("Running", "loading", "run"),
    STATE_PENDING: ("Pending", "clock-outline", "pend"),
    STATE_NOT_RUN: ("Not run", "minus", "off"),
}
_STATE_BY_STATUS = {"success": STATE_SUCCEEDED, "failed": STATE_FAILED, "skipped": STATE_SKIPPED}

OUTPUT_LIMIT = 4000
INLINE_OUTPUT_LIMIT = 100


def _output_text(value):
    """Return ``(text, was_cut)`` for a step's return value, shown as plain text."""
    if value in (None, "", [], {}):
        return "", False
    if isinstance(value, str):
        text = value
    else:
        try:
            text = json.dumps(value, indent=2, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            text = str(value)
    text = redact_text(text)
    if len(text) > OUTPUT_LIMIT:
        return text[:OUTPUT_LIMIT], True
    return text, False


def _labels(workflow):
    """Map each step name to the label the builder gave it, from the published definition."""
    definition = workflow.raw_definition if isinstance(workflow.raw_definition, dict) else {}
    labels = {}
    for _phase, key, _heading, _note in PHASES:
        for item in definition.get(key) or []:
            if isinstance(item, dict) and item.get("name"):
                labels[(key, item["name"])] = item.get("label") or item["name"]
    return labels


def _what_it_runs(action):
    if action.action_type == "awx":
        return f"AWX template {action.awx_template_id}" if action.awx_template_id else "AWX job template"
    name = posixpath.basename((action.script_path or "").rstrip("/"))
    return f"Script {name}" if name else "Script"


def _why_not_run(workflow_run, phase, phase_results):
    """Say why a step in a finished run never started."""
    if workflow_run.status == "blocked":
        return "Blocked by the change freeze"
    if workflow_run.status == "canceled":
        return "The run was canceled before it started"
    pre = phase_results.get("pre") if isinstance(phase_results.get("pre"), dict) else {}
    if phase != "pre" and pre.get("any_failed"):
        return "A Before step failed, so the run stopped"
    return "Didn’t run"


def _step(
    workflow_run, phase, phase_data, action_name, label, what, when, phase_results, terminal, *, block="", block_when=""
):
    results = phase_data.get("results") if isinstance(phase_data.get("results"), dict) else {}
    result = results.get(action_name)
    error = ""
    output, cut = "", False
    reason = ""
    if isinstance(result, dict):
        state = _STATE_BY_STATUS.get(result.get("status"), STATE_FAILED if result.get("error") else STATE_SUCCEEDED)
        error = redact_text(str(result.get("error") or ""))
        output, cut = _output_text(result.get("return_value"))
        if state == STATE_SKIPPED:
            if result.get("block_skipped"):
                bname = result.get("block") or block
                reason = f"Block ‘{bname}’ condition wasn’t met" if bname else "Its block condition wasn’t met"
                when = result.get("block_when") or block_when or when
            else:
                reason = "Its condition wasn’t met"
    elif terminal:
        state = STATE_NOT_RUN
        reason = _why_not_run(workflow_run, phase, phase_results)
    elif workflow_run.status == "running" and phase_data.get("current") == action_name:
        state = STATE_RUNNING
    else:
        state = STATE_PENDING
    state_label, icon, css = STATE_META[state]
    return {
        "key": f"{phase}:{action_name}",
        "name": action_name,
        "label": label,
        "block": (result.get("block") if isinstance(result, dict) else "") or block,
        "what": what,
        "when": (when or "").strip() if state == STATE_SKIPPED else "",
        "state": state,
        "state_label": state_label,
        "icon": icon,
        "css": css,
        "reason": reason,
        "error": error,
        "output": output,
        "output_inline": bool(output) and "\n" not in output and len(output) <= INLINE_OUTPUT_LIMIT,
        "output_cut": cut,
    }


def run_step_panel(workflow_run):
    """Return the steps of a run, grouped Before / Main / After, with their states.

    The steps come from the workflow's current steps, in order. A result stored under a
    name the workflow no longer has (the workflow was edited after the run) is added at the
    end of its phase so it isn't lost.
    """
    workflow = workflow_run.workflow
    phase_results = workflow_run.phase_results if isinstance(workflow_run.phase_results, dict) else {}
    terminal = workflow_run.status in TERMINAL_RUN_STATUSES
    labels = _labels(workflow)
    actions = list(workflow.actions.all())
    phases = []
    counts = dict.fromkeys(STATE_META, 0)
    for phase, definition_key, heading, note in PHASES:
        phase_data = phase_results.get(phase) if isinstance(phase_results.get(phase), dict) else {}
        steps = []
        seen = set()
        for action in sorted((a for a in actions if a.phase == phase), key=lambda a: (a.order, a.id)):
            seen.add(action.name)
            steps.append(
                _step(
                    workflow_run,
                    phase,
                    phase_data,
                    action.name,
                    labels.get((definition_key, action.name), action.name),
                    _what_it_runs(action),
                    action.when,
                    phase_results,
                    terminal,
                    block=getattr(action, "block", "") or "",
                    block_when=getattr(action, "block_when", "") or "",
                )
            )
        stored = phase_data.get("results") if isinstance(phase_data.get("results"), dict) else {}
        for name in stored:
            if name not in seen:
                steps.append(_step(workflow_run, phase, phase_data, name, name, "", "", phase_results, terminal))
        if not steps:
            continue
        for step in steps:
            counts[step["state"]] += 1
        phases.append({"key": phase, "label": heading, "note": note, "steps": steps})
    total = sum(counts.values())
    finished = counts[STATE_SUCCEEDED] + counts[STATE_FAILED] + counts[STATE_SKIPPED]
    return {
        "phases": phases,
        "counts": counts,
        "total": total,
        "finished": finished,
        "summary": _summary(counts, total, finished),
    }


def _summary(counts, total, finished):
    if not total:
        return ""
    parts = [f"{finished} of {total} step{'' if total == 1 else 's'} finished"]
    for state, word in (
        (STATE_FAILED, "failed"),
        (STATE_SKIPPED, "skipped"),
        (STATE_RUNNING, "running"),
        (STATE_NOT_RUN, "not run"),
    ):
        if counts[state]:
            parts.append(f"{counts[state]} {word}")
    return " · ".join(parts)
