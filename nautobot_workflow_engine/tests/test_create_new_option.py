"""The "Create New <Model>" choice (show_add_new_item) on single-object pickers."""

import json
import re
from unittest.mock import Mock, patch

from constance import config as constance_config
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.test import TestCase
from django.urls import reverse
from nautobot.extras.models import Tag

from nautobot_workflow_engine.datasources import save_workflow_definition
from nautobot_workflow_engine.dry_run import dry_run
from nautobot_workflow_engine.launch_ui import initial_labels
from nautobot_workflow_engine.models import Workflow, WorkflowInput, WorkflowRun
from nautobot_workflow_engine.settings_helpers import constance_key

User = get_user_model()


def set_create_new(values):
    setattr(constance_config, constance_key("show_add_new_item"), values)


def api_response(tags):
    response = Mock()
    response.json.return_value = {"results": [{"id": str(tag.pk)} for tag in tags], "next": None}
    response.raise_for_status.return_value = None
    return response


class CreateNewOptionsTestCase(TestCase):
    """InputOptionsView offers "Create New Tag" for single-object inputs only."""

    def setUp(self):
        self.user = User.objects.create(username="create-new-picker", is_superuser=True)
        self.workflow = Workflow.objects.create(
            key="pick-tag",
            name="Pick tag",
            enabled=True,
            raw_definition={"key": "pick-tag", "name": "Pick tag", "enabled": True},
        )
        tag_type = ContentType.objects.get_for_model(Tag)
        self.single = WorkflowInput.objects.create(
            workflow=self.workflow, key="tag", label="Tag", input_type="object", content_type=tag_type, order=1
        )
        self.many = WorkflowInput.objects.create(
            workflow=self.workflow, key="tags", label="Tags", input_type="multiobject", content_type=tag_type, order=2
        )
        self.tag = Tag.objects.create(name="lab-a")
        self.client.force_login(self.user)
        self.previous_setting = list(getattr(constance_config, constance_key("show_add_new_item")) or [])
        set_create_new(["extras.tag"])

    def tearDown(self):
        set_create_new(self.previous_setting)

    def url(self, child):
        return reverse("plugins:nautobot_workflow_engine:input_options", kwargs={"key": "pick-tag", "child": child})

    def values(self, response):
        self.assertEqual(response.status_code, 200, response.content)
        return [item["value"] for item in response.json()["options"]]

    def search(self, child, term, tags):
        with patch("requests.get", return_value=api_response(tags)):
            return self.client.get(self.url(child), {"search": term})

    def test_orm_list_starts_with_create_new(self):
        response = self.client.get(self.url("tag"))
        self.assertEqual(self.values(response), ["__create__", str(self.tag.pk)])
        self.assertEqual(response.json()["options"][0]["label"], "Create New Tag")
        self.assertEqual(response.json()["total_count"], 1)

    def test_orm_list_without_the_setting(self):
        set_create_new([])
        self.assertEqual(self.values(self.client.get(self.url("tag"))), [str(self.tag.pk)])

    def test_api_search_starts_with_create_new(self):
        response = self.search("tag", "lab", [self.tag])
        self.assertEqual(self.values(response), ["__create__", str(self.tag.pk)])
        self.assertEqual(response.json()["options"][0]["label"], "Create New Tag")
        self.assertEqual(response.json()["total_count"], 1)

    def test_api_search_with_no_matches_still_offers_create_new(self):
        response = self.search("tag", "nothing-here", [])
        self.assertEqual(self.values(response), ["__create__"])
        self.assertEqual(response.json()["total_count"], 0)

    def test_api_search_without_the_setting(self):
        set_create_new([])
        self.assertEqual(self.values(self.search("tag", "lab", [self.tag])), [str(self.tag.pk)])
        self.assertEqual(self.values(self.search("tag", "nothing-here", [])), [])

    def test_multiobject_never_offers_create_new(self):
        self.assertEqual(self.values(self.client.get(self.url("tags"))), [str(self.tag.pk)])
        self.assertEqual(self.values(self.search("tags", "lab", [self.tag])), [str(self.tag.pk)])
        self.assertEqual(self.values(self.search("tags", "nothing-here", [])), [])


CONTACT_DEFINITION = {
    "key": "contact-flow",
    "name": "Contact flow",
    "description": "",
    "category": "Lab",
    "approval_required": False,
    "inputs": [
        {"key": "poc", "label": "Point of contact", "type": "object", "model": "extras.tag"},
        {
            "key": "poc_name",
            "label": "New contact name",
            "type": "string",
            "show_if": {"poc": "__create__"},
        },
        {"key": "tags", "label": "Tags", "type": "multiobject", "model": "extras.tag"},
    ],
    "actions": [
        {
            "type": "awx",
            "name": "show",
            "template_id": 3,
            "extra_vars": {"creating": "{{ inputs.poc == '__create__' }}", "poc": "{{ inputs.poc }}"},
        }
    ],
}


