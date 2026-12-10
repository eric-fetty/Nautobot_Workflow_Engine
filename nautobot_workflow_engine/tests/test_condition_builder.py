"""Structured step conditions: compile, lossless parse, validation, and runtime parity with Jinja."""

# pylint: disable=protected-access

import itertools
import json
import re
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from jsonschema import Draft202012Validator
from rest_framework.test import APIClient

from nautobot_workflow_engine import conditions, executors
from nautobot_workflow_engine.conditions import (
    OPERATORS,
    ConditionError,
    compile_condition,
    describe_condition,
    parse_condition,
    validate_condition,
    when_to_jinja,
)
from nautobot_workflow_engine.datasources import apply_definition
from nautobot_workflow_engine.dry_run import dry_run
from nautobot_workflow_engine.launch_ui import when_sentence
from nautobot_workflow_engine.models import Workflow
from nautobot_workflow_engine.schema import load_condition_schema
from nautobot_workflow_engine.schema.normalize import normalize
from nautobot_workflow_engine.schema.validate import validate
from nautobot_workflow_engine.schema.yaml_io import to_yaml
from nautobot_workflow_engine.tests.test_api_builder import grant
from nautobot_workflow_engine.tests.test_step_conditions import _action, _Run

VECTORS = json.loads((Path(__file__).parent / "fixtures" / "condition_vectors.json").read_text(encoding="utf-8"))
DOCS = Path(__file__).resolve().parents[2] / "docs" / "user" / "conditions.md"
User = get_user_model()


class VectorTestCase(unittest.TestCase):
    """The shared vectors (the browser builder runs the same ones in ui-tests/conditions.test.mjs)."""

    def test_compile(self):
        for case in VECTORS["round_trip"] + VECTORS["compile_only"]:
            with self.subTest(tree=case["tree"]):
                self.assertEqual(compile_condition(case["tree"]), case["jinja"])

    def test_parse_round_trips_losslessly(self):
        for case in VECTORS["round_trip"]:
            with self.subTest(jinja=case["jinja"]):
                tree = parse_condition(case["jinja"])
                self.assertEqual(tree, case["tree"])
                self.assertEqual(compile_condition(tree), case["jinja"])

    def test_spacing_and_quote_style_still_parse(self):
        for case in VECTORS["parse_equivalent"]:
            with self.subTest(jinja=case["jinja"]):
                self.assertEqual(parse_condition(case["jinja"]), case["tree"])

    def test_anything_else_stays_jinja(self):
        for text in VECTORS["advanced"]:
            with self.subTest(text=text):
                self.assertIsNone(parse_condition(text))

    def test_invalid_trees_name_the_field_and_a_fix(self):
        for case in VECTORS["invalid"]:
            with self.subTest(tree=case["tree"]):
                errors = validate_condition(case["tree"])
                self.assertTrue(errors)
                self.assertEqual(errors[0]["pointer"], case["pointer"])
                self.assertEqual(errors[0]["code"], case["code"])
                self.assertGreater(len(errors[0]["message"]), 15)
                with self.assertRaises(ConditionError):
                    compile_condition(case["tree"])

    def test_hints(self):
        self.assertIn(
            "Did you mean equals?", validate_condition({"var": "inputs.a", "op": "==", "value": 1})[0]["message"]
        )
        message = validate_condition({"var": "results.check.status", "op": "equals", "value": "succeeded"})[0][
            "message"
        ]
        self.assertIn("success, failed or skipped", message)
        message = validate_condition({"var": "inputs.mode", "op": "equals", "value": "a"}, inputs={"site"})[0]
        self.assertEqual(message["code"], "unknown_reference")
        self.assertIn("Inputs: site", message["message"])
        message = validate_condition(
            {"var": "results.later.status", "op": "equals", "value": "failed"}, steps=["check"]
        )
        self.assertEqual(message[0]["code"], "step_order")
        self.assertIn("Earlier steps: check", message[0]["message"])

    def test_limits(self):
        deep = {"var": "inputs.a", "op": "is_true"}
        for kind in ("all", "any", "all", "any", "all"):
            deep = {kind: [deep, {"var": "inputs.b", "op": "is_true"}]}
        self.assertEqual(validate_condition(deep)[0]["code"], "condition_shape")
        wide = {
            "any": [{"var": "inputs.a", "op": "equals", "value": index} for index in range(conditions.MAX_RULES + 1)]
        }
        self.assertIn("at most", validate_condition(wide)[0]["message"])


