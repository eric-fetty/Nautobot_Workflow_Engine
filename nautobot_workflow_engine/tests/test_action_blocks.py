"""Tests for nested action blocks, block conditions, execution, and run-page display."""

from django.contrib.auth import get_user_model
from django.test import TestCase

from nautobot_workflow_engine.datasources import save_workflow_definition
from nautobot_workflow_engine.executors import _run_workflow_synchronous
from nautobot_workflow_engine.models import WorkflowRun
from nautobot_workflow_engine.run_steps import run_step_panel
from nautobot_workflow_engine.schema.builder_payload import builder_from_definition, definition_from_builder
from nautobot_workflow_engine.schema.normalize import normalize
from nautobot_workflow_engine.schema.validate import validate

User = get_user_model()


def _blocked_definition():
    return {
        "key": "blocked-flow",
        "name": "Blocked flow",
        "inputs": [
            {"key": "apply_now", "label": "Apply now", "type": "boolean", "default": False},
        ],
        "actions": [
            {
                "block": "Apply changes",
                "when": {"all": [{"var": "inputs.apply_now", "op": "is_true"}]},
                "steps": [
                    {"type": "awx", "name": "step_one", "label": "Step one", "template_id": 10},
                    {"type": "awx", "name": "step_two", "label": "Step two", "template_id": 11},
                ],
            },
            {
                "type": "awx",
                "name": "outside_step",
                "label": "Outside step",
                "template_id": 12,
                "when": "{{ inputs.apply_now }}",
            },
        ],
    }


class ActionBlocksTestCase(TestCase):
    """Nested blocks validate, round-trip, gate execution, and report skipped blocks."""

    def setUp(self):
        self.user = User.objects.create(username="runner", is_superuser=True)

    def test_schema_validation_and_roundtrip(self):
        canonical = normalize(_blocked_definition())
        self.assertEqual(validate(canonical), [])
        payload = builder_from_definition(canonical)
        self.assertEqual(payload["actions"]["main"][0]["block"], "Apply changes")
        self.assertEqual(len(payload["actions"]["main"][0]["steps"]), 2)
        self.assertEqual(payload["actions"]["main"][1]["name"], "outside_step")
        rebuilt = definition_from_builder(payload)
        self.assertEqual(rebuilt["actions"][0]["block"], "Apply changes")
        self.assertEqual(len(rebuilt["actions"][0]["steps"]), 2)
        self.assertEqual(rebuilt["actions"][1]["name"], "outside_step")

    def test_empty_block_heading_or_nested_block_produces_field_errors(self):
        bad = {
            "key": "bad-block",
            "name": "Bad block",
            "actions": [
                {"block": "   ", "steps": []},
                {"block": "Outer", "steps": [{"block": "Inner", "steps": []}]},
                {"type": "awx", "name": "step_one", "label": "Step one", "template_id": 10},
            ],
        }
        errors = validate(normalize(bad))
        pointers = {err["pointer"] for err in errors}
        self.assertIn("/actions/0/block", pointers)
        self.assertIn("/actions/1/steps/0/block", pointers)

    def test_block_condition_skips_only_block_steps_and_reports_on_run_panel(self):
        wf = save_workflow_definition(_blocked_definition(), source_repo=None)
        actions = list(wf.actions.filter(phase="main").order_by("order"))
        self.assertEqual(len(actions), 3)
        self.assertEqual(actions[0].block, "Apply changes")
        self.assertEqual(actions[1].block, "Apply changes")
        self.assertEqual(actions[2].block, "")

        run = WorkflowRun.objects.create(
            workflow=wf,
            requested_by=self.user,
            inputs={"apply_now": False},
            status="running",
        )
        _run_workflow_synchronous(run)
        run.refresh_from_db()
        self.assertEqual(run.status, "success")
        self.assertIn("Skipped block 'Apply changes'", run.log)

        panel = run_step_panel(run)
        steps = panel["phases"][0]["steps"]
        self.assertEqual(len(steps), 3)
        for step in steps[:2]:
            self.assertEqual(step["state"], "skipped")
            self.assertEqual(step["block"], "Apply changes")
            self.assertIn("Apply changes", step["reason"])
        self.assertEqual(steps[2]["block"], "")
