"""Templates cannot read or probe credential fields through related objects, managers, or querysets."""

import json

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.test import TestCase, TransactionTestCase
from jinja2.exceptions import SecurityError
from nautobot.dcim.models import Device, DeviceType, Location, LocationType, Manufacturer
from nautobot.extras.models import Contact, Note, Role, Status, Tag

from nautobot_workflow_engine.dry_run import dry_run
from nautobot_workflow_engine.executors import _build_enhanced_inputs_context, _render, build_object_proxy
from nautobot_workflow_engine.models import Workflow, WorkflowInput
from nautobot_workflow_engine.tests.test_builder_views import grant
from nautobot_workflow_engine.tests.test_dry_run import _object_definition

User = get_user_model()

# Placeholder strings only: every blocked expression fails before a query runs.
BLOCKED = [
    "inputs.target.notes.filter(user__password__startswith='x').count()",
    "inputs.target.notes.filter(user__password__regex='^x').exists()",
    "inputs.target.notes.exclude(user__password='').count()",
    "inputs.target.notes.values('user__password')|list",
    "inputs.target.notes.values_list('user__password', flat=True)|list",
    "inputs.target.notes.order_by('user__password')|list",
    "inputs.target.notes.order_by('-user__password')|list",
    "inputs.target.notes.filter(user__tokens__key__startswith='x').count()",
    "inputs.target.notes.values_list('user__tokens__key')|list",
    "inputs.target.notes.values('user__tokens__key')|list",
    "inputs.target.notes.first().user.password",
    "inputs.target.notes.first().user['password']",
    "inputs.target.notes.first()['user'].password",
    "inputs.target.notes|map(attribute='user')|map(attribute='password')|list",
    "inputs.target.notes.first().user.tokens.all()|list",
    "inputs.target.notes.first().user.get_sensitive_field('password')",
    "inputs.target.notes.query",
]

ALLOWED = {
    "inputs.target.notes.count()": "1",
    "inputs.target.notes.first().user_name": "sandbox-author",
    "inputs.target.notes.values('user__username')|list|first": "{'user__username': 'sandbox-author'}",
    "inputs.target.notes.filter(user__username__startswith='sandbox').count()": "1",
    "inputs.target.notes.all()|list|length": "1",
    "inputs.target.tags.all()|map(attribute='name')|list": "['sandbox-tag']",
    "inputs.target.tags.count()": "1",
}


def _seed(testcase):
    testcase.author = User.objects.create(username="sandbox-author")
    active, _ = Status.objects.get_or_create(name="Active")
    active.content_types.add(*ContentType.objects.get_for_models(Device, Location).values())
    location_type = LocationType.objects.create(name="Sandbox Site")
    location_type.content_types.add(ContentType.objects.get_for_model(Device))
    location = Location.objects.create(name="Sandbox Lab", location_type=location_type, status=active)
    manufacturer = Manufacturer.objects.create(name="Sandbox Vendor")
    device_type = DeviceType.objects.create(manufacturer=manufacturer, model="SB-1")
    role = Role.objects.create(name="Sandbox Leaf")
    role.content_types.add(ContentType.objects.get_for_model(Device))
    testcase.device = Device.objects.create(
        name="leaf-sb-01", device_type=device_type, role=role, location=location, status=active
    )
    tag = Tag.objects.create(name="sandbox-tag")
    tag.content_types.add(ContentType.objects.get_for_model(Device))
    testcase.device.tags.add(tag)
    Note.objects.create(assigned_object=testcase.device, user=testcase.author, user_name="sandbox-author", note="hello")
    testcase.contact = Contact.objects.create(name="Sandbox Contact", email="sandbox@example.invalid")


def _outcome(template, context, env=None):
    try:
        return _render(template, context, env=env)
    except Exception as exc:  # noqa: BLE001 - the test compares failures too
        return exc


