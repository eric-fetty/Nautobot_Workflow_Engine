"""Render a workflow's conditions and parameters without executing it."""

import json
import logging
import re
import threading

from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import connections
from jinja2 import TemplateError

from .conditions import ConditionError, when_to_jinja
from .executors import _render, build_object_proxy, get_jinja_environment
from .forms import DynamicWorkflowForm
from .models import Workflow, WorkflowInput

logger = logging.getLogger(__name__)

TRUTHY = {"true", "1", "yes", "on", "y"}
DEFAULT_TIMEOUT = 5
DEFAULT_OUTPUT_CAP = 1_000_000
PHASES = (("pre", "pre_actions"), ("main", "actions"), ("post", "post_actions"))
CREATE_NEW = "__create__"
# The launch form posts these as one JSON text value, so the preview sends lists the same way.
JSON_LIST_TYPES = ("list", "listdict", "multichoice", "multiobject")


class DryRunTimeout(Exception):
    """The preview run exceeded its wall-clock limit."""


def dry_run(
    definition, inputs, mock_results, user, repo=None, *, timeout=DEFAULT_TIMEOUT, max_output=DEFAULT_OUTPUT_CAP
):
    """Clean the launch values and render each step. Nothing is executed or saved.

    ``timeout`` is seconds. ``max_output`` is the UTF-8 size of one rendered value.
    """
    definition = definition if isinstance(definition, dict) else {}
    submitted = inputs if isinstance(inputs, dict) else {}
    mocks = mock_results if isinstance(mock_results, dict) else {}
    rows = _input_rows(definition)
    form_errors, cleaned = _clean_form(rows, submitted, user)
    if form_errors:
        _log(definition, user)
        return {"form_errors": form_errors, "phases": [], "error": ""}
    resolve_errors, cleaned = _resolve_objects(user, rows, cleaned)
    if resolve_errors:
        _log(definition, user)
        return {"form_errors": resolve_errors, "phases": [], "error": ""}

    def render():
        return render_phases(definition, cleaned, mocks, user, repo=repo, max_output=max_output)

    try:
        phases = _within(render, timeout)
    except DryRunTimeout:
        _log(definition, user)
        return {
            "form_errors": [],
            "phases": [],
            "error": f"Preview run stopped after {timeout:g} seconds.",
        }
    _log(definition, user)
    return {"form_errors": [], "phases": phases, "error": ""}


def render_sample(template, inputs, user, *, results=None, max_output=100_000):
    """Render one template with sample inputs and results. Nothing is executed.

    The builder uses it for the live preview under a Jinja field and for computed options.
    """
    env = get_jinja_environment(strict=True)
    context = {
        "inputs": inputs if isinstance(inputs, dict) else {},
        "results": results if isinstance(results, dict) else {},
        "user": user,
    }
    try:
        rendered = _render(template, context, env=env)
    except (TemplateError, ValueError) as exc:
        return {"rendered": "", "error": str(exc)}
    text = rendered if isinstance(rendered, str) else json.dumps(rendered, default=str)
    if len(text.encode("utf-8")) > max_output:
        return {"rendered": "", "error": "Rendered output is larger than the preview cap."}
    return {"rendered": text, "error": ""}


