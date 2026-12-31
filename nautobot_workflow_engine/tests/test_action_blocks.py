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

    def test_block_execution_true_cross_block_refs_and_phases(self):
        from unittest.mock import patch

        defn = {
            "key": "blocked-exec-true",
            "name": "Blocked exec true",
            "inputs": [
                {"key": "run_it", "label": "Run it", "type": "boolean", "default": True},
                {"key": "tag_mode", "label": "Tag mode", "type": "string", "default": "__create__"},
            ],
            "pre_actions": [
                {
                    "block": "Pre checks",
                    "when": {"all": [{"var": "inputs.run_it", "op": "is_true"}]},
                    "steps": [
                        {
                            "type": "nautobot_script",
                            "name": "pre_a",
                            "label": "Pre A",
                            "script": "scripts/a.py",
                            "with": {"mode": "{{ inputs.tag_mode }}"},
                        },
                    ],
                },
            ],
            "actions": [
                {
                    "block": "Main block 1",
                    "when": {"all": [{"var": "inputs.run_it", "op": "is_true"}]},
                    "steps": [
                        {
                            "type": "nautobot_script",
                            "name": "main_a",
                            "label": "Main A",
                            "script": "scripts/a.py",
                            "with": {"from_pre": "{{ results.pre_a.return_value }}"},
                        },
                    ],
                },
                {
                    "block": "Main block 2",
                    "when": "{{ results.main_a.status == 'success' }}",
                    "steps": [
                        {
                            "type": "nautobot_script",
                            "name": "main_b",
                            "label": "Main B",
                            "script": "scripts/b.py",
                            "with": {"prev": "{{ results.main_a.return_value }}"},
                        },
                    ],
                },
            ],
            "post_actions": [
                {
                    "block": "Cleanup",
                    "steps": [
                        {
                            "type": "nautobot_script",
                            "name": "post_a",
                            "label": "Post A",
                            "script": "scripts/c.py",
                            "with": {"final": "{{ results.main_b.return_value }}"},
                        },
                    ],
                },
            ],
        }
        wf = save_workflow_definition(defn, source_repo=None)
        run = WorkflowRun.objects.create(
            workflow=wf,
            requested_by=self.user,
            inputs={"run_it": True, "tag_mode": "__create__"},
            status="running",
        )
        seen = []

        def fake_script(action, params, workflow_run, ctx):
            seen.append((action.name, dict(params)))
            return f"ok:{action.name}:{params.get('mode') or params.get('from_pre') or params.get('prev') or params.get('final')}"

        with patch("nautobot_workflow_engine.executors._execute_nautobot_script", side_effect=fake_script):
            _run_workflow_synchronous(run)

        run.refresh_from_db()
        self.assertEqual(run.status, "success")
        self.assertEqual([name for name, _ in seen], ["pre_a", "main_a", "main_b", "post_a"])
        # __create__ reached pre_a, and return_values chained across blocks & phases
        self.assertEqual(seen[0][1]["mode"], "__create__")
        self.assertIn("__create__", seen[1][1]["from_pre"])
        self.assertIn("main_a", seen[2][1]["prev"])
        self.assertIn("main_b", seen[3][1]["final"])

    def test_pre_phase_block_failure_is_fail_fast_while_post_still_runs(self):
        from unittest.mock import patch

        defn = {
            "key": "blocked-pre-fail",
            "name": "Blocked pre fail",
            "inputs": [],
            "pre_actions": [
                {
                    "block": "Broken pre block",
                    "when": "{{ 1 / 0 }}",
                    "steps": [
                        {"type": "nautobot_script", "name": "pre_bad", "label": "Pre bad", "script": "scripts/a.py"},
                    ],
                },
                {"type": "nautobot_script", "name": "pre_after", "label": "Pre after", "script": "scripts/a.py"},
            ],
            "actions": [
                {"type": "nautobot_script", "name": "main_never", "label": "Main never", "script": "scripts/a.py"},
            ],
            "post_actions": [
                {"type": "nautobot_script", "name": "post_always", "label": "Post always", "script": "scripts/a.py"},
            ],
        }
        wf = save_workflow_definition(defn, source_repo=None)
        run = WorkflowRun.objects.create(workflow=wf, requested_by=self.user, inputs={}, status="running")
        called = []

        def fake_script(action, params, workflow_run, ctx):
            called.append(action.name)
            return "ok"

        with patch("nautobot_workflow_engine.executors._execute_nautobot_script", side_effect=fake_script):
            _run_workflow_synchronous(run)

        run.refresh_from_db()
        self.assertEqual(run.status, "failed")
        # pre_after and main_never must NOT run due to fail_fast in pre; post_always MUST run
        self.assertEqual(called, ["post_always"])

    def test_main_phase_block_step_failure_continues_remaining_steps_and_post(self):
        from unittest.mock import patch

        defn = {
            "key": "blocked-main-fail",
            "name": "Blocked main fail",
            "inputs": [],
            "actions": [
                {
                    "block": "Main work",
                    "steps": [
                        {"type": "nautobot_script", "name": "m1", "label": "M1", "script": "scripts/a.py"},
                        {"type": "nautobot_script", "name": "m2", "label": "M2", "script": "scripts/a.py"},
                    ],
                },
            ],
            "post_actions": [
                {"type": "nautobot_script", "name": "cleanup", "label": "Cleanup", "script": "scripts/a.py"},
            ],
        }
        wf = save_workflow_definition(defn, source_repo=None)
        run = WorkflowRun.objects.create(workflow=wf, requested_by=self.user, inputs={}, status="running")
        called = []

        def fake_script(action, params, workflow_run, ctx):
            called.append(action.name)
            if action.name == "m1":
                raise RuntimeError("boom in m1")
            return "ok"

        with patch("nautobot_workflow_engine.executors._execute_nautobot_script", side_effect=fake_script):
            _run_workflow_synchronous(run)

        run.refresh_from_db()
        self.assertEqual(run.status, "failed")
        self.assertEqual(called, ["m1", "m2", "cleanup"])

    def test_dry_run_renders_and_skips_action_blocks_correctly(self):
        from nautobot_workflow_engine.dry_run import render_phases

        defn = _blocked_definition()
        phases_false = render_phases(defn, {"apply_now": False}, {}, self.user)
        main_false = next(p["steps"] for p in phases_false if p["phase"] == "main")
        self.assertEqual([s["name"] for s in main_false], ["step_one", "step_two", "outside_step"])
        self.assertFalse(main_false[0]["will_run"])
        self.assertIn("Apply changes", main_false[0]["skip_reason"])
        self.assertFalse(main_false[1]["will_run"])

        phases_true = render_phases(defn, {"apply_now": True}, {}, self.user)
        main_true = next(p["steps"] for p in phases_true if p["phase"] == "main")
        self.assertEqual([s["name"] for s in main_true], ["step_one", "step_two", "outside_step"])
        self.assertTrue(main_true[0]["will_run"])
        self.assertTrue(main_true[1]["will_run"])
        self.assertTrue(main_true[2]["will_run"])

    def test_legacy_pre_block_run_panel_still_renders_cleanly(self):
        wf = save_workflow_definition(_blocked_definition(), source_repo=None)
        # Simulate a historical run recorded before block metadata existed
        legacy_run = WorkflowRun.objects.create(
            workflow=wf,
            requested_by=self.user,
            inputs={"apply_now": True},
            status="success",
            phase_results={"main": {"results": {"step_one": {"status": "success", "return_value": "old"}}}},
        )
        panel = run_step_panel(legacy_run)
        self.assertEqual(panel["phases"][0]["steps"][0]["state"], "success")
