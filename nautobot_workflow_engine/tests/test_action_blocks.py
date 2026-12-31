"""Tests for action block headers, block conditions, execution, and run-page display."""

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
            },
            {"type": "awx", "name": "step_one", "label": "Step one", "template_id": 10},
            {"type": "awx", "name": "step_two", "label": "Step two", "template_id": 11},
        ],
    }


class ActionBlocksTestCase(TestCase):
    """Block headers validate, round-trip, gate execution, and report skipped blocks."""

    def setUp(self):
        self.user = User.objects.create(username="runner", is_superuser=True)

    def test_schema_validation_and_roundtrip(self):
        canonical = normalize(_blocked_definition())
        self.assertEqual(validate(canonical), [])
        payload = builder_from_definition(canonical)
        self.assertEqual(payload["actions"]["main"][0]["block"], "Apply changes")
        rebuilt = definition_from_builder(payload)
        self.assertEqual(rebuilt["actions"][0]["block"], "Apply changes")

    def test_empty_block_heading_produces_field_error(self):
        bad = {
            "key": "bad-block",
            "name": "Bad block",
            "actions": [
                {"block": "   "},
                {"type": "awx", "name": "step_one", "label": "Step one", "template_id": 10},
            ],
        }
        errors = validate(normalize(bad))
        pointers = {err["pointer"] for err in errors}
        self.assertIn("/actions/0/block", pointers)

    def test_block_condition_skips_all_steps_in_block_and_reports_on_run_panel(self):
        wf = save_workflow_definition(_blocked_definition(), source_repo=None)
        actions = list(wf.actions.filter(phase="main").order_by("order"))
        self.assertEqual(len(actions), 2)
        self.assertEqual(actions[0].block, "Apply changes")
        self.assertEqual(actions[1].block, "Apply changes")

        run = WorkflowRun.objects.create(
            workflow=wf, requested_by=self.user, inputs={"apply_now": False}, status="running"
        )
        _run_workflow_synchronous(run)
        run.refresh_from_db()
        self.assertEqual(run.status, "success")
        self.assertIn("Skipped block 'Apply changes'", run.log)

        panel = run_step_panel(run)
        steps = panel["phases"][0]["steps"]
        self.assertEqual(len(steps), 2)
        for step in steps:
            self.assertEqual(step["state"], "skipped")
            self.assertEqual(step["block"], "Apply changes")
            self.assertIn("Apply changes", step["reason"])