class KeyOrderTestCase(unittest.TestCase):
    """YAML exports read var, op, value even after jsonb reorders the keys."""

    def test_normalize_orders_condition_keys(self):
        stored = {
            "any": [{"op": "gt", "var": "inputs.count", "value": 3}, {"all": [{"op": "is_true", "var": "inputs.ok"}]}]
        }
        action = {"type": "nautobot", "name": "go", "script": "scripts/go.py", "when": stored}
        when = normalize({"key": "k", "name": "K", "actions": [action]})["actions"][0]["when"]
        self.assertEqual(list(when["any"][0]), ["var", "op", "value"])
        self.assertEqual(list(when["any"][1]["all"][0]), ["var", "op"])
        self.assertIn("- var: inputs.count\n", to_yaml({"when": when}))

    def test_order_condition_keeps_unknown_keys_and_strings(self):
        self.assertEqual(
            list(conditions.order_condition({"x": 1, "op": "is_true", "var": "inputs.a"})), ["var", "op", "x"]
        )
        self.assertEqual(conditions.order_condition("{{ inputs.a }}"), "{{ inputs.a }}")


class SchemaFileTestCase(unittest.TestCase):
    """condition.schema.json is the machine-readable spec agents read; it must match the code and docs."""

    def setUp(self):
        self.schema = load_condition_schema()
        self.validator = Draft202012Validator(self.schema)

    def test_schema_is_valid_and_lists_every_operator(self):
        Draft202012Validator.check_schema(self.schema)
        self.assertEqual(self.schema["$defs"]["rule"]["properties"]["op"]["enum"], list(OPERATORS))

    def test_every_valid_vector_passes_the_schema(self):
        for case in VECTORS["round_trip"] + VECTORS["compile_only"] + VECTORS["parse_equivalent"]:
            with self.subTest(tree=case["tree"]):
                self.assertEqual(list(self.validator.iter_errors(case["tree"])), [])
        for example in self.schema["examples"]:
            self.assertEqual(validate_condition(example), [])

    def test_structural_mistakes_fail_the_schema_too(self):
        for case in VECTORS["invalid"]:
            if case["tree"] == {"var": "results.check.status", "op": "equals", "value": "succeeded"}:
                continue  # status names are a semantic check
            with self.subTest(tree=case["tree"]):
                self.assertTrue(list(self.validator.iter_errors(case["tree"])))

    def test_docs_embed_the_schema_and_their_examples_validate(self):
        text = DOCS.read_text(encoding="utf-8")
        blocks = re.findall(r"```json\n(.*?)```", text, re.S)
        self.assertIn(self.schema, [json.loads(block) for block in blocks])
        examples = [yaml.safe_load(block) for block in re.findall(r"```yaml\n(.*?)```", text, re.S)]
        whens = [step["when"] for example in examples for step in example if isinstance(step.get("when"), dict)]
        self.assertGreaterEqual(len(whens), 4)
        for when in whens:
            with self.subTest(when=when):
                self.assertEqual(validate_condition(when), [])
                self.assertEqual(list(self.validator.iter_errors(when)), [])
        for block in re.findall(r"```jinja\n(.*?)```", text, re.S):
            for line in block.strip().splitlines():
                self.assertIsNotNone(parse_condition(line), line)
        for block in re.findall(r"```text\n(.*?)```", text, re.S):
            for line in block.strip().splitlines():
                if line.startswith("{{") or line.startswith("{%"):
                    self.assertIsNone(parse_condition(line), line)


def _runs(template, context):
    """Whether the executor would run a step with this ``when`` (the executor's exact rule)."""
    env = executors.get_jinja_environment(None)
    return str(env.from_string(template).render(executors._prepare_context(context))).lower() in (
        "true",
        "1",
        "yes",
        "on",
        "y",
    )


_MISSING = object()
_TRUTHY = ("true", "1", "yes", "on", "y")


