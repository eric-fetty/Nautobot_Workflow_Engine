"""Convert the current builder page payload to and from a canonical definition.

The builder page edits this payload. Saving it runs the same
normalize and validate pipeline as Git sync and the API.
"""

import yaml

from . import PHASE_YAML_KEYS, PHASES, managed_keys
from .errors import BuilderValidationError, FieldError
from .normalize import is_action_block, is_input_group, normalize
from .validate import reserved_key_errors, validate
from .yaml_io import to_yaml

_INPUT_MANAGED = {
    "key",
    "label",
    "type",
    "required",
    "sensitive",
    "default",
    "depends_on",
    "show_if",
    "validators",
    "regex",
    "message",
    "flags",
    "choices",
    "model",
    "filter",
    "filter_query",
    "columns",
    "order",
    "preserved",
    "help_text",
    "placeholder",
    "choices_template",
    "min_value",
    "max_value",
    "min_items",
    "max_items",
    "min_rows",
    "max_rows",
    "csv_import",
    "filter_rows",
    "filter_mode",
}
_COLUMN_MANAGED = {
    "key",
    "label",
    "type",
    "required",
    "unique",
    "choices",
    "validators",
    "preserved",
    "min_value",
    "max_value",
}
_ACTION_MANAGED = {
    "type",
    "label",
    "name",
    "when",
    "script",
    "with",
    "template_id",
    "template_name",
    "extra_vars",
    "monitor",
    "order",
    "phase",
    "preserved",
}
_SNOW_MANAGED = {
    "integration_name",
    "change_input_key",
    "allowed_states",
    "timezone",
    "start_fields",
    "end_fields",
    "ticket_regex",
    "require_approved",
}


def definition_from_builder(payload, *, enforce_policy=False, repo=None, check_scripts=False):
    """Validate a builder payload and return the canonical definition."""
    raw, errors = payload_to_raw(payload)
    if errors:
        raise BuilderValidationError(errors)
    if not isinstance(raw, dict):
        raise BuilderValidationError([FieldError("", "invalid_type", "Builder payload must be an object.")])
    errors.extend(reserved_key_errors(payload if isinstance(payload, dict) else raw))
    canonical = normalize(raw)
    errors.extend(validate(canonical, repo=repo, enforce_policy=enforce_policy, check_scripts=check_scripts))
    if errors:
        raise BuilderValidationError(errors)
    return canonical


def definition_to_yaml(definition):
    """Dump a canonical definition to YAML text."""
    return to_yaml(definition)


def empty_builder_payload():
    """Return the payload for a new workflow. It stays disabled until publish."""
    return {
        "key": "",
        "name": "",
        "description": "",
        "category": "",
        "enabled": False,
        "approval_required": False,
        "manual_duration_minutes": None,
        "preserved": {},
        "schedule": _empty_schedule(),
        "inputs": [],
        "actions": {phase: [] for phase in PHASES},
    }


def builder_from_definition(definition, *, enabled=None):
    """Load a stored definition into the current builder payload.

    ``enabled`` is operational state. When the caller passes the database value,
    the checkbox follows that instead of a key that is no longer stored in YAML.
    """
    data = definition if isinstance(definition, dict) else {}
    if enabled is None:
        enabled = bool(data.get("enabled", True)) if data.get("key") else False
    if isinstance(definition, dict):
        data = normalize(definition)
    preserved = {
        key: value for key, value in data.items() if key not in managed_keys() and key not in PHASE_YAML_KEYS.values()
    }
    actions = {phase: [] for phase in PHASES}
    for phase, key in PHASE_YAML_KEYS.items():
        for item in data.get(key) or []:
            if isinstance(item, dict):
                actions[phase].append(_action_for_builder(item))
    manual = data.get("manual_duration_minutes")
    return {
        "key": data.get("key") or "",
        "name": data.get("name") or "",
        "description": data.get("description") or "",
        "category": data.get("category") or "",
        "enabled": bool(enabled),
        "approval_required": bool(data.get("approval_required", data.get("requires_approval", False))),
        "manual_duration_minutes": manual,
        "preserved": preserved,
        "schedule": _schedule_for_builder(data.get("schedule")),
        "inputs": [_input_for_builder(item) for item in data.get("inputs") or [] if isinstance(item, dict)],
        "actions": actions,
    }


