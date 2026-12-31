"""Tests for labeled input section headers and optional section conditions."""

from django.contrib.auth import get_user_model
from django.test import TestCase

from nautobot_workflow_engine.datasources import save_workflow_definition
from nautobot_workflow_engine.forms import DynamicWorkflowForm
from nautobot_workflow_engine.launch_ui import field_spec
from nautobot_workflow_engine.schema.builder_payload import builder_from_definition, definition_from_builder
from nautobot_workflow_engine.schema.normalize import normalize
from nautobot_workflow_engine.schema.validate import validate

User = get_user_model()


def _sectioned_definition():
    return {
        "key": "sectioned-flow",
        "name": "Sectioned flow",
        "inputs": [
            {"section": "Basics"},
            {"key": "configure_vlan", "label": "Configure VLAN", "type": "boolean", "default": False},
            {
                "section": "VLAN options",
                "when": {"all": [{"var": "inputs.configure_vlan", "op": "is_true"}]},
            },
            {"key": "vlan_id", "label": "VLAN ID", "type": "integer", "required": True},
        ],
        "actions": [{"type": "awx", "name": "apply", "label": "Apply", "template_id": 1}],
    }


class InputSectionsTestCase(TestCase):
    """Section headers validate, round-trip, persist, and govern form visibility."""

    def test_schema_validation_and_roundtrip(self):
        canonical = normalize(_sectioned_definition())
        self.assertEqual(validate(canonical), [])
        payload = builder_from_definition(canonical)
        self.assertEqual(payload["inputs"][0], {"section": "Basics", "when": ""})
        self.assertEqual(payload["inputs"][2]["section"], "VLAN options")
        rebuilt = definition_from_builder(payload)
        self.assertEqual(rebuilt["inputs"][0], {"section": "Basics"})
        self.assertEqual(rebuilt["inputs"][2]["section"], "VLAN options")

    def test_invalid_section_heading_or_results_ref_produces_field_errors(self):
        bad = {
            "key": "bad-sections",
            "name": "Bad sections",
            "inputs": [
                {"section": "   "},
                {"section": "Late", "when": {"var": "results.step1.status", "op": "equals", "value": "success"}},
                {"key": "x", "label": "X", "type": "string"},
            ],
            "actions": [{"type": "awx", "name": "apply", "label": "Apply", "template_id": 1}],
        }
        errors = validate(normalize(bad))
        pointers = {err["pointer"] for err in errors}
        self.assertIn("/inputs/0/section", pointers)
        self.assertIn("/inputs/1/when", pointers)

    def test_saved_inputs_carry_section_and_hidden_section_skips_required_validation(self):
        wf = save_workflow_definition(_sectioned_definition(), source_repo=None)
        vlan_wi = wf.inputs.get(key="vlan_id")
        self.assertEqual(vlan_wi.section, "VLAN options")
        spec = field_spec(vlan_wi)
        self.assertEqual(spec["section"], "VLAN options")
        self.assertEqual(spec["section_when"]["kind"], "condition")

        # When configure_vlan is False, the VLAN options section is hidden so vlan_id is cleared like any hidden input
        form_hidden = DynamicWorkflowForm(wf, data={"configure_vlan": "", "vlan_id": "100"})
        self.assertTrue(form_hidden.is_valid(), form_hidden.errors)
        self.assertIsNone(form_hidden.cleaned_data["vlan_id"])

        # When configure_vlan is True, the VLAN options section is visible so vlan_id is retained
        form_shown = DynamicWorkflowForm(wf, data={"configure_vlan": "on", "vlan_id": "100"})
        self.assertTrue(form_shown.is_valid(), form_shown.errors)
        self.assertEqual(form_shown.cleaned_data["vlan_id"], 100)
