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

    def test_yaml_roundtrip_preserves_groups_conditions_and_order(self):
        import yaml

        raw_yaml = yaml.safe_dump(_grouped_definition(), sort_keys=False)
        parsed = yaml.safe_load(raw_yaml)
        canonical = normalize(parsed)
        self.assertEqual(validate(canonical), [])
        wf = save_workflow_definition(canonical, source_repo=None)
        keys = list(wf.inputs.order_by("order").values_list("key", "group"))
        self.assertEqual(keys, [("configure_vlan", ""), ("vlan_id", "VLAN options"), ("notes", "")])

    def test_inner_show_if_and_create_new_inside_group(self):
        defn = {
            "key": "grouped-create-new",
            "name": "Grouped create new",
            "inputs": [
                {"key": "enable_net", "label": "Enable net", "type": "boolean", "default": False},
                {
                    "group": "Network",
                    "when": {"all": [{"var": "inputs.enable_net", "op": "is_true"}]},
                    "inputs": [
                        {
                            "key": "tag_choice",
                            "label": "Tag",
                            "type": "choice",
                            "choices": [
                                {"value": "__create__", "label": "+ Create new"},
                                {"value": "existing", "label": "Existing"},
                            ],
                            "required": True,
                        },
                        {
                            "key": "new_tag_name",
                            "label": "New tag name",
                            "type": "string",
                            "required": True,
                            "show_if": {"tag_choice": "__create__"},
                        },
                    ],
                },
            ],
            "actions": [{"type": "awx", "name": "apply", "label": "Apply", "template_id": 1}],
        }
        wf = save_workflow_definition(defn, source_repo=None)
        # Group hidden -> neither grouped required field blocks submission, and hidden values are cleared
        f_hidden = DynamicWorkflowForm(wf, data={"enable_net": False, "tag_choice": "__create__", "new_tag_name": ""})
        self.assertTrue(f_hidden.is_valid(), f_hidden.errors)
        self.assertIsNone(f_hidden.cleaned_data["tag_choice"])
        self.assertEqual(f_hidden.cleaned_data["new_tag_name"], "")

        # Group visible + existing choice -> inner show_if hides new_tag_name
        f_existing = DynamicWorkflowForm(wf, data={"enable_net": True, "tag_choice": "existing", "new_tag_name": ""})
        self.assertTrue(f_existing.is_valid(), f_existing.errors)

        # Group visible + __create__ -> inner show_if requires new_tag_name and preserves __create__
        f_create_missing = DynamicWorkflowForm(
            wf, data={"enable_net": True, "tag_choice": "__create__", "new_tag_name": ""}
        )
        self.assertFalse(f_create_missing.is_valid())
        self.assertIn("new_tag_name", f_create_missing.errors)

        f_create_ok = DynamicWorkflowForm(
            wf, data={"enable_net": True, "tag_choice": "__create__", "new_tag_name": "prod-tag"}
        )
        self.assertTrue(f_create_ok.is_valid(), f_create_ok.errors)
        self.assertEqual(f_create_ok.cleaned_data["tag_choice"], "__create__")
        self.assertEqual(f_create_ok.cleaned_data["new_tag_name"], "prod-tag")

    def test_builder_launch_preview_and_dry_run_api_with_grouped_inputs(self):
        from django.urls import reverse
        from rest_framework.test import APIClient

        user = User.objects.create(username="grp_api_user", is_superuser=True)
        client = APIClient()
        client.force_authenticate(user=user)
        defn = _grouped_definition()

        # Launch preview renders HTML containing flattened grouped inputs
        prev_url = reverse("plugins-api:nautobot_workflow_engine-api:builder-launch-preview")
        resp = client.post(prev_url, {"definition": defn}, format="json")
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")
        self.assertIn("VLAN ID", html)

        # Dry-run with hidden group skips required vlan_id without form_errors
        dry_url = reverse("plugins-api:nautobot_workflow_engine-api:builder-dry-run")
        r_hide = client.post(
            dry_url, {"definition": defn, "inputs": {"configure_vlan": False, "notes": "hi"}}, format="json"
        )
        self.assertEqual(r_hide.status_code, 200, r_hide.data)
        self.assertEqual(r_hide.data["form_errors"], [])

        # Dry-run with visible group and missing required vlan_id reports form error
        r_show = client.post(
            dry_url, {"definition": defn, "inputs": {"configure_vlan": True, "notes": "hi"}}, format="json"
        )
        self.assertEqual(r_show.status_code, 200, r_show.data)
        self.assertTrue(any(e.get("key") == "vlan_id" for e in r_show.data["form_errors"]))

    def test_approval_scheduled_and_legacy_pre_group_run_compatibility(self):
        from django.utils import timezone

        from nautobot_workflow_engine.models import WorkflowRun

        user = User.objects.create(username="grp_ops_user", is_superuser=True)
        defn = _grouped_definition()
        defn["approval_required"] = True
        wf = save_workflow_definition(defn, source_repo=None)

        # Pending approval & scheduled runs store flat input keys cleanly
        pending = WorkflowRun.objects.create(
            workflow=wf,
            requested_by=user,
            inputs={"configure_vlan": True, "vlan_id": 100, "notes": "approving"},
            status="pending_approval",
        )
        self.assertEqual(pending.inputs["vlan_id"], 100)

        scheduled = WorkflowRun.objects.create(
            workflow=wf,
            requested_by=user,
            inputs={"configure_vlan": False, "vlan_id": None, "notes": "later"},
            status="scheduled",
            scheduled_for=timezone.now(),
        )
        self.assertEqual(scheduled.status, "scheduled")

        # Legacy pre-group run inputs can still populate the new grouped launch form cleanly
        legacy_inputs = {"configure_vlan": True, "vlan_id": 200, "notes": "from-before-groups"}
        form = DynamicWorkflowForm(wf, data=legacy_inputs)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data["vlan_id"], 200)
