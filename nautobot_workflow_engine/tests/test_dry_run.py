"""Preview run renders conditions and parameters and does not execute anything."""

import json
import time
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from nautobot.extras.models import ObjectChange, ScheduledJob, Tag
from rest_framework.test import APIClient

from nautobot_workflow_engine.dry_run import dry_run
from nautobot_workflow_engine.forms import DynamicWorkflowForm
from nautobot_workflow_engine.models import IssueEmailChannel, Workflow, WorkflowInput, WorkflowRun
from nautobot_workflow_engine.tests.test_builder_views import grant

User = get_user_model()

DEFINITION = {
    "key": "reboot-device",
    "name": "Reboot device",
    "inputs": [
        {"key": "confirm", "label": "Confirm", "type": "boolean", "required": True},
        {"key": "device", "label": "Device", "type": "string", "help_text": "Which device", "placeholder": "edge-01"},
    ],
    "actions": [
        {
            "type": "awx",
            "name": "reboot",
            "when": "{{ inputs.confirm }}",
            "template_id": 42,
            "extra_vars": {"device": "{{ inputs.device }}"},
        }
    ],
}


class DryRunTestCase(TestCase):
    """Rendering, skips, strict undefined, and the promise of no side effects."""

    def setUp(self):
        self.user = User.objects.create(username="dry-runner")
        grant(self.user, ["view", "add", "change"], Workflow)

    def test_false_condition_skips_and_true_renders_parameters(self):
        skipped = dry_run(DEFINITION, {"confirm": False, "device": "edge-01"}, {}, self.user)
        step = skipped["phases"][1]["steps"][0]
        self.assertFalse(step["will_run"])
        self.assertEqual(step["when_rendered"], "False")
        self.assertIn("only true/1/yes/on/y run", step["skip_reason"])

        ran = dry_run(DEFINITION, {"confirm": True, "device": "edge-01"}, {}, self.user)
        step = ran["phases"][1]["steps"][0]
        self.assertTrue(step["will_run"])
        self.assertEqual(step["params"]["device"], "edge-01")
        self.assertEqual(ran["form_errors"], [])

    def test_strict_undefined_is_an_error(self):
        definition = json.loads(json.dumps(DEFINITION))
        definition["actions"][0]["when"] = "{{ inputs.missing }}"
        result = dry_run(definition, {"confirm": True, "device": "edge-01"}, {}, self.user)
        step = result["phases"][1]["steps"][0]
        self.assertFalse(step["will_run"])
        lowered = step["error"].lower()
        self.assertTrue("undefined" in lowered or "no attribute" in lowered, step["error"])

    def test_dry_run_does_not_execute(self):
        runs = WorkflowRun.objects.count()
        jobs = ScheduledJob.objects.count()
        changes = ObjectChange.objects.count()
        with patch("nautobot_workflow_engine.executors.run_workflow") as execute:
            dry_run(DEFINITION, {"confirm": True, "device": "edge-01"}, {}, self.user)
        execute.assert_not_called()
        self.assertEqual(WorkflowRun.objects.count(), runs)
        self.assertEqual(ScheduledJob.objects.count(), jobs)
        self.assertEqual(ObjectChange.objects.count(), changes)

    def test_preview_run_api_never_executes_scripts_or_awx(self):
        """The builder's Preview run: resolves inputs, evaluates conditions, renders parameters. Nothing runs."""
        definition = json.loads(json.dumps(DEFINITION))
        definition["pre_actions"] = [
            {
                "type": "nautobot",
                "name": "check",
                "script": "scripts/check.py",
                "with": {"device": "{{ inputs.device }}"},
            }
        ]
        definition["post_actions"] = [
            {"type": "nautobot", "name": "note", "script": "scripts/note.py", "when": "{{ not inputs.confirm }}"}
        ]
        client = APIClient()
        client.force_authenticate(self.user)
        runs = WorkflowRun.objects.count()
        jobs = ScheduledJob.objects.count()
        with (
            patch("nautobot_workflow_engine.executors.run_workflow") as run_workflow,
            patch("nautobot_workflow_engine.executors._run_nautobot_script") as run_script,
            patch("nautobot_workflow_engine.executors._run_awx_action") as run_awx,
            patch("nautobot_workflow_engine.executors.requests.post") as post,
        ):
            response = client.post(
                reverse("plugins-api:nautobot_workflow_engine-api:builder-dry-run"),
                data=json.dumps({"definition": definition, "inputs": {"confirm": True, "device": "edge-01"}}),
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 200, response.content)
        for mocked in (run_workflow, run_script, run_awx, post):
            mocked.assert_not_called()
        self.assertEqual(WorkflowRun.objects.count(), runs)
        self.assertEqual(ScheduledJob.objects.count(), jobs)
        phases = {block["phase"]: block["steps"] for block in response.data["phases"]}
        self.assertEqual(phases["pre"][0]["params"], {"device": "edge-01"})
        self.assertTrue(phases["main"][0]["will_run"])
        self.assertEqual(phases["main"][0]["params"], {"device": "edge-01"})
        self.assertFalse(phases["post"][0]["will_run"])
        self.assertIn("skipped", phases["post"][0]["skip_reason"])

    def test_preview_run_reports_missing_inputs_before_any_step(self):
        result = dry_run(DEFINITION, {"device": "edge-01"}, {}, self.user)
        self.assertEqual(result["phases"], [])
        self.assertEqual([error["key"] for error in result["form_errors"]], ["confirm"])

    def test_timeout_and_output_cap(self):
        def slow(*_args, **_kwargs):
            time.sleep(0.4)
            return []

        with patch("nautobot_workflow_engine.dry_run.render_phases", slow):
            stopped = dry_run(DEFINITION, {"confirm": True, "device": "edge-01"}, {}, self.user, timeout=0.05)
        self.assertIn("stopped", stopped["error"])
        self.assertEqual(stopped["phases"], [])

        huge = json.loads(json.dumps(DEFINITION))
        huge["actions"][0]["when"] = "{{ 'x' * 80 }}"
        capped = dry_run(huge, {"confirm": True, "device": "edge-01"}, {}, self.user, max_output=16)
        self.assertIn("1 MB", capped["phases"][1]["steps"][0]["error"])

    def test_api_accepts_a_definition_and_a_saved_workflow(self):
        client = APIClient()
        client.force_authenticate(self.user)
        preview = client.post(
            reverse("plugins-api:nautobot_workflow_engine-api:builder-dry-run"),
            data=json.dumps({"definition": DEFINITION, "inputs": {"confirm": False, "device": "edge-01"}}),
            content_type="application/json",
        )
        self.assertEqual(preview.status_code, 200, preview.content)
        self.assertFalse(preview.data["phases"][1]["steps"][0]["will_run"])

        workflow = Workflow.objects.create(key="reboot-device", name="Reboot device", raw_definition=DEFINITION)
        saved = client.post(
            reverse("plugins-api:nautobot_workflow_engine-api:workflow-dry-run", kwargs={"key": workflow.key}),
            data=json.dumps({"inputs": {"confirm": True, "device": "edge-01"}}),
            content_type="application/json",
        )
        self.assertEqual(saved.status_code, 200, saved.content)
        self.assertTrue(saved.data["phases"][1]["steps"][0]["will_run"])

    def test_help_text_and_placeholder_reach_the_launch_form(self):
        workflow = Workflow.objects.create(key="help-device", name="Help device", raw_definition={})
        WorkflowInput.objects.create(
            workflow=workflow,
            key="reason",
            label="Reason",
            input_type="string",
            help_text="Why this device is rebooting",
            placeholder="power supply",
        )
        form = DynamicWorkflowForm(workflow)
        field = form.fields["reason"]
        self.assertEqual(field.help_text, "Why this device is rebooting")
        self.assertEqual(field.widget.attrs["placeholder"], "power supply")