def _reference(rule, context):
    """The documented meaning of each operator, in plain Python."""
    parts = rule["var"].split(".")
    value = context
    if parts[0] == "results" and parts[1] not in context["results"]:
        return False  # a step that never ran never matches
    for index, part in enumerate(parts):
        if parts[0] == "results" and index == 3 and not isinstance(value, dict):
            return False  # return_value isn't a mapping, so its fields don't match
        value = value.get(part, _MISSING) if isinstance(value, dict) else _MISSING
    op, target = rule["op"], rule.get("value")
    missing = value is _MISSING
    number = isinstance(value, (int, float)) and not missing
    sized = isinstance(value, (str, list, dict))
    empty = missing or value is None or (sized and len(value) == 0)
    iterable = isinstance(value, (str, list, dict))
    if op == "equals":
        return not missing and value == target
    if op == "not_equals":
        return missing or value != target
    if op == "in":
        return not missing and value in target
    if op == "not_in":
        return missing or value not in target
    if op == "contains":
        return iterable and target in value
    if op == "not_contains":
        return not (iterable and target in value)
    if op == "is_empty":
        return empty
    if op == "is_not_empty":
        return not empty
    if op in ("gt", "gte", "lt", "lte"):
        return (
            number and {"gt": value > target, "gte": value >= target, "lt": value < target, "lte": value <= target}[op]
        )
    shown = "" if missing else str(value).lower()
    return (shown in _TRUTHY) if op == "is_true" else (shown not in _TRUTHY)


SAMPLES = [_MISSING, None, "", "soft", "Yes", "no", "0", 0, 1, 5, 2.5, True, False, [], ["core", "edge"], {}, {"a": 1}]


class EvaluationParityTestCase(unittest.TestCase):
    """A structured condition runs exactly like its documented meaning, through the real Jinja path."""

    def _context(self, value, key="x"):
        inputs = {} if value is _MISSING else {key: value}
        return {"inputs": inputs, "results": {}}

    def test_every_operator_against_many_values(self):
        targets = {
            "scalar": ["soft", 5, True, "core"],
            "list": [["soft", 5], [True]],
            "number": [0, 2, 5],
            "none": [None],
        }
        for op, kind in OPERATORS.items():
            for target, sample in itertools.product(targets[kind], SAMPLES):
                if op in ("contains", "not_contains") and isinstance(sample, str) and not isinstance(target, str):
                    continue  # ``5 in "text"`` is an error in Jinja too; the docs say contains is for text in text
                rule = {"var": "inputs.x", "op": op}
                if kind != "none":
                    rule["value"] = target
                context = self._context(sample)
                expected = _reference(rule, context)
                with self.subTest(rule=rule, sample=sample):
                    self.assertEqual(_runs(compile_condition(rule), context), expected)
                    # Inside a group the long form must agree with the top-level short form.
                    grouped = {"all": [rule, {"var": "inputs.always", "op": "equals", "value": 1}]}
                    context["inputs"]["always"] = 1
                    self.assertEqual(_runs(compile_condition(grouped), context), expected)

    def test_step_results(self):
        results = [
            {},
            {"check": {"status": "success", "return_value": {"reachable": True, "facts": {"os": "ios"}}}},
            {"check": {"status": "failed", "return_value": None}},
            {"check": {"status": "skipped", "return_value": None}},
            {"check": {"status": "success", "return_value": 3}},
        ]
        rules = [
            {"var": "results.check.status", "op": "equals", "value": "success"},
            {"var": "results.check.status", "op": "not_equals", "value": "success"},
            {"var": "results.check.status", "op": "in", "value": ["failed", "skipped"]},
            {"var": "results.check.return_value.reachable", "op": "is_true"},
            {"var": "results.check.return_value.reachable", "op": "is_false"},
            {"var": "results.check.return_value.facts", "op": "is_not_empty"},
            {"var": "results.check.return_value", "op": "gte", "value": 3},
            {"var": "results.check.return_value", "op": "is_empty"},
        ]
        for rule, result in itertools.product(rules, results):
            context = {"inputs": {}, "results": result}
            with self.subTest(rule=rule, result=result):
                self.assertEqual(_runs(compile_condition(rule), context), _reference(rule, context))

    def test_groups(self):
        tree = {
            "all": [
                {"var": "inputs.mode", "op": "in", "value": ["soft", "hard"]},
                {"any": [{"var": "inputs.count", "op": "gt", "value": 2}, {"var": "inputs.force", "op": "is_true"}]},
            ]
        }
        for mode, count, force in itertools.product(["soft", "off"], [1, 3, None], [True, False, "yes"]):
            context = {"inputs": {"mode": mode, "count": count, "force": force}, "results": {}}
            expected = mode in ("soft", "hard") and (
                (isinstance(count, int) and count > 2) or str(force).lower() in _TRUTHY
            )
            with self.subTest(mode=mode, count=count, force=force):
                self.assertEqual(_runs(compile_condition(tree), context), expected)

    def test_hand_written_jinja_agrees(self):
        pairs = [
            ({"var": "inputs.x", "op": "equals", "value": "soft"}, "{{ inputs.x == 'soft' }}"),
            ({"var": "inputs.x", "op": "in", "value": ["soft", 5]}, "{{ inputs.x in ['soft', 5] }}"),
            ({"var": "inputs.x", "op": "is_true"}, "{{ inputs.x }}"),
            ({"var": "inputs.x", "op": "not_equals", "value": True}, "{{ inputs.x != true }}"),
        ]
        for tree, jinja in pairs:
            for sample in SAMPLES:
                context = self._context(sample)
                with self.subTest(tree=tree, sample=sample):
                    self.assertEqual(_runs(compile_condition(tree), context), _runs(jinja, context))

    def test_strict_preview_rendering_never_errors_on_missing_steps(self):
        env = executors.get_jinja_environment(None, strict=True)
        for op, kind in OPERATORS.items():
            rule = {"var": "results.gone.return_value.field", "op": op}
            if kind != "none":
                rule["value"] = {"scalar": "a", "list": ["a"], "number": 1}[kind]
            with self.subTest(op=op):
                self.assertEqual(
                    env.from_string(compile_condition(rule)).render({"inputs": {}, "results": {}}), "False"
                )