def render_phases(definition, cleaned, mocks, user, *, repo=None, max_output=DEFAULT_OUTPUT_CAP):
    """Render every phase. Callers wrap this when they need the timeout."""
    env = get_jinja_environment(repo, strict=True)
    results = dict(mocks)
    context = {"inputs": cleaned, "results": results, "user": user}
    simulated = set()
    phases = []
    from nautobot_workflow_engine.schema.normalize import iter_phase_actions

    for phase, key in PHASES:
        steps = []
        block_decisions = {}
        for action, block_name, block_when, _ptr in iter_phase_actions(definition.get(key) or [], key):
            if block_name and block_when not in (None, "", {}):
                bkey = (
                    block_name,
                    json.dumps(block_when, sort_keys=True) if isinstance(block_when, dict) else str(block_when),
                )
                if bkey not in block_decisions:
                    try:
                        raw_bw = when_to_jinja(block_when)
                        if str(raw_bw).strip():
                            rendered_bw, bw_err = _bounded(_render, raw_bw, context, env, max_output)
                            if bw_err:
                                block_decisions[bkey] = (False, bw_err)
                            else:
                                block_decisions[bkey] = (str(rendered_bw or "").strip().lower() in TRUTHY, "")
                        else:
                            block_decisions[bkey] = (True, "")
                    except ConditionError as exc:
                        block_decisions[bkey] = (False, f"Block condition: {exc}")
                b_ok, b_err = block_decisions[bkey]
                name = action.get("name") or "step"
                if b_err:
                    step = {
                        "name": name,
                        "block": block_name,
                        "when_rendered": "",
                        "will_run": False,
                        "params": {},
                        "error": b_err,
                        "skip_reason": "",
                        "assumption": "",
                    }
                    steps.append(step)
                    if name not in mocks:
                        results[name] = {"status": "failed", "return_value": None}
                        simulated.add(name)
                    continue
                if not b_ok:
                    step = {
                        "name": name,
                        "block": block_name,
                        "when_rendered": "false",
                        "will_run": False,
                        "params": {},
                        "error": "",
                        "skip_reason": f"Block ‘{block_name}’ condition wasn’t met",
                        "assumption": "",
                    }
                    steps.append(step)
                    if name not in mocks:
                        results[name] = {"status": "skipped", "return_value": None}
                        simulated.add(name)
                    continue
            step = _render_step(action, context, env, max_output, simulated=simulated)
            if block_name:
                step["block"] = block_name
            steps.append(step)
            name = step["name"]
            if name not in mocks:
                # Later conditions can test this step. Nothing ran, so assume the
                # outcome the preview shows: it succeeds (output unknown), is skipped, or fails.
                status = "failed" if step["error"] else "success" if step["will_run"] else "skipped"
                results[name] = {"status": status, "return_value": None}
                simulated.add(name)
        phases.append({"phase": phase, "steps": steps})
    return phases


_OUTPUT_REF = re.compile(r"results(?:\.([A-Za-z_][A-Za-z0-9_]*)|\[\s*[\"']([^\"']+)[\"']\s*\])\.return_value")


def _output_assumption(raw_when, simulated):
    names = {match.group(1) or match.group(2) for match in _OUTPUT_REF.finditer(str(raw_when))}
    names &= simulated
    if not names:
        return ""
    return "Depends on what an earlier step returns, which a preview can’t know. The preview assumes it doesn’t match."


def _render_step(action, context, env, max_output, *, simulated=frozenset()):
    name = action.get("name") or "step"
    try:
        raw_when = when_to_jinja(action.get("when"))
    except ConditionError as exc:
        return {
            "name": name,
            "when_rendered": "",
            "will_run": False,
            "params": {},
            "error": f"Condition: {exc}",
            "skip_reason": "",
            "assumption": "",
        }
    had_when = bool(str(raw_when).strip())
    step = {
        "name": name,
        "when_rendered": "",
        "will_run": not had_when,
        "params": {},
        "error": "",
        "skip_reason": "",
        "assumption": _output_assumption(raw_when, simulated) if had_when else "",
    }
    if had_when:
        rendered, error = _bounded(_render, raw_when, context, env, max_output)
        if error:
            step["error"] = error
            step["will_run"] = False
            return step
        step["when_rendered"] = "" if rendered is None else str(rendered)
        step["will_run"] = step["when_rendered"].strip().lower() in TRUTHY
        if not step["will_run"]:
            shown = step["when_rendered"] or "empty"
            step["skip_reason"] = f"rendered `{shown}` → skipped; only true/1/yes/on/y run"
            return step
    raw_params = action.get("extra_vars") if action.get("type") == "awx" else action.get("with")
    params, error = _bounded(_render, raw_params or {}, context, env, max_output)
    if error:
        step["error"] = error
        step["will_run"] = False
        return step
    step["params"] = (
        params if isinstance(params, (dict, list, str, int, float, bool)) or params is None else str(params)
    )
    return step