LIST_DEFINITION = {
    "key": "tag-many",
    "name": "Tag many",
    "inputs": [
        {"key": "tags", "label": "Tags", "type": "multiobject", "model": "extras.tag", "required": True},
        {
            "key": "modes",
            "label": "Modes",
            "type": "multichoice",
            "choices": [{"value": "soft", "label": "Soft"}, {"value": "hard", "label": "Hard"}],
        },
        {"key": "names", "label": "Names", "type": "list"},
    ],
    "actions": [
        {
            "type": "script",
            "name": "apply",
            "with": {
                "tags": "{{ inputs.tags | map(attribute='name') | join(',') }}",
                "modes": "{{ inputs.modes | join(',') }}",
                "names": "{{ inputs.names | join(',') }}",
            },
        }
    ],
}


class DryRunListInputsTestCase(TestCase):
    """Preview run accepts several picked objects, choices and list items, like a real launch."""

    def setUp(self):
        self.user = User.objects.create(username="dry-runner-lists")
        grant(self.user, ["view", "add", "change"], Workflow)
        grant(self.user, ["view"], Tag)
        self.first = Tag.objects.create(name="preview-first")
        self.second = Tag.objects.create(name="preview-second")

    def _params(self, inputs):
        result = dry_run(LIST_DEFINITION, inputs, {}, self.user)
        self.assertEqual(result["form_errors"], [])
        return result["phases"][1]["steps"][0]["params"]

    def test_several_objects_are_accepted(self):
        params = self._params(
            {
                "tags": [str(self.first.pk), str(self.second.pk)],
                "modes": ["soft", "hard"],
                "names": ["a", "b"],
            }
        )
        self.assertEqual(params["tags"], "preview-first,preview-second")
        self.assertEqual(params["modes"], "soft,hard")
        self.assertEqual(params["names"], "a,b")

    def test_one_object_in_a_list_and_json_text_are_accepted(self):
        self.assertEqual(self._params({"tags": [str(self.first.pk)]})["tags"], "preview-first")
        self.assertEqual(self._params({"tags": json.dumps([str(self.second.pk)])})["tags"], "preview-second")

    def test_picked_objects_with_names_are_accepted(self):
        picked = [{"id": str(self.first.pk), "name": "x"}, {"id": str(self.second.pk), "name": "y"}]
        self.assertEqual(self._params({"tags": picked})["tags"], "preview-first,preview-second")

    def test_missing_object_is_still_reported(self):
        result = dry_run(
            LIST_DEFINITION, {"tags": [str(self.first.pk), "00000000-0000-0000-0000-000000000000"]}, {}, self.user
        )
        self.assertEqual(result["phases"], [])
        self.assertEqual([error["key"] for error in result["form_errors"]], ["tags"])

    def test_malformed_object_id_is_reported_not_raised(self):
        result = dry_run(LIST_DEFINITION, {"tags": ["not-an-id"]}, {}, self.user)
        self.assertEqual(result["phases"], [])
        self.assertEqual([error["key"] for error in result["form_errors"]], ["tags"])