def payload_to_raw(payload):
    """Return ``(raw_definition, errors)`` without applying semantic checks."""
    if not isinstance(payload, dict):
        return payload, [FieldError("", "invalid_type", "Builder payload must be an object.")]
    errors = []
    raw = {
        "key": payload.get("key"),
        "name": payload.get("name"),
        "description": payload.get("description", ""),
        "category": payload.get("category", ""),
        "approval_required": payload.get("approval_required", payload.get("requires_approval", False)),
    }
    manual = payload.get("manual_duration_minutes")
    if manual not in (None, ""):
        raw["manual_duration_minutes"] = manual
    preserved = payload.get("preserved", {})
    if preserved in (None, "", {}):
        preserved = {}
    elif not isinstance(preserved, dict):
        errors.append(FieldError("/preserved", "invalid_type", "Preserved keys must be an object."))
        preserved = {}
    for key, value in preserved.items():
        if key in managed_keys():
            continue
        raw.setdefault(key, value)
    inputs = []
    for index, item in enumerate(payload.get("inputs") or []):
        if not isinstance(item, dict):
            errors.append(
                FieldError(f"/inputs/{index}", "invalid_type", "Each input must be an object.", section="inputs")
            )
            continue
        inputs.append(_input_to_raw(item, f"/inputs/{index}", errors))
    if inputs:
        raw["inputs"] = inputs
    grouped = payload.get("actions") if isinstance(payload.get("actions"), dict) else {}
    # A canonical document posted as a payload uses pre_actions/actions/post_actions lists.
    if any(isinstance(payload.get(key), list) for key in PHASE_YAML_KEYS.values()) and not any(
        isinstance(grouped.get(phase), list) for phase in PHASES
    ):
        for key in PHASE_YAML_KEYS.values():
            if isinstance(payload.get(key), list):
                raw[key] = payload.get(key)
    else:
        for phase, key in PHASE_YAML_KEYS.items():
            phase_actions = grouped.get(phase) or []
            if not isinstance(phase_actions, list):
                errors.append(
                    FieldError(f"/{key}", "invalid_type", "Each phase must be a list of actions.", section="steps")
                )
                continue
            built = []
            for index, item in enumerate(phase_actions):
                if not isinstance(item, dict):
                    errors.append(
                        FieldError(f"/{key}/{index}", "invalid_type", "Each action must be an object.", section="steps")
                    )
                    continue
                built.append(_action_to_raw(item))
            if built:
                raw[key] = built
    schedule = payload.get("schedule")
    if isinstance(schedule, dict) and _schedule_has_values(schedule):
        raw["schedule"] = schedule
    return raw, errors


def actions_require_repository(definition):
    """Return True when any phase contains a Nautobot script action."""
    if not isinstance(definition, dict):
        return False
    for key in PHASE_YAML_KEYS.values():
        for action in definition.get(key) or []:
            if isinstance(action, dict) and action.get("type") == "nautobot":
                return True
    return False


def _schedule_has_values(schedule):
    if schedule.get("enabled"):
        return True
    servicenow = schedule.get("servicenow")
    if isinstance(servicenow, dict) and servicenow:
        return True
    for key in _SNOW_MANAGED:
        if schedule.get(key) not in (None, "", [], {}):
            return True
    if schedule.get("preserved_schedule") or schedule.get("preserved_servicenow"):
        return True
    if schedule.get("change_ticket_input_key"):
        return True
    return False


_FILTER_SUFFIX = {
    "n": "is not",
    "ic": "contains",
    "isw": "starts with",
    "isnull": "is empty",
    "gt": "greater than",
    "lt": "less than",
}


def _name_lookup_fields(model_label):
    """Return filter keys whose fixed values are stored by name, not by id."""
    if not isinstance(model_label, str) or "." not in model_label:
        return []
    from django.apps import apps

    from nautobot_workflow_engine.schema.filter_fields import filter_fields_for_model
    from nautobot_workflow_engine.schema.policy import content_type_allowed

    if not content_type_allowed(model_label):
        return []
    app_label, model_name = model_label.split(".", 1)
    try:
        model = apps.get_model(app_label, model_name)
    except LookupError:
        return []
    if model is None:
        return []
    return [row["key"] for row in filter_fields_for_model(model) if row.get("lookup") == "name"]


