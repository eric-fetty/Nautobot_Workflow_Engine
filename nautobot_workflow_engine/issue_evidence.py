"""What the server records when someone reports a problem with a run.

Everything here is captured on the server from the run itself. The report form and the REST API
never accept inputs, step names, errors or log positions from the person reporting, so a report
cannot be forged. Nothing here opens a network connection.

What is recorded:
- the run, its workflow and the revision it ran (``WorkflowRun.revision_number``);
- the first failed step: its phase and name (from the step results the run page already shows);
- the run's inputs, redacted, within a size cap;
- a pointer into the run's Debug Log (``log_source``, ``log_first_line``, ``log_last_line``).
  No log text is copied. People who may see Debug Logs read the lines through the pointer on the
  issue page; everyone else sees only that lines exist.

Debug Log access: the pointer says where the lines are, nothing more. The one thing that is read
out of the log, the exception class name (``error_type``), is stored only when the reporter may
see Debug Logs, so a person without "View debug logs" never gets log content onto an issue.
"""

import json
import re
from datetime import timedelta

from django.utils import timezone

from . import redaction, run_log
from .models import ISSUE_LOG_SOURCE_DEBUG, WorkflowIssue
from .settings_helpers import issue_log_excerpt_lines, issue_reports_per_hour

MAX_INPUTS_BYTES = 32_000
# A deleted run leaves at most this much of its excerpt on each issue.
MAX_SNAPSHOT_BYTES = 64_000
PHASE_ORDER = ("pre", "main", "post")
_NOT_FAILED = frozenset({"success", "skipped", "pending", "running"})
# The last line of a Python traceback: "ValueError: VLAN 4100 is outside 1-4094" or "KeyError".
_EXCEPTION_LINE = re.compile(r"^(?P<name>[A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception|Exit|Interrupt|Warning))(?::|$)")


class ReportLimitReached(Exception):
    """The person has already sent as many reports as the hourly limit allows."""

    def __init__(self, limit):
        """Keep the limit and word the message."""
        self.limit = limit
        super().__init__(
            f"You have sent {limit} report{'s' if limit != 1 else ''} in the last hour, which is the limit. "
            "Please try again a little later."
        )


def check_report_limit(user):
    """Raise ``ReportLimitReached`` when ``user`` has used up this hour's reports. 0 in settings means no limit."""
    limit = issue_reports_per_hour()
    if not limit or not getattr(user, "is_authenticated", False):
        return
    since = timezone.now() - timedelta(hours=1)
    if WorkflowIssue.objects.filter(reporter=user, created__gte=since).count() >= limit:
        raise ReportLimitReached(limit)


def failing_step(run):
    """``(phase, step name, result)`` of the first step that failed, or None."""
    results = run.phase_results if isinstance(getattr(run, "phase_results", None), dict) else {}
    for phase in PHASE_ORDER:
        steps = (results.get(phase) or {}).get("results") if isinstance(results.get(phase), dict) else None
        for name, result in (steps or {}).items():
            if not isinstance(result, dict):
                continue
            status = str(result.get("status") or "")
            if status in _NOT_FAILED:
                continue
            if status == "failed" or result.get("error"):
                return phase, str(name), result
    return None


def _range_from_index(total_lines, limit, phase, step, log_index):
    """Use structured WorkflowRun.log_index entries to pinpoint the exact line range for a failure."""
    if not isinstance(log_index, list) or not log_index:
        return None
    valid = []
    for entry in log_index:
        if not isinstance(entry, dict):
            continue
        try:
            start = max(1, int(entry.get("start_line") or 0))
            end = min(total_lines, int(entry.get("end_line") or 0))
        except (TypeError, ValueError):
            continue
        if 1 <= start <= end <= total_lines:
            valid.append((entry, start, end))
    if not valid:
        return None
    if step:
        matches = [
            idx
            for idx, (e, _s, _e) in enumerate(valid)
            if e.get("step") == step and (not phase or e.get("phase") == phase)
        ]
        if not matches and phase:
            matches = [idx for idx, (e, _s, _e) in enumerate(valid) if e.get("step") == step]
        if matches:
            last_idx = matches[-1]
            first_idx = last_idx
            while first_idx > 0 and valid[first_idx - 1][0].get("step") == step:
                if phase and valid[first_idx - 1][0].get("phase") not in (phase, ""):
                    break
                first_idx -= 1
            block_start = valid[first_idx][1]
            block_end = valid[last_idx][2]
            return max(block_start, block_end - limit + 1), block_end
    else:
        for entry, start, end in reversed(valid):
            if str(entry.get("level") or "").upper() == "ERROR":
                return max(start, end - limit + 1), end
    return None


