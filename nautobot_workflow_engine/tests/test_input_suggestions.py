"""Tests for smart dependent-choice input suggestions and canonical YAML output."""

from django.test import TestCase
from nautobot.dcim.models import Device, Interface
from nautobot.ipam.models import VLAN

from nautobot_workflow_engine.schema.builder_payload import definition_from_builder
from nautobot_workflow_engine.schema.filter_fields import filter_fields_for_model


class InputSuggestionsTestCase(TestCase):
    """Verify filter_fields exposes related models and accepted suggestions compile to canonical filters."""

    def test_interface_device_and_vlan_filter_fields_expose_related_models(self):
        iface_fields = {row["key"]: row for row in filter_fields_for_model(Interface)}
        self.assertIn("device", iface_fields)
        self.assertEqual(iface_fields["device"]["kind"], "object")
        self.assertEqual(iface_fields["device"]["related_model"].lower(), "dcim.device")

        device_fields = {row["key"]: row for row in filter_fields_for_model(Device)}
        self.assertIn("location", device_fields)
        self.assertEqual(device_fields["location"]["related_model"].lower(), "dcim.location")

        vlan_fields = {row["key"]: row for row in filter_fields_for_model(VLAN)}
        self.assertIn("vlan_group", vlan_fields)
        self.assertEqual(vlan_fields["vlan_group"]["related_model"].lower(), "ipam.vlangroup")

    def test_accepted_suggestion_produces_identical_canonical_depends_on_and_filter_query(self):
        payload = {
            "key": "port-change",
            "name": "Port change",
            "inputs": [
                {"key": "device", "label": "Device", "type": "object", "model": "dcim.device", "required": True},
                {
                    "key": "interface",
                    "label": "Interface",
                    "type": "object",
                    "model": "dcim.interface",
                    "required": True,
                    "filter_mode": "visual",
                    "filter_rows": [
                        {"field": "device", "op": "is", "source": "input", "input": "device", "value": ""},
                    ],
                    "depends_on": ["device"],
                },
            ],
            "actions": {
                "pre": [],
                "main": [{"type": "awx", "name": "run_it", "label": "Run it", "template_id": 1}],
                "post": [],
            },
        }
        canonical = definition_from_builder(payload)
        iface = next(item for item in canonical["inputs"] if item["key"] == "interface")
        self.assertEqual(iface["depends_on"], ["device"])
        self.assertIn("device", iface["filter"]["query"])