def _query_from_rows(rows, name_fields=None):
    """Serialize visual filter rows to the short filter.query form."""
    query = {}
    depends = []
    named = set(name_fields or [])
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        field = str(row.get("field") or "").strip()
        if not field or not all(part.isidentifier() for part in field.split("__")):
            continue
        operator = row.get("op") or "is"
        if row.get("source") == "input" and str(row.get("input") or "").strip():
            input_key = str(row.get("input")).strip()
            value = "{{ inputs.%s.id }}" % input_key
            if input_key not in depends:
                depends.append(input_key)
        elif operator in ("is one of", "is not one of"):
            raw_value = row.get("value")
            if isinstance(raw_value, list):
                value = raw_value
            else:
                value = [part.strip() for part in str(raw_value or "").split(",") if part.strip()]
        elif operator == "is empty":
            value = True
        else:
            value = row.get("value")
        store = field
        named_value = (
            field in named
            and row.get("source") != "input"
            and operator not in ("contains", "starts with", "is empty", "greater than", "less than")
            and not (isinstance(value, str) and "{{" in value)
        )
        if named_value:
            store = f"{field}__name"
        if operator == "is not":
            query[f"{store}__n"] = value
        elif operator == "contains":
            query[f"{field}__ic"] = value
        elif operator == "starts with":
            query[f"{field}__isw"] = value
        elif operator == "is empty":
            query[f"{field}__isnull"] = True
        elif operator == "greater than":
            query[f"{field}__gt"] = value
        elif operator == "less than":
            query[f"{field}__lt"] = value
        elif operator == "is not one of":
            query[f"{store}__n"] = value
        else:
            query[store] = value
    return query, depends


def _rows_from_query(query):
    """Return visual rows, an empty list, or None when the query stays in Jinja mode."""
    if query in (None, "", {}):
        return []
    if isinstance(query, str):
        return None
    if not isinstance(query, dict):
        return None
    rows = []
    for key, value in query.items():
        if not isinstance(key, str) or "{{" in key or "{%" in key:
            return None
        parts = key.split("__")
        operator = "is"
        if len(parts) > 1 and parts[-1] in _FILTER_SUFFIX:
            operator = _FILTER_SUFFIX[parts[-1]]
            parts = parts[:-1]
        if len(parts) > 1 and parts[-1] == "name":
            parts = parts[:-1]
        if len(parts) > 1:
            return None
        field = "__".join(parts)
        if isinstance(value, list):
            operator = "is not one of" if operator == "is not" else "is one of"
        source = "value"
        input_key = ""
        shown = value
        if isinstance(value, str):
            text = value.strip()
            if text.startswith("{{") and text.endswith("}}"):
                inner = text[2:-2].strip()
                if inner.startswith("inputs.") and inner.endswith(".id"):
                    source = "input"
                    input_key = inner[len("inputs.") : -len(".id")]
                    shown = ""
                else:
                    return None
        if operator in ("is one of", "is not one of") and isinstance(value, list):
            shown = ", ".join(str(item) for item in value)
        if operator == "is empty":
            shown = ""
        rows.append(
            {
                "field": field,
                "op": operator,
                "source": source,
                "input": input_key,
                "value": "" if shown is None else shown,
            }
        )
    return rows