def log_range(log_text, limit, phase="", step="", log_index=None):
    """The 1-based, inclusive (first, last) lines of the log that explain a failure, or None.

    When log_index is populated, returns the exact lines for the failing step/phase (or the last
    ERROR entry when no step failed), capped to limit. Falls back to the text-based heuristic for
    older unstructured runs (log_index empty).
    """
    lines = (log_text or "").splitlines()
    if not lines or limit <= 0:
        return None
    indexed = _range_from_index(len(lines), limit, phase, step, log_index)
    if indexed is not None:
        return indexed
    stripped = [run_log.strip_log_prefix(line) for line in lines]
    start = None
    if step:
        name = re.escape(step)
        # A step that failed before it started (its "when" condition raised) has no "Starting action" line.
        for pattern in (rf"^\[{re.escape(phase)}\] Starting action '{name}'", rf"Action '{name}' failed"):
            for index in range(len(stripped) - 1, -1, -1):
                if re.search(pattern, stripped[index]):
                    start = index
                    break
            if start is not None:
                break
    if start is not None:
        end = len(stripped) - 1
        for index in range(start + 1, len(stripped)):
            if re.match(r"^\[[a-z]+\] Starting action '", stripped[index]):
                end = index - 1
                break
    else:
        for index in range(len(stripped) - 1, -1, -1):
            if stripped[index].startswith("ERROR:"):
                start = index
                break
        if start is None:
            return None
        end = len(stripped) - 1
    last = end + 1
    return max(1, last - limit + 1), last


def error_type_from_log(log_text, first, last):
    """The exception class named by the last traceback in lines ``first``..``last``, or ''."""
    lines = (log_text or "").splitlines()[first - 1 : last]
    for line in reversed(lines):
        match = _EXCEPTION_LINE.match(line.strip())
        if match:
            return match.group("name")[:200]
    return ""


def redacted_inputs(run):
    """The run's inputs with secrets hidden, cut to ``MAX_INPUTS_BYTES``."""
    source = run.inputs if isinstance(run.inputs, dict) else {}
    extra_keys = redaction.sensitive_input_keys(run=run)
    cleaned = redaction.redact_value(source, extra_secret_keys=extra_keys)
    if len(json.dumps(cleaned, default=str)) <= MAX_INPUTS_BYTES:
        return cleaned
    kept, size = {}, 0
    for key, value in cleaned.items():
        size += len(json.dumps({key: value}, default=str))
        if size > MAX_INPUTS_BYTES:
            break
        kept[key] = value
    kept["_left_out"] = f"{len(cleaned) - len(kept)} input(s) were too big to keep"
    return kept


def capture(run, reporter):
    """Model fields for a report about ``run``, taken from the run, never from the request."""
    from .issues import can_view_debug_log

    fields = {
        "workflow": run.workflow,
        "first_run": run,
        "last_run": run,
        "revision_number": run.revision_number,
        "inputs": redacted_inputs(run),
    }
    step = failing_step(run)
    if step is not None:
        fields["phase"], fields["step_name"] = step[0], step[1][:100]
    limit = issue_log_excerpt_lines()
    found = log_range(
        run.log,
        limit,
        phase=fields.get("phase", ""),
        step=fields.get("step_name", ""),
        log_index=getattr(run, "log_index", None),
    )
    if found is not None:
        fields["log_source"] = ISSUE_LOG_SOURCE_DEBUG
        fields["log_first_line"], fields["log_last_line"] = found
        if can_view_debug_log(reporter, run):
            fields["error_type"] = error_type_from_log(run.log, *found)
    return fields