def _object_definition(key, model, *, when=None, params=None):
    action = {"type": "script", "name": "apply", "with": params or {}}
    if when is not None:
        action["when"] = when
    return {
        "key": f"preview-{key}",
        "name": f"Preview {key}",
        "inputs": [{"key": key, "label": key.title(), "type": "object", "model": model, "required": True}],
        "actions": [action],
    }


class DryRunObjectProxyTestCase(TransactionTestCase):
    """Preview run shows picked objects the way a real run does: attributes resolve, str() is the PK."""

    # Preview renders in a worker thread with its own DB connection, which cannot see rows
    # inside a TestCase transaction, so related objects (status, secrets_group) need committed data.

    def setUp(self):
        from nautobot.dcim.models import Device, DeviceType, Location, LocationType, Manufacturer
        from nautobot.extras.models import Contact, Role, Status
        from nautobot.ipam.models import Namespace, Prefix

        self.user = User.objects.create(username="dry-runner-objects")
        grant(self.user, ["view", "add", "change"], Workflow)
        for model in (Device, Location, Prefix, Contact, Tag):
            grant(self.user, ["view"], model)
        active, _ = Status.objects.get_or_create(name="Active")
        active.content_types.add(*ContentType.objects.get_for_models(Device, Location, Prefix).values())
        location_type = LocationType.objects.create(name="Proxy Site")
        location_type.content_types.add(ContentType.objects.get_for_model(Device))
        location = Location.objects.create(name="Proxy Lab", location_type=location_type, status=active)
        manufacturer = Manufacturer.objects.create(name="Proxy Vendor")
        device_type = DeviceType.objects.create(manufacturer=manufacturer, model="PX-1")
        role = Role.objects.create(name="Proxy Leaf")
        role.content_types.add(ContentType.objects.get_for_model(Device))
        self.device = Device.objects.create(
            name="leaf-px-01", device_type=device_type, role=role, location=location, status=active
        )
        self.prefix = Prefix.objects.create(
            prefix="10.88.0.0/24", namespace=Namespace.objects.get_or_create(name="Global")[0], status=active
        )
        self.contact = Contact.objects.create(name="Proxy Contact", email="proxy@example.invalid")

    def _step(self, definition, inputs, user=None):
        result = dry_run(definition, inputs, {}, user or self.user)
        self.assertEqual(result["form_errors"], [])
        return result["phases"][1]["steps"][0]

    def test_contact_email_resolves_in_with_and_when(self):
        definition = _object_definition(
            "contact",
            "extras.contact",
            when="{{ inputs.contact.email == 'proxy@example.invalid' }}",
            params={"email": "{{ inputs.contact.email }}", "name": "{{ inputs.contact.name }}"},
        )
        step = self._step(definition, {"contact": str(self.contact.pk)})
        self.assertEqual(step["error"], "")
        self.assertTrue(step["will_run"])
        self.assertEqual(step["params"], {"email": "proxy@example.invalid", "name": "Proxy Contact"})

    def test_prefix_attributes_resolve(self):
        definition = _object_definition(
            "prefix",
            "ipam.prefix",
            params={
                "prefix": "{{ inputs.prefix.prefix }}",
                "netmask": "{{ inputs.prefix.prefix.netmask }}",
                "length": "{{ inputs.prefix.prefix.prefixlen }}",
            },
        )
        step = self._step(definition, {"prefix": str(self.prefix.pk)})
        self.assertEqual(step["error"], "")
        self.assertEqual(step["params"], {"prefix": "10.88.0.0/24", "netmask": "255.255.255.0", "length": "24"})

    def test_device_related_attributes_resolve_in_when(self):
        definition = _object_definition(
            "device",
            "dcim.device",
            when="{{ inputs.device.status.name == 'Active' and inputs.device.location.name == 'Proxy Lab' }}",
            params={"slug": "{{ inputs.device.location.name }}", "status": "{{ inputs.device.status.name }}"},
        )
        step = self._step(definition, {"device": str(self.device.pk)})
        self.assertEqual(step["error"], "")
        self.assertTrue(step["will_run"])
        self.assertEqual(step["params"], {"slug": "Proxy Lab", "status": "Active"})

    def test_bare_object_renders_primary_key(self):
        definition = _object_definition(
            "device",
            "dcim.device",
            params={"device": "{{ inputs.device }}", "id": "{{ inputs.device.id }}"},
        )
        step = self._step(definition, {"device": str(self.device.pk)})
        self.assertEqual(step["params"]["device"], str(self.device.pk))
        self.assertEqual(step["params"]["id"], str(self.device.pk))
        json.dumps(step["params"])

    def test_misspelled_attribute_fails_under_strict_undefined(self):
        definition = _object_definition("device", "dcim.device", params={"name": "{{ inputs.device.nmae }}"})
        step = self._step(definition, {"device": str(self.device.pk)})
        self.assertFalse(step["will_run"])
        lowered = step["error"].lower()
        self.assertTrue("undefined" in lowered or "no attribute" in lowered, step["error"])

    def test_misspelled_attribute_in_when_fails(self):
        definition = _object_definition("device", "dcim.device", when="{{ inputs.device.nmae }}")
        step = self._step(definition, {"device": str(self.device.pk)})
        self.assertFalse(step["will_run"])
        self.assertTrue(step["error"], step)

    def test_sandbox_blocks_private_denied_and_mutating_attributes(self):
        blocked = [
            "inputs.device._original_obj",
            "inputs.device._meta",
            "inputs.device._pk",
            "inputs.device.save()",
            "inputs.device.delete()",
            "inputs.device.objects",
            "inputs.device.objects.all()",
        ]
        for expression in blocked:
            with self.subTest(expression=expression):
                definition = _object_definition("device", "dcim.device", params={"x": "{{ " + expression + " }}"})
                step = self._step(definition, {"device": str(self.device.pk)})
                self.assertTrue(step["error"], f"{expression} rendered {step['params']!r}")
                self.assertNotIn("leaf-px-01", json.dumps(step["params"]))
        self.device.refresh_from_db()
        self.assertEqual(self.device.name, "leaf-px-01")

    def test_sandbox_blocks_bracket_lookups_too(self):
        for expression in ["inputs.device['_original_obj']", "inputs.device['objects']", "inputs.device['save']()"]:
            with self.subTest(expression=expression):
                definition = _object_definition("device", "dcim.device", params={"x": "{{ " + expression + " }}"})
                step = self._step(definition, {"device": str(self.device.pk)})
                self.assertTrue(step["error"], f"{expression} rendered {step['params']!r}")

    def test_sandbox_blocks_sensitive_related_models(self):
        from nautobot.extras.models import SecretsGroup

        channel = IssueEmailChannel.objects.create(
            name="proxy-mail",
            host="smtp.example.invalid",
            from_address="noreply@example.invalid",
            secrets_group=SecretsGroup.objects.create(name="proxy-secrets"),
        )
        grant(self.user, ["view"], IssueEmailChannel)
        for expression in ("inputs.channel.secrets_group.name", "inputs.channel.secrets_group.secrets.all()"):
            with self.subTest(expression=expression):
                definition = _object_definition(
                    "channel", "nautobot_workflow_engine.issueemailchannel", params={"x": "{{ " + expression + " }}"}
                )
                step = self._step(definition, {"channel": str(channel.pk)})
                self.assertTrue(step["error"], f"{expression} rendered {step['params']!r}")
                self.assertNotIn("proxy-secrets", json.dumps(step["params"]))

    def test_view_permission_is_still_enforced(self):
        other = User.objects.create(username="dry-runner-no-device-view")
        grant(other, ["view", "add", "change"], Workflow)
        definition = _object_definition("device", "dcim.device", params={"name": "{{ inputs.device.name }}"})
        result = dry_run(definition, {"device": str(self.device.pk)}, {}, other)
        self.assertEqual([error["key"] for error in result["form_errors"]], ["device"])
        self.assertEqual(result["phases"], [])

    def test_create_new_choice_is_kept_as_text(self):
        definition = _object_definition("contact", "extras.contact", params={"choice": "{{ inputs.contact }}"})
        step = self._step(definition, {"contact": "__create__"})
        self.assertEqual(step["params"], {"choice": "__create__"})

    def test_runtime_proxy_is_unchanged_and_preview_proxy_is_strict(self):
        from nautobot_workflow_engine.executors import ObjectProxy, build_object_proxy

        runtime = build_object_proxy(self.device)
        self.assertIsInstance(runtime, ObjectProxy)
        self.assertEqual(runtime["id"], self.device.pk)
        self.assertEqual(str(runtime), str(self.device.pk))
        self.assertIsNone(runtime.nmae)
        self.assertIsNone(runtime["nmae"])
        self.assertEqual(runtime.status.name, "Active")

        preview = build_object_proxy(self.device, strict=True)
        self.assertEqual(preview["id"], str(self.device.pk))
        with self.assertRaises(AttributeError):
            preview.nmae
        with self.assertRaises(KeyError):
            preview["nmae"]
        for proxy in (runtime, preview):
            with self.assertRaises(AttributeError):
                proxy.objects
            with self.assertRaises(AttributeError):
                proxy._original_obj_proxy_probe