def _input_to_raw(item, pointer, errors):
    if is_input_group(item):
        built = {"group": str(item.get("group") or "").strip()}
        when = item.get("when")
        if isinstance(when, dict) and when:
            built["when"] = when
        elif isinstance(when, str) and when.strip():
            built["when"] = when.strip()
        raw_children = item.get("inputs") or []
        built["inputs"] = [
            _input_to_raw(child, f"{pointer}/inputs/{ci}", errors)
            for ci, child in enumerate(raw_children)
            if isinstance(child, dict)
        ]
        return built
    built = {
        "key": item.get("key"),
        "label": item.get("label"),
        "type": item.get("type") or "string",
    }
    if item.get("required"):
        built["required"] = True
    if item.get("sensitive"):
        built["sensitive"] = True
    if item.get("default") not in (None, ""):
        built["default"] = item.get("default")
    if item.get("help_text"):
        built["help_text"] = item.get("help_text")
    if item.get("placeholder"):
        built["placeholder"] = item.get("placeholder")
    for limit_key in ("min_value", "max_value", "min_items", "max_items", "min_rows", "max_rows"):
        if item.get(limit_key) not in (None, ""):
            built[limit_key] = item.get(limit_key)
    if item.get("csv_import") is False:
        built["csv_import"] = False
    depends = [key for key in (item.get("depends_on") or []) if key]
    if item.get("filter_mode") == "jinja":
        query = item.get("filter_query")
    elif isinstance(item.get("filter_rows"), list) and item.get("filter_rows"):
        query, extra = _query_from_rows(item.get("filter_rows"), _name_lookup_fields(item.get("model")))
        for key in extra:
            if key not in depends:
                depends.append(key)
    else:
        query = item.get("filter_query")
        if query in (None, "", {}):
            raw_filter = item.get("filter")
            if isinstance(raw_filter, dict):
                query = raw_filter.get("query")
    if depends:
        built["depends_on"] = depends
    show_if = item.get("show_if")
    if isinstance(show_if, dict) and show_if:
        built["show_if"] = show_if
    elif isinstance(show_if, str) and show_if.strip():
        built["show_if"] = show_if
    rules = _clean_rules(item.get("validators"))
    if rules:
        built["validators"] = rules
    elif item.get("regex"):
        built["regex"] = item.get("regex")
        if item.get("message"):
            built["message"] = item.get("message")
        if item.get("flags"):
            built["flags"] = item.get("flags")
    choices = item.get("choices_template") or item.get("choices")
    if choices not in (None, "", []):
        built["choices"] = choices
    if item.get("model"):
        built["model"] = item.get("model")
    if query not in (None, "", {}):
        built["filter"] = {"query": _parse_query(query, f"{pointer}/filter/query", errors)}
    if item.get("columns"):
        built["columns"] = [_column_to_raw(column) for column in item.get("columns") if isinstance(column, dict)]
    preserved = item.get("preserved") if isinstance(item.get("preserved"), dict) else {}
    for key, value in preserved.items():
        if key not in built:
            built[key] = value
    return built


def _clean_rules(rules):
    """Validation rules as YAML keeps them: a rule without a pattern is still being typed, so it is left out."""
    if not isinstance(rules, list):
        return []
    cleaned = []
    for rule in rules:
        if not isinstance(rule, dict):
            continue
        regex = rule.get("regex")
        if not isinstance(regex, str) or not regex:
            continue
        built = {"regex": regex}
        if rule.get("message"):
            built["message"] = rule["message"]
        if rule.get("flags"):
            built["flags"] = list(rule["flags"])
        for key, value in rule.items():
            if key not in built and key not in ("regex", "message", "flags") and not str(key).startswith("_"):
                built[key] = value
        cleaned.append(built)
    return cleaned


def _column_to_raw(column):
    built = {"key": column.get("key"), "type": column.get("type") or "string"}
    if column.get("label"):
        built["label"] = column.get("label")
    if column.get("required"):
        built["required"] = True
    if column.get("unique"):
        built["unique"] = True
    if column.get("choices"):
        built["choices"] = column.get("choices")
    rules = _clean_rules(column.get("validators"))
    if rules:
        built["validators"] = rules
    for limit_key in ("min_value", "max_value"):
        if column.get(limit_key) not in (None, ""):
            built[limit_key] = column.get(limit_key)
    preserved = column.get("preserved") if isinstance(column.get("preserved"), dict) else {}
    for key, value in preserved.items():
        if key not in built:
            built[key] = value
    return built