class RuntimeTestCase(unittest.TestCase):
    """What Git sync writes (the compiled template) is what the executor runs."""

    def test_executor_skips_and_runs_structured_conditions(self):
        when_force = when_to_jinja({"var": "inputs.force", "op": "is_true"})
        when_failed = when_to_jinja(
            {
                "any": [
                    {"var": "results.check.status", "op": "equals", "value": "failed"},
                    {"var": "inputs.always", "op": "is_true"},
                ]
            }
        )
        actions = [_action("check", 0), _action("fix", 1, when=when_failed), _action("forced", 2, when=when_force)]
        ran = []

        def fake(action, _ctx, _run):
            ran.append(action.name)
            return {"status": "failed" if action.name == "check" else "success", "return_value": None}

        ctx = {"inputs": {"force": False, "always": False}, "results": {}}
        with patch.object(executors, "_run_action_with_context", side_effect=fake):
            executors._execute_phase_actions(_Run(actions), ctx, phase="main")
        self.assertEqual(ran, ["check", "fix"])
        self.assertEqual(ctx["results"]["forced"]["status"], "skipped")

    def test_when_to_jinja(self):
        self.assertEqual(when_to_jinja(None), "")
        self.assertEqual(when_to_jinja("{{ inputs.a | upper == 'X' }}"), "{{ inputs.a | upper == 'X' }}")
        with self.assertRaises(ConditionError):
            when_to_jinja({"var": "inputs.a"})

    def test_describe(self):
        tree = {
            "all": [
                {"var": "inputs.mode", "op": "equals", "value": "soft"},
                {"var": "results.check.status", "op": "equals", "value": "failed"},
            ]
        }
        self.assertEqual(
            describe_condition(tree, {"mode": "Mode"}, {"mode": {"soft": "Soft"}}),
            "“Mode” is Soft and step “check” failed",
        )
        self.assertEqual(when_sentence(tree, {"mode": "Mode"}, {}), "Only if “Mode” is soft and step “check” failed")
        self.assertEqual(when_sentence({"var": "inputs.mode"}, {}, {}), "Only if a condition is met")
        self.assertEqual(
            when_sentence("{{ inputs.count is number and inputs.count > 2 }}", {"count": "Count"}, {}),
            "Only if “Count” is more than 2",
        )
        self.assertEqual(when_sentence("{{ inputs.count | int > 2 }}", {}, {}), "Only if a condition is met")


DEFINITION = {
    "key": "structured-cond",
    "name": "Structured conditions",
    "inputs": [
        {"key": "mode", "label": "Mode", "type": "choice", "choices": [{"value": "soft"}, {"value": "hard"}]},
        {"key": "force", "label": "Force", "type": "boolean"},
    ],
    "pre_actions": [{"type": "awx", "name": "check", "template_id": 1}],
    "actions": [
        {
            "type": "awx",
            "name": "reboot",
            "template_id": 2,
            "when": {
                "all": [
                    {"var": "inputs.mode", "op": "equals", "value": "soft"},
                    {
                        "any": [
                            {"var": "results.check.status", "op": "equals", "value": "success"},
                            {"var": "inputs.force", "op": "is_true"},
                        ]
                    },
                ]
            },
        },
        {"type": "awx", "name": "legacy", "template_id": 3, "when": "{{ inputs.force }}"},
    ],
}