class CreateNewPrefillTestCase(TestCase):
    """Run Again and validation re-renders keep the "Create New <Model>" label."""

    def setUp(self):
        self.workflow = save_workflow_definition(CONTACT_DEFINITION, source_repo=None)
        self.workflow.enabled = True
        self.workflow.save()
        self.owner = User.objects.create(username="contact-owner", is_superuser=True)
        self.tag = Tag.objects.create(name="existing-contact")
        self.run = WorkflowRun.objects.create(
            workflow=self.workflow,
            requested_by=self.owner,
            status="success",
            inputs={"poc": "__create__", "poc_name": "New Person"},
        )
        self.previous_setting = list(getattr(constance_config, constance_key("show_add_new_item")) or [])
        set_create_new(["extras.tag"])
        self.client.force_login(self.owner)
        self.url = reverse("plugins:nautobot_workflow_engine:workflow_launch", kwargs={"key": self.workflow.key})

    def tearDown(self):
        set_create_new(self.previous_setting)

    def fields(self, response):
        match = re.search(
            r'<script id="nwe-launch-config" type="application/json">(.*?)</script>',
            response.content.decode(),
            re.S,
        )
        self.assertIsNotNone(match)
        return {field["key"]: field for field in json.loads(match.group(1))["fields"]}

    def test_initial_labels_names_create_new(self):
        wi = self.workflow.inputs.get(key="poc")
        self.assertEqual(
            initial_labels(wi, "__create__", self.owner),
            [{"value": "__create__", "label": "Create New Tag", "meta": ""}],
        )
        labels = initial_labels(wi, str(self.tag.pk), self.owner)
        self.assertEqual([item["value"] for item in labels], [str(self.tag.pk)])

    def test_initial_labels_multiobject_list_with_create_new(self):
        wi = self.workflow.inputs.get(key="tags")
        labels = initial_labels(wi, ["__create__", str(self.tag.pk)], self.owner)
        self.assertEqual([item["value"] for item in labels], [str(self.tag.pk)])

    def test_run_again_keeps_create_new_label(self):
        response = self.client.get(self.url, {"from_run": self.run.pk})
        self.assertEqual(response.status_code, 200)
        poc = self.fields(response)["poc"]
        self.assertEqual(poc["value"], "__create__")
        self.assertEqual(poc["labels"], [{"value": "__create__", "label": "Create New Tag", "meta": ""}])


class CreateNewPreviewRunTestCase(TestCase):
    """Builder Preview Run passes "__create__" through to Jinja."""

    def setUp(self):
        self.user = User.objects.create(username="preview-create", is_superuser=True)
        self.tag = Tag.objects.create(name="preview-contact")

    def test_create_new_reaches_jinja(self):
        result = dry_run(CONTACT_DEFINITION, {"poc": "__create__", "poc_name": "New Person"}, {}, self.user)
        self.assertEqual(result["form_errors"], [])
        params = result["phases"][1]["steps"][0]["params"]
        self.assertEqual(params["creating"], "True")
        self.assertEqual(params["poc"], "__create__")

    def test_existing_object_is_still_resolved(self):
        result = dry_run(CONTACT_DEFINITION, {"poc": str(self.tag.pk)}, {}, self.user)
        self.assertEqual(result["form_errors"], [])
        self.assertEqual(result["phases"][1]["steps"][0]["params"]["creating"], "False")

    def test_unknown_object_is_still_reported(self):
        result = dry_run(CONTACT_DEFINITION, {"poc": "not-an-id"}, {}, self.user)
        self.assertEqual([error["key"] for error in result["form_errors"]], ["poc"])


class CreateNewBuilderPreviewTestCase(TestCase):
    """The builder's Launch form preview learns which models offer "Create New <Model>"."""

    def setUp(self):
        self.user = User.objects.create(username="builder-create", is_superuser=True)
        self.client.force_login(self.user)
        self.previous_setting = list(getattr(constance_config, constance_key("show_add_new_item")) or [])
        self.url = reverse("plugins:nautobot_workflow_engine:workflow_builder_create")

    def tearDown(self):
        set_create_new(self.previous_setting)

    def config(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        match = re.search(
            r'<script id="workflow-builder-config" type="application/json">(.*?)</script>',
            response.content.decode(),
            re.S,
        )
        self.assertIsNotNone(match)
        return json.loads(match.group(1))

    def test_configured_models_are_listed_with_their_label(self):
        set_create_new(["extras.contact", "extras.tag"])
        models = self.config()["create_new_models"]
        self.assertEqual(models.get("extras.tag"), "Create New Tag")
        self.assertEqual(models.get("extras.contact"), "Create New Contact")

    def test_nothing_listed_when_the_setting_is_empty(self):
        set_create_new([])
        self.assertEqual(self.config()["create_new_models"], {})

    def test_unconfigured_model_is_not_listed(self):
        set_create_new(["extras.tag"])
        self.assertNotIn("dcim.device", self.config()["create_new_models"])