def _action_to_raw(item):
    if is_action_block(item):
        built = {"block": str(item.get("block") or "").strip()}
        when = item.get("when")
        if isinstance(when, dict) and when:
            built["when"] = when
        elif isinstance(when, str) and when.strip():
            built["when"] = when.strip()
        raw_steps = item.get("steps") or []
        built["steps"] = [_action_to_raw(step) for step in raw_steps if isinstance(step, dict)]
        return built
    built = {"type": item.get("type"), "name": item.get("name")}
    label = item.get("label")
    if isinstance(label, str):
        label = label.strip()
    if label and label != (item.get("name") or ""):
        built["label"] = label
    if item.get("when"):
        built["when"] = item.get("when")
    if item.get("script"):
        built["script"] = item.get("script")
    if item.get("with") not in (None, "", {}):
        built["with"] = item.get("with")
    if item.get("template_id") not in (None, ""):
        built["template_id"] = item.get("template_id")
    if item.get("template_name"):
        built["template_name"] = item.get("template_name")
    if item.get("extra_vars") not in (None, "", {}):
        built["extra_vars"] = item.get("extra_vars")
    if item.get("monitor") is not None:
        built["monitor"] = item.get("monitor")
    preserved = item.get("preserved") if isinstance(item.get("preserved"), dict) else {}
    for key, value in preserved.items():
        if key not in built:
            built[key] = value
    return built


def _parse_query(value, pointer, errors):
    if not isinstance(value, str):
        return value
    text = value.strip()
    if not text:
        return value
    if text.startswith("{{") or text.startswith("{%"):
        return value
    try:
        loaded = yaml.safe_load(text)
    except yaml.YAMLError:
        errors.append(
            FieldError(
                pointer, "yaml", "Enter a YAML mapping, for example key: value.", section="inputs", field_label="Filter"
            )
        )
        return value
    return loaded


def _empty_schedule():
    return {
        "enabled": False,
        "integration_name": "",
        "change_input_key": "",
        "allowed_states": [],
        "timezone": "",
        "start_fields": [],
        "end_fields": [],
        "ticket_regex": "",
        "require_approved": None,
        "preserved_schedule": {},
        "preserved_servicenow": {},
    }


def _schedule_for_builder(raw_schedule):
    schedule = _empty_schedule()
    if not isinstance(raw_schedule, dict):
        return schedule
    servicenow = raw_schedule.get("servicenow") if isinstance(raw_schedule.get("servicenow"), dict) else {}
    preserved_schedule = {key: value for key, value in raw_schedule.items() if key != "servicenow"}
    change_input_key = servicenow.get("change_input_key") or preserved_schedule.pop("change_ticket_input_key", None)
    if isinstance(change_input_key, str):
        change_input_key = change_input_key.strip()
    else:
        change_input_key = ""
    schedule["enabled"] = bool(servicenow) or bool(change_input_key)
    integration_name = servicenow.get("integration_name")
    schedule["integration_name"] = integration_name.strip() if isinstance(integration_name, str) else ""
    schedule["change_input_key"] = change_input_key or ""
    schedule["allowed_states"] = list(servicenow.get("allowed_states") or [])
    timezone_name = servicenow.get("timezone")
    schedule["timezone"] = timezone_name.strip() if isinstance(timezone_name, str) else ""
    schedule["start_fields"] = list(servicenow.get("start_fields") or [])
    schedule["end_fields"] = list(servicenow.get("end_fields") or [])
    ticket_regex = servicenow.get("ticket_regex")
    schedule["ticket_regex"] = ticket_regex if isinstance(ticket_regex, str) else ""
    if "require_approved" in servicenow:
        schedule["require_approved"] = bool(servicenow.get("require_approved"))
    schedule["preserved_schedule"] = preserved_schedule
    schedule["preserved_servicenow"] = {key: value for key, value in servicenow.items() if key not in _SNOW_MANAGED}
    return schedule


