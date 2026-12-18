"""REST: filtered structured Debug Log for a workflow run."""

from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from nautobot_workflow_engine.models import WorkflowRun
from nautobot_workflow_engine.run_log import LOG_LEVELS, can_view_run_debug_log, readable_log

_VALID_LEVELS = frozenset(LOG_LEVELS)


def _parse_positive_int(raw, field_name):
    if raw is None or raw == "":
        return None
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError) as exc:
        raise ValidationError(
            {field_name: [f"Must be a positive integer (1 or greater). Example: ?{field_name}=1"]}
        ) from exc
    if value < 1:
        raise ValidationError({field_name: [f"Must be a positive integer (1 or greater). Example: ?{field_name}=1"]})
    return value


def _parse_levels(raw):
    if raw is None or str(raw).strip() == "":
        return None
    parts = [part.strip().upper() for part in str(raw).split(",") if part.strip()]
    invalid = [part for part in parts if part not in _VALID_LEVELS]
    if invalid:
        allowed = ", ".join(LOG_LEVELS)
        raise ValidationError(
            {
                "level": [
                    f"Unknown log level(s): {', '.join(invalid)}. Use one or more of: {allowed} (e.g. ?level=ERROR)."
                ]
            }
        )
    return set(parts)


class RunLogView(APIView):
    """GET structured Debug Log entries and redacted lines for a workflow run.

    Supports filtering by step, level (case-insensitive, single or comma-separated), and
    1-indexed line range from/to. Works on both structured runs (log_index populated)
    and legacy runs (log_index empty, sliced by from/to).
    """

    permission_classes = [IsAuthenticated]

    @extend_schema(
        parameters=[
            OpenApiParameter("step", OpenApiTypes.STR, description="Filter entries by exact step name."),
            OpenApiParameter(
                "level",
                OpenApiTypes.STR,
                description="Filter entries by level (DEBUG, INFO, WARNING, ERROR; case-insensitive, comma-separated).",
            ),
            OpenApiParameter("from", OpenApiTypes.INT, description="1-indexed start line (inclusive)."),
            OpenApiParameter("to", OpenApiTypes.INT, description="1-indexed end line (inclusive)."),
        ],
        responses={200: OpenApiTypes.OBJECT},
        operation_id="workflow_runs_log",
    )
    def get(self, request, pk):
        """Return filtered structured log entries and redacted lines for a run."""
        run = WorkflowRun.objects.restrict(request.user, "view").select_related("workflow").filter(pk=pk).first()
        if run is None:
            raise NotFound("Workflow run not found.")
        if not can_view_run_debug_log(request.user, run):
            raise PermissionDenied("You need the View debug logs permission to see this run's Debug Log.")

        step_filter = (request.query_params.get("step") or "").strip() or None
        level_filter = _parse_levels(request.query_params.get("level"))
        from_line = _parse_positive_int(request.query_params.get("from"), "from")
        to_line = _parse_positive_int(request.query_params.get("to"), "to")
        if from_line is not None and to_line is not None and from_line > to_line:
            raise ValidationError({"to": ["Must be greater than or equal to 'from'. Swap the values or omit 'to'."]})

        all_lines = readable_log(run.log).splitlines()
        total_lines = len(all_lines)
        raw_index = run.log_index if isinstance(run.log_index, list) else []
        indexed = len(raw_index) > 0

        eff_from = from_line if from_line is not None else 1
        eff_to = to_line if to_line is not None else total_lines

        entries = []
        matched_lines = []
        seen_line_numbers = set()

        if indexed:
            for item in raw_index:
                if not isinstance(item, dict):
                    continue
                if step_filter is not None and str(item.get("step") or "") != step_filter:
                    continue
                entry_level = str(item.get("level") or "").upper()
                if level_filter is not None and entry_level not in level_filter:
                    continue
                try:
                    start = max(1, int(item.get("start_line") or 1))
                    end = min(total_lines, int(item.get("end_line") or start))
                except (TypeError, ValueError):
                    continue
                if end < start or total_lines == 0:
                    continue
                clamped_start = max(start, eff_from)
                clamped_end = min(end, eff_to)
                if clamped_start > clamped_end:
                    continue
                slice_lines = all_lines[clamped_start - 1 : clamped_end]
                entries.append(
                    {
                        "time": item.get("time") or "",
                        "level": entry_level,
                        "phase": item.get("phase") or "",
                        "step": item.get("step") or "",
                        "run": item.get("run") or str(run.pk),
                        "start_line": clamped_start,
                        "end_line": clamped_end,
                        "text": "\n".join(slice_lines),
                    }
                )
                for line_no, text in enumerate(slice_lines, start=clamped_start):
                    if line_no not in seen_line_numbers:
                        seen_line_numbers.add(line_no)
                        matched_lines.append({"line": line_no, "text": text})
            matched_lines.sort(key=lambda row: row["line"])
        else:
            if total_lines > 0 and eff_from <= total_lines and eff_to >= 1:
                clamped_start = max(1, eff_from)
                clamped_end = min(total_lines, eff_to)
                if clamped_start <= clamped_end:
                    for line_no, text in enumerate(all_lines[clamped_start - 1 : clamped_end], start=clamped_start):
                        matched_lines.append({"line": line_no, "text": text})

        return Response(
            {
                "run": str(run.pk),
                "indexed": indexed,
                "total_lines": total_lines,
                "from_line": matched_lines[0]["line"] if matched_lines else None,
                "to_line": matched_lines[-1]["line"] if matched_lines else None,
                "filters": {
                    "step": step_filter,
                    "level": sorted(level_filter) if level_filter is not None else None,
                    "from": from_line,
                    "to": to_line,
                },
                "entries": entries,
                "lines": matched_lines,
                "text": "\n".join(row["text"] for row in matched_lines),
            }
        )
