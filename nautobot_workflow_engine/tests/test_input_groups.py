"""Tests for nested input groups, optional group conditions, and launch form validation."""

from django.contrib.auth import get_user_model
from django.test import TestCase

from nautobot_workflow_engine.datasources import save_workflow_definition
from nautobot_workflow_engine.forms import DynamicWorkflowForm
from nautobot_workflow_engine.launch_ui import field_spec
from nautobot_workflow_engine.schema.builder_payload import builder_from_definition, definition_from_builder
from nautobot_workflow_engine.schema.normalize import normalize
from nautobot_workflow_engine.schema.validate import validate

User = get_user_model()


def _grouped_definition():
    return {
        "key": "grouped-flow",
        "name": "Grouped flow",
        "inputs": [
            {"key": "configure_vlan", "label": "Configure VLAN", "type": "boolean", "default": False},
            {
                "group": "VLAN options",
                "when": {"all": [{"var": "inputs.configure_vlan", "op": "is_true"}]},
                "inputs": [
                    {"key": "vlan_id", "label": "VLAN ID", "type": "integer", "required": True},
                ],
            },
            {"key": "notes", "label": "Notes", "type": "string", "required": False},
        ],
        "actions": [{"type": "awx", "name": "apply", "label": "Apply", "template_id": 1}],
    }


class InputGroupsTestCase(TestCase):
    """Nested input groups validate, round-trip, persist, and govern form visibility."""

    def test_schema_validation_and_roundtrip(self):
        canonical = normalize(_grouped_definition())
        self.assertEqual(validate(canonical), [])
        payload = builder_from_definition(canonical)
        self.assertEqual(payload["inputs"][1]["group"], "VLAN options")
        self.assertEqual(len(payload["inputs"][1]["inputs"]), 1)
        self.assertEqual(payload["inputs"][2]["key"], "notes")
        rebuilt = definition_from_builder(payload)
        self.assertEqual(rebuilt["inputs"][1]["group"], "VLAN options")
        self.assertEqual(rebuilt["inputs"][1]["inputs"][0]["key"], "vlan_id")
        self.assertEqual(rebuilt["inputs"][2]["key"], "notes")

    def test_invalid_group_heading_results_ref_or_nested_group_produces_field_errors(self):
        bad = {
            "key": "bad-groups",
            "name": "Bad groups",
            "inputs": [
                {"group": "   ", "inputs": []},
                {
                    "group": "Late",
                    "when": {"var": "results.step1.status", "op": "equals", "value": "success"},
                    "inputs": [{"group": "Nested", "inputs": []}],
                },
                {"key": "x", "label": "X", "type": "string"},
            ],
            "actions": [{"type": "awx", "name": "apply", "label": "Apply", "template_id": 1}],
        }
        errors = validate(normalize(bad))
        pointers = {err["pointer"] for err in errors}
        self.assertIn("/inputs/0/group", pointers)
        self.assertIn("/inputs/1/when", pointers)
        self.assertIn("/inputs/1/inputs/0/group", pointers)

    def test_saved_inputs_preserve_group_and_outside_fields_and_validation(self):
        wf = save_workflow_definition(_grouped_definition(), source_repo=None)
        vlan_wi = wf.inputs.get(key="vlan_id")
        notes_wi = wf.inputs.get(key="notes")
        self.assertEqual(vlan_wi.group, "VLAN options")
        self.assertIsNotNone(vlan_wi.group_when)
        self.assertEqual(notes_wi.group, "")
        self.assertIsNone(notes_wi.group_when)

        spec = field_spec(vlan_wi)
        self.assertEqual(spec["group"], "VLAN options")
        self.assertEqual(spec["group_when"]["kind"], "condition")

        # Hidden group skips required validation
        form_hidden = DynamicWorkflowForm(wf, data={"configure_vlan": False, "vlan_id": "", "notes": "ok"})
        self.assertTrue(form_hidden.is_valid(), form_hidden.errors)
        self.assertIsNone(form_hidden.cleaned_data["vlan_id"])

        # Visible group enforces required validation
        form_shown = DynamicWorkflowForm(wf, data={"configure_vlan": True, "vlan_id": "", "notes": "ok"})
        self.assertFalse(form_shown.is_valid())