def _bounded(render, value, context, env, max_output):
    try:
        rendered = render(value, context, env=env)
    except (TemplateError, ValueError) as exc:
        return None, str(exc)
    try:
        size = len(json.dumps(rendered, default=str).encode("utf-8"))
    except (TypeError, ValueError):
        size = len(str(rendered).encode("utf-8"))
    if size > max_output:
        return None, "Rendered output is larger than the 1 MB cap."
    return rendered, ""


def _within(func, timeout):
    outcome = {}

    def target():
        try:
            outcome["value"] = func()
        except Exception as exc:
            outcome["error"] = exc
        finally:
            connections.close_all()

    worker = threading.Thread(target=target, daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        raise DryRunTimeout()
    if "error" in outcome:
        raise outcome["error"]
    return outcome.get("value")


def _is_visible(row, values, user=None):
    """Return whether an input is shown, using the same rules as the launch form.

    Mirrors ``DynamicWorkflowForm.clean``: a ``depends_on`` input is hidden while a dependency is
    empty; a Jinja ``show_if`` string is hidden when it renders empty, false, none, 0, or no (or
    fails); a ``show_if`` mapping is shown only when every controlling input matches.
    """
    for dep in row.depends_on or []:
        if not values.get(dep):
            return False
    group_when = getattr(row, "group_when", None)
    if group_when not in (None, "", {}):
        from .executors import SafeUser

        expr = when_to_jinja(group_when)
        if expr:
            context = {"inputs": values or {}}
            if user is not None and getattr(user, "is_authenticated", False):
                context["user"] = SafeUser.from_user(user)
            try:
                rendered = _render(expr, context)
            except Exception:
                return False
            if str(rendered or "").strip().lower() in ("", "false", "none", "0", "no"):
                return False
    visible_when = row.visible_when
    if isinstance(visible_when, str) and visible_when.strip():
        from .executors import SafeUser

        context = {"inputs": values or {}}
        if user is not None and getattr(user, "is_authenticated", False):
            context["user"] = SafeUser.from_user(user)
        try:
            rendered = _render(visible_when, context)
        except Exception:
            return False
        return str(rendered or "").strip().lower() not in ("", "false", "none", "0", "no")
    if isinstance(visible_when, dict) and visible_when:
        for ctrl_key, ctrl_val in visible_when.items():
            ctrl_vals = ctrl_val if isinstance(ctrl_val, list) else [ctrl_val]
            current_value = values.get(ctrl_key)
            if isinstance(current_value, bool):
                current_str = str(current_value).lower()
                satisfied = any(str(v).lower() == current_str for v in ctrl_vals)
            else:
                satisfied = str(current_value or "") in [str(v) for v in ctrl_vals]
            if not satisfied:
                return False
        return True
    return True


def _clean_form(rows, submitted, user=None):
    workflow = Workflow()
    data = {}
    for row in rows:
        value = submitted.get(row.key)
        if row.input_type == "boolean":
            data[row.key] = bool(value)
        elif row.input_type in JSON_LIST_TYPES and isinstance(value, (list, tuple)):
            data[row.key] = json.dumps(_form_list(row, value), default=str)
        elif value is not None:
            data[row.key] = value
    form = DynamicWorkflowForm(workflow, data, inputs=rows)
    # Inputs hidden by show_if or depends_on are not asked for, so they are never required.
    # Definition order puts parents before children, and a hidden input counts as empty for the
    # inputs that depend on it, as on the launch form.
    visible = {}
    seen = dict(data)
    for row in rows:
        visible[row.key] = _is_visible(row, seen, user)
        if not visible[row.key]:
            seen[row.key] = None
    for row in rows:
        if row.required and row.input_type != "boolean" and row.key in form.fields and visible[row.key]:
            form.fields[row.key].required = True
    errors = []
    for row in rows:
        value = submitted.get(row.key, None)
        missing = value is None or value == "" or value == []
        if row.required and missing and visible[row.key]:
            errors.append({"key": row.key, "message": "This field is required."})
    if errors:
        return errors, {}
    if not form.is_valid():
        for key, messages in form.errors.items():
            for message in messages:
                errors.append({"key": key, "message": str(message)})
        return errors, {}
    cleaned = dict(form.cleaned_data)
    for row in rows:
        if not visible[row.key]:
            # A value left over from before the input was hidden is dropped, and templates see ""
            # rather than "None", as an empty input renders on the launch form.
            cleaned[row.key] = [] if row.input_type in JSON_LIST_TYPES else ""
        elif row.key not in cleaned and row.key in submitted:
            cleaned[row.key] = submitted[row.key]
        elif row.input_type in JSON_LIST_TYPES and isinstance(cleaned.get(row.key), str):
            # Steps get a list, as they do after a real launch.
            cleaned[row.key] = _json_list(cleaned[row.key])
    return [], cleaned


def _form_list(row, value):
    """Return the list the way the launch form would post it.

    Object pickers post plain IDs. A preview may hold ``{"id": ..., "name": ...}`` items instead.
    """
    items = list(value)
    if row.input_type == "multiobject":
        return [item.get("id") if isinstance(item, dict) else item for item in items]
    return items


def _json_list(text):
    """Parse the JSON list a launch form posts. Anything else becomes an empty list."""
    if not text.strip():
        return []
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        return []
    return parsed if isinstance(parsed, list) else []


def _resolve_objects(user, rows, cleaned):
    errors = []
    resolved = dict(cleaned)
    for row in rows:
        if row.input_type not in ("object", "multiobject") or not row.content_type_id:
            continue
        model = row.content_type.model_class()
        if model is None:
            continue
        queryset = model.objects.all()
        restrict = getattr(queryset, "restrict", None)
        if callable(restrict):
            queryset = restrict(user, "view")
        value = cleaned.get(row.key)
        if value in (None, "", []):
            continue
        keys = value if isinstance(value, list) else [value]
        found = []
        for key in keys:
            if row.input_type == "object" and key == CREATE_NEW:
                # "Create New <Model>": not a database object; Jinja sees the string "__create__".
                found.append(CREATE_NEW)
                continue
            try:
                obj = queryset.filter(pk=key).first()
            except (DjangoValidationError, TypeError, ValueError):
                obj = None
            if obj is None:
                errors.append({"key": row.key, "message": "That object is not available."})
            elif row.input_type == "object":
                # Same view of the object a real run gives templates: attributes such as
                # ``inputs.device.location.name`` resolve, and str() is the primary key.
                found.append(build_object_proxy(obj, strict=True))
            else:
                # Multi-object inputs keep the {id, name} items templates already use.
                found.append({"id": str(obj.pk), "name": str(obj)})
        if row.input_type == "object":
            resolved[row.key] = found[0] if found else value
        else:
            resolved[row.key] = found
    return errors, resolved


def _input_rows(definition):
    from nautobot_workflow_engine.schema.normalize import iter_inputs

    rows = []
    for index, (item, current_group, current_group_when, _ptr) in enumerate(
        iter_inputs(definition.get("inputs") or [])
    ):
        row = WorkflowInput(
            key=item.get("key") or f"field-{index}",
            label=item.get("label") or item.get("key") or "Field",
            input_type=item.get("type") or "string",
            required=bool(item.get("required")),
            sensitive=bool(item.get("sensitive")),
            default=item.get("default"),
            depends_on=item.get("depends_on") or [],
            choices=item.get("choices") if isinstance(item.get("choices"), list) else None,
            help_text=item.get("help_text") or "",
            placeholder=item.get("placeholder") or "",
            validators=item.get("validators"),
            visible_when=item.get("show_if"),
            group=current_group,
            group_when=current_group_when,
            columns=item.get("columns"),
        )
        row.content_type = _content_type(item.get("model"))
        rows.append(row)
    return rows


def _content_type(label):
    if not isinstance(label, str) or "." not in label:
        return None
    app_label, model_name = label.split(".", 1)
    return ContentType.objects.filter(app_label=app_label, model=model_name.lower()).first()


def _log(definition, user):
    logger.info(
        "Preview run for %s by user %s. No scripts or AWX jobs were started.",
        definition.get("key") or "",
        getattr(user, "pk", ""),
    )