SHOW_IF_DEFINITION = {
    "key": "preview-show-if",
    "name": "Preview show if",
    "inputs": [
        {
            "key": "poc_exists",
            "label": "Point of contact",
            "type": "object",
            "model": "extras.contact",
            "required": True,
        },
        {
            "key": "poc_name",
            "label": "New contact name",
            "type": "string",
            "required": True,
            "show_if": {"poc_exists": "__create__"},
        },
        {
            "key": "poc_email",
            "label": "New contact email",
            "type": "string",
            "show_if": "{{ inputs.poc_exists == '__create__' }}",
        },
        {
            "key": "reason",
            "label": "Reason",
            "type": "string",
            "required": True,
            "show_if": "{{ inputs.poc_exists == '__create__' }}",
        },
    ],
    "actions": [
        {
            "type": "script",
            "name": "record",
            "with": {"who": "{{ 'new' if inputs.poc_exists == '__create__' else inputs.poc_exists }}"},
        }
    ],
}


class DryRunShowIfRequiredTestCase(TestCase):
    """Preview run does not require inputs that show_if hides, and still requires them when shown."""

    def setUp(self):
        from nautobot.extras.models import Contact

        self.user = User.objects.create(username="dry-runner-show-if")
        grant(self.user, ["view", "add", "change"], Workflow)
        grant(self.user, ["view"], Contact)
        self.contact = Contact.objects.create(name="Show If Contact", email="showif@example.invalid")

    def _cleaned(self, inputs):
        from nautobot_workflow_engine.dry_run import _clean_form, _input_rows

        errors, cleaned = _clean_form(_input_rows(SHOW_IF_DEFINITION), inputs, self.user)
        self.assertEqual(errors, [])
        return cleaned

    def test_hidden_required_inputs_do_not_block_preview(self):
        result = dry_run(SHOW_IF_DEFINITION, {"poc_exists": str(self.contact.pk)}, {}, self.user)
        self.assertEqual(result["form_errors"], [])
        self.assertEqual(self._cleaned({"poc_exists": str(self.contact.pk)})["poc_name"], "")
        self.assertEqual(result["phases"][1]["steps"][0]["params"], {"who": str(self.contact.pk)})

    def test_hidden_required_inputs_with_blank_values_do_not_block_preview(self):
        inputs = {"poc_exists": str(self.contact.pk), "poc_name": "", "reason": ""}
        result = dry_run(SHOW_IF_DEFINITION, inputs, {}, self.user)
        self.assertEqual(result["form_errors"], [])

    def test_visible_required_inputs_still_error_when_blank(self):
        result = dry_run(SHOW_IF_DEFINITION, {"poc_exists": "__create__"}, {}, self.user)
        self.assertEqual(result["phases"], [])
        self.assertEqual(
            sorted(error["key"] for error in result["form_errors"]),
            ["poc_name", "reason"],
        )
        self.assertTrue(all(error["message"] == "This field is required." for error in result["form_errors"]))

    def test_visible_required_inputs_pass_when_filled(self):
        inputs = {"poc_exists": "__create__", "poc_name": "New Person", "reason": "New hire"}
        result = dry_run(SHOW_IF_DEFINITION, inputs, {}, self.user)
        self.assertEqual(result["form_errors"], [])
        self.assertEqual(self._cleaned(inputs)["poc_name"], "New Person")

    def test_switching_back_to_an_existing_object_clears_hidden_values(self):
        stale = {
            "poc_exists": str(self.contact.pk),
            "poc_name": "Left over",
            "poc_email": "left@example.invalid",
            "reason": "Left over",
        }
        result = dry_run(SHOW_IF_DEFINITION, stale, {}, self.user)
        self.assertEqual(result["form_errors"], [])
        cleaned = self._cleaned(stale)
        self.assertEqual(cleaned["poc_name"], "")
        self.assertEqual(cleaned["poc_email"], "")
        self.assertEqual(cleaned["reason"], "")

    def test_template_printing_a_hidden_input_renders_empty_string(self):
        definition = json.loads(json.dumps(SHOW_IF_DEFINITION))
        definition["actions"][0]["with"] = {
            "name": "[{{ inputs.poc_name }}]",
            "email": "[{{ inputs.poc_email }}]",
            "reason": "[{{ inputs.reason }}]",
        }
        stale = {"poc_exists": str(self.contact.pk), "poc_name": "Left over", "reason": "Left over"}
        for inputs in ({"poc_exists": str(self.contact.pk)}, stale):
            with self.subTest(inputs=inputs):
                result = dry_run(definition, inputs, {}, self.user)
                self.assertEqual(result["form_errors"], [])
                self.assertEqual(
                    result["phases"][1]["steps"][0]["params"], {"name": "[]", "email": "[]", "reason": "[]"}
                )

    def test_template_printing_a_shown_input_keeps_its_value(self):
        definition = json.loads(json.dumps(SHOW_IF_DEFINITION))
        definition["actions"][0]["with"] = {"name": "[{{ inputs.poc_name }}]"}
        inputs = {"poc_exists": "__create__", "poc_name": "New Person", "reason": "New hire"}
        result = dry_run(definition, inputs, {}, self.user)
        self.assertEqual(result["form_errors"], [])
        self.assertEqual(result["phases"][1]["steps"][0]["params"], {"name": "[New Person]"})

    def test_child_of_a_hidden_input_is_hidden_too(self):
        from nautobot_workflow_engine.dry_run import _clean_form, _input_rows

        definition = json.loads(json.dumps(SHOW_IF_DEFINITION))
        definition["inputs"].append(
            {"key": "detail", "label": "Detail", "type": "string", "required": True, "depends_on": ["poc_name"]}
        )
        rows = _input_rows(definition)
        errors, cleaned = _clean_form(rows, {"poc_exists": str(self.contact.pk), "poc_name": "Left over"}, self.user)
        self.assertEqual(errors, [])
        self.assertEqual(cleaned["detail"], "")
        errors, _ = _clean_form(
            rows, {"poc_exists": "__create__", "poc_name": "New Person", "reason": "New hire"}, self.user
        )
        self.assertEqual([error["key"] for error in errors], ["detail"])

    def test_jinja_show_if_error_hides_the_input_like_the_launch_form(self):
        from nautobot_workflow_engine.dry_run import _input_rows, _is_visible

        definition = json.loads(json.dumps(SHOW_IF_DEFINITION))
        definition["inputs"][3]["show_if"] = "{{ inputs.missing_input }}"
        rows = {row.key: row for row in _input_rows(definition)}
        self.assertFalse(_is_visible(rows["reason"], {"poc_exists": "__create__"}))
        self.assertFalse(_is_visible(rows["poc_name"], {"poc_exists": str(self.contact.pk)}))
        self.assertTrue(_is_visible(rows["poc_name"], {"poc_exists": "__create__"}))
        self.assertTrue(_is_visible(rows["poc_exists"], {}))