class RelatedLookupSandboxTestCase(TestCase):
    """Direct rendering with the proxy real runs use, and with the strict proxy Preview run uses."""

    def setUp(self):
        _seed(self)

    def _contexts(self):
        return {
            "runtime": {"inputs": {"target": build_object_proxy(self.device)}},
            "preview": {"inputs": {"target": build_object_proxy(self.device, strict=True)}},
        }

    def test_secret_traversals_are_blocked(self):
        for mode, context in self._contexts().items():
            for expression in BLOCKED:
                with self.subTest(mode=mode, expression=expression):
                    outcome = _outcome("{{ " + expression + " }}", context)
                    if expression.endswith(".query"):
                        # An unsafe attribute renders as empty rather than raising.
                        self.assertEqual(outcome, "", f"{expression} rendered {outcome!r}")
                        continue
                    self.assertIsInstance(outcome, Exception, f"{expression} rendered {outcome!r}")
                    text = str(outcome).lower()
                    self.assertTrue(
                        isinstance(outcome, SecurityError) or "unsafe" in text or "sensitive" in text,
                        f"{expression}: {type(outcome).__name__}: {outcome}",
                    )

    def test_legitimate_related_reads_still_render(self):
        for mode, context in self._contexts().items():
            for expression, expected in ALLOWED.items():
                with self.subTest(mode=mode, expression=expression):
                    self.assertEqual(_outcome("{{ " + expression + " }}", context), expected)
            self.assertEqual(_outcome("{{ inputs.target.location.name }}", context), "Sandbox Lab")
            self.assertEqual(_outcome("{{ inputs.target.status.name }}", context), "Active")

    def test_contact_email_still_renders(self):
        for strict in (False, True):
            proxy = build_object_proxy(self.contact, strict=strict)
            self.assertEqual(
                _render("{{ inputs.poc_exists.email }}", {"inputs": {"poc_exists": proxy}}), "sandbox@example.invalid"
            )

    def test_bare_projection_of_users_or_tokens_drops_secret_columns(self):
        notes = self.device.notes
        user = notes.first().user
        for queryset in (User.objects.all(), user.tokens.all()):
            for method in ("values", "values_list"):
                with self.subTest(model=queryset.model.__name__, method=method):
                    rows = _render(
                        "{{ qs." + method + "()|list }}",
                        {"qs": queryset},
                    )
                    self.assertNotIn("password", rows)
                    self.assertNotIn("'key'", rows)

    def test_picked_user_shows_identity_but_no_secrets(self):
        for strict in (False, True):
            proxy = build_object_proxy(self.author, strict=strict)
            self.assertEqual(_render("{{ u.username }}", {"u": proxy}), "sandbox-author")
            for expression in ("u.password", "u['password']", "u.tokens.all()|list"):
                with self.subTest(strict=strict, expression=expression):
                    outcome = _outcome("{{ " + expression + " }}", {"u": proxy})
                    self.assertTrue(outcome in ("", None) or isinstance(outcome, Exception), outcome)


class RuntimeAndPreviewSandboxTestCase(TransactionTestCase):
    """The same checks through the real-run input context and through Preview run."""

    def setUp(self):
        _seed(self)
        self.user = User.objects.create(username="sandbox-runner")
        grant(self.user, ["view", "add", "change"], Workflow)
        grant(self.user, ["view"], Device)
        self.workflow = Workflow.objects.create(
            name="Sandbox runtime", key="sandbox-runtime", enabled=True, raw_definition=""
        )
        WorkflowInput.objects.create(
            workflow=self.workflow,
            key="target",
            label="Target",
            input_type="object",
            content_type=ContentType.objects.get_for_model(Device),
        )

    def test_runtime_context_blocks_secret_traversals(self):
        context = {"inputs": _build_enhanced_inputs_context(self.workflow, {"target": str(self.device.pk)})}
        self.assertEqual(context["inputs"]["target"].location.name, "Sandbox Lab")
        for expression in BLOCKED:
            with self.subTest(expression=expression):
                outcome = _outcome("{{ " + expression + " }}", context)
                if expression.endswith(".query"):
                    self.assertEqual(outcome, "", f"{expression} rendered {outcome!r}")
                    continue
                self.assertIsInstance(outcome, Exception, f"{expression} rendered {outcome!r}")
        for expression, expected in ALLOWED.items():
            with self.subTest(expression=expression):
                self.assertEqual(_outcome("{{ " + expression + " }}", context), expected)

    def _preview(self, expression):
        definition = _object_definition("target", "dcim.device", params={"x": "{{ " + expression + " }}"})
        result = dry_run(definition, {"target": str(self.device.pk)}, {}, self.user)
        self.assertEqual(result["form_errors"], [])
        return result["phases"][1]["steps"][0]

    def test_preview_blocks_secret_traversals(self):
        for expression in BLOCKED:
            with self.subTest(expression=expression):
                step = self._preview(expression)
                self.assertTrue(step["error"], f"{expression} rendered {step['params']!r}")
                self.assertNotIn("pbkdf2", json.dumps(step["params"]))

    def test_preview_keeps_legitimate_related_reads(self):
        for expression, expected in ALLOWED.items():
            with self.subTest(expression=expression):
                step = self._preview(expression)
                self.assertEqual(step["error"], "")
                self.assertEqual(step["params"]["x"], expected)
        step = self._preview("inputs.target.location.name")
        self.assertEqual(step["params"]["x"], "Sandbox Lab")