def _input_for_builder(item):
    if is_input_group(item):
        when = item.get("when")
        raw_children = item.get("inputs") or []
        return {
            "group": str(item.get("group") or ""),
            "when": when if isinstance(when, (dict, str)) else "",
            "inputs": [_input_for_builder(child) for child in raw_children if isinstance(child, dict)],
        }
    validators = item.get("validators")
    if not validators and item.get("regex"):
        folded = {"regex": item.get("regex")}
        if item.get("message"):
            folded["message"] = item["message"]
        if item.get("flags"):
            folded["flags"] = item["flags"]
        validators = [folded]
    raw_choices = item.get("choices")
    choices_template = raw_choices if isinstance(raw_choices, str) else ""
    choices = []
    if isinstance(raw_choices, list):
        for choice in raw_choices:
            if isinstance(choice, dict):
                choices.append(
                    {
                        "value": choice.get("value"),
                        "label": choice.get("label")
                        if choice.get("label") not in (None, "")
                        else str(choice.get("value")),
                    }
                )
            elif isinstance(choice, (str, int, float)) and not isinstance(choice, bool):
                choices.append({"value": choice, "label": str(choice)})
    filter_query = ""
    raw_filter = item.get("filter")
    preserved = {key: value for key, value in item.items() if key not in _INPUT_MANAGED}
    query_value = raw_filter.get("query") if isinstance(raw_filter, dict) else None
    parsed_rows = _rows_from_query(query_value)
    filter_mode = "jinja" if parsed_rows is None else "visual"
    rows = [] if parsed_rows is None else parsed_rows
    if isinstance(raw_filter, dict):
        query = query_value
        if isinstance(query, str):
            filter_query = query
        elif query is not None:
            filter_query = yaml.safe_dump(query, sort_keys=False, default_flow_style=False).strip()
        extra_filter = {key: value for key, value in raw_filter.items() if key != "query"}
        if extra_filter:
            preserved["filter"] = extra_filter
    return {
        "key": item.get("key") or "",
        "label": item.get("label") or item.get("key") or "",
        "type": item.get("type") or "string",
        "required": bool(item.get("required", False)),
        "sensitive": bool(item.get("sensitive", False)),
        "default": item.get("default"),
        "depends_on": list(item.get("depends_on") or []),
        "show_if": item.get("show_if") if isinstance(item.get("show_if"), (dict, str)) else {},
        "validators": validators if isinstance(validators, list) else [],
        "choices": choices,
        "choices_template": choices_template,
        "model": item.get("model") or "",
        "filter_query": filter_query,
        "filter_rows": rows,
        "filter_mode": filter_mode,
        "columns": [_column_for_builder(column) for column in item.get("columns") or [] if isinstance(column, dict)],
        "min_value": item.get("min_value"),
        "max_value": item.get("max_value"),
        "min_items": item.get("min_items"),
        "max_items": item.get("max_items"),
        "min_rows": item.get("min_rows"),
        "max_rows": item.get("max_rows"),
        "csv_import": item.get("csv_import", True) is not False,
        "preserved": preserved,
        "help_text": item.get("help_text") or "",
        "placeholder": item.get("placeholder") or "",
    }


def _column_for_builder(column):
    preserved = {key: value for key, value in column.items() if key not in _COLUMN_MANAGED}
    return {
        "key": column.get("key") or "",
        "label": column.get("label") or "",
        "type": column.get("type") or "string",
        "required": bool(column.get("required", False)),
        "unique": bool(column.get("unique", False)),
        "choices": column.get("choices") or [],
        "validators": column.get("validators") if isinstance(column.get("validators"), list) else [],
        "min_value": column.get("min_value"),
        "max_value": column.get("max_value"),
        "preserved": preserved,
    }


def _action_for_builder(item):
    if is_action_block(item):
        when = item.get("when")
        raw_steps = item.get("steps") or []
        return {
            "block": str(item.get("block") or ""),
            "when": when if isinstance(when, (dict, str)) else "",
            "steps": [_action_for_builder(step) for step in raw_steps if isinstance(step, dict)],
        }
    preserved = {key: value for key, value in item.items() if key not in _ACTION_MANAGED}
    return {
        "type": item.get("type") or "nautobot",
        "label": item.get("label") or item.get("name") or "",
        "name": item.get("name") or "",
        "when": item.get("when") or "",
        "script": item.get("script") or "",
        "with": item.get("with") if isinstance(item.get("with"), dict) else item.get("with") or "",
        "template_id": item.get("template_id"),
        "template_name": item.get("template_name") or "",
        "extra_vars": item.get("extra_vars")
        if isinstance(item.get("extra_vars"), dict)
        else item.get("extra_vars") or "",
        "monitor": item.get("monitor"),
        "preserved": preserved,
    }