class DefinitionTestCase(TestCase):
    """Validation, YAML, Git apply, preview and the API with structured conditions."""

    def test_valid_definition_and_yaml_round_trip(self):
        canonical = normalize(json.loads(json.dumps(DEFINITION)))
        self.assertEqual(validate(canonical), [])
        loaded = yaml.safe_load(to_yaml(canonical))
        self.assertEqual(loaded["actions"][0]["when"], DEFINITION["actions"][0]["when"])
        self.assertEqual(loaded["actions"][1]["when"], "{{ inputs.force }}")

    def test_errors_point_at_the_rule_part(self):
        definition = json.loads(json.dumps(DEFINITION))
        definition["actions"][0]["when"]["all"][1]["any"][0]["op"] = "=="
        definition["actions"][0]["when"]["all"][0]["var"] = "inputs.nope"
        definition["pre_actions"][0]["when"] = {"var": "results.reboot.status", "op": "equals", "value": "failed"}
        errors = {(item["pointer"], item["code"]) for item in validate(normalize(definition))}
        self.assertIn(("/actions/0/when/all/1/any/0/op", "condition_op"), errors)
        self.assertIn(("/actions/0/when/all/0/var", "unknown_reference"), errors)
        self.assertIn(("/pre_actions/0/when/var", "step_order"), errors)
        for item in validate(normalize(definition)):
            self.assertEqual(item["section"], "steps")
            self.assertEqual(item["field_label"], "Condition")

    def test_a_list_is_neither_jinja_nor_structured(self):
        definition = json.loads(json.dumps(DEFINITION))
        definition["actions"][0]["when"] = ["inputs.mode"]
        errors = validate(normalize(definition))
        self.assertTrue(any("structured condition object" in item["message"] for item in errors))

    def test_git_apply_stores_the_compiled_template(self):
        apply_definition(normalize(json.loads(json.dumps(DEFINITION))), source_repo=None)
        workflow = Workflow.objects.get(key="structured-cond")
        stored = {action.name: action.when for action in workflow.actions.all()}
        self.assertEqual(stored["reboot"], compile_condition(DEFINITION["actions"][0]["when"]))
        self.assertEqual(stored["legacy"], "{{ inputs.force }}")
        self.assertEqual(stored["check"], "")

    def test_preview_run_follows_structured_conditions(self):
        user = User.objects.create_user(username="cond-structured", is_superuser=True)
        result = dry_run(json.loads(json.dumps(DEFINITION)), {"mode": "soft", "force": False}, {}, user)
        steps = {step["name"]: step for block in result["phases"] for step in block["steps"]}
        self.assertTrue(steps["reboot"]["will_run"])
        self.assertFalse(steps["legacy"]["will_run"])
        result = dry_run(json.loads(json.dumps(DEFINITION)), {"mode": "hard", "force": True}, {}, user)
        steps = {step["name"]: step for block in result["phases"] for step in block["steps"]}
        self.assertFalse(steps["reboot"]["will_run"])

    def test_preview_run_reports_a_broken_structured_condition(self):
        user = User.objects.create_user(username="cond-broken", is_superuser=True)
        definition = json.loads(json.dumps(DEFINITION))
        definition["actions"][0]["when"] = {"var": "inputs.mode", "op": "equals"}
        result = dry_run(definition, {"mode": "soft"}, {}, user)
        steps = {step["name"]: step for block in result["phases"] for step in block["steps"]}
        self.assertIn("needs a value", steps["reboot"]["error"])

    def test_condition_schema_api(self):
        user = User.objects.create(username="cond-api")
        grant(user, ["view"])
        client = APIClient()
        client.force_authenticate(user)
        url = reverse("plugins-api:nautobot_workflow_engine-api:builder-schema")
        response = client.get(url, {"document": "condition"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["title"], "Structured step condition")
        self.assertIn("is_true", json.dumps(response.data))
        self.assertIn("depends_on", json.dumps(client.get(url).data))
