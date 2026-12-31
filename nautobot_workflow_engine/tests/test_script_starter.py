"""Tests for typed starter scripts with workflow inputs and earlier step results."""

import ast
import json

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from rest_framework.test import APIClient

from nautobot_workflow_engine.script_files import (
    check_script,
    parameter_sources,
    parameters_spec,
    render_script,
)

User = get_user_model()
PLUGINS = {"nautobot_workflow_engine": {"scripts_dir": "scripts"}}


@override_settings(PLUGINS_CONFIG=PLUGINS)
class ScriptStarterTestCase(SimpleTestCase):
    """Generated starter scripts unpack typed variables for inputs and earlier steps."""

    def test_starter_unpacks_typed_inputs_and_earlier_step_results(self):
        rows = [
            {
                "name": "device",
                "type": "object",
                "model": "dcim.Device",
                "required": True,
                "help": "Target device",
                "source": "input",
            },
            {"name": "vlan_id", "type": "integer", "required": False, "help": "VLAN ID", "source": "input"},
            {"name": "pre_check", "type": "dict", "required": False, "help": "Result from Pre-check", "source": "step"},
        ]
        spec = parameters_spec(rows)
        sources = parameter_sources(rows)
        text = render_script(path="scripts/apply_vlan.py", title="Apply VLAN", spec=spec, sources=sources)

        self.assertEqual(check_script(text), [])
        ast.parse(text, feature_version=(3, 10))
        self.assertIn("# Workflow inputs", text)
        self.assertIn('device: object = params.get("device")  # dcim.Device — Target device', text)
        self.assertIn('vlan_id: int | None = params.get("vlan_id")  # VLAN ID — optional', text)
        self.assertIn("# Earlier step results", text)
        self.assertIn('pre_check: dict | None = params.get("pre_check")  # Result from Pre-check — optional', text)
        # PARAMETERS dict stays pure (no source key leaked into PARAMETERS)
        self.assertNotIn('"source"', text)

    def test_parameter_sources_ignores_invalid_names_and_unknown_sources(self):
        sources = parameter_sources(
            [
                {"name": "valid_in", "source": "input"},
                {"name": "valid_step", "source": "step"},
                {"name": "other", "source": "unknown"},
                {"name": "bad-name", "source": "input"},
                {"name": "class", "source": "step"},
            ]
        )
        self.assertEqual(sources, {"valid_in": "input", "valid_step": "step"})


@override_settings(PLUGINS_CONFIG=PLUGINS)
class ScriptStarterPreviewApiTestCase(TestCase):
    """The builder script preview API passes source metadata into the starter body."""

    def setUp(self):
        self.user = User.objects.create(username="author", is_superuser=True)
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)
        self.url = reverse("plugins-api:nautobot_workflow_engine-api:builder-script-preview")

    def test_preview_endpoint_returns_grouped_typed_starter(self):
        response = self.client.post(
            self.url,
            data=json.dumps(
                {
                    "name": "Configure port",
                    "title": "Configure port",
                    "parameters": [
                        {
                            "name": "device",
                            "type": "object",
                            "model": "dcim.Device",
                            "required": True,
                            "source": "input",
                        },
                        {"name": "validate_port", "type": "dict", "required": False, "source": "step"},
                    ],
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        content = response.json()["content"]
        self.assertIn("# Workflow inputs", content)
        self.assertIn("# Earlier step results", content)
        self.assertEqual(response.json()["problems"], [])
