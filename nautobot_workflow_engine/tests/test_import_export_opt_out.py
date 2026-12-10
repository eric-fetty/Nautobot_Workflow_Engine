"""Plugin models stay out of Nautobot 3.3's Import Objects job, and script source stays out of Export Object List."""

from django.contrib.contenttypes.models import ContentType
from django.test import TestCase

from nautobot_workflow_engine import models

ALL_MODELS = [
    models.Workflow,
    models.WorkflowRevision,
    models.WorkflowInput,
    models.WorkflowAction,
    models.WorkflowRun,
    models.WorkflowRunObjectReference,
    models.AwxRun,
    models.WorkflowHelper,
    models.WorkflowFilterModule,
    models.ChangeFreeze,
]
SCRIPT_SOURCE_MODELS = [models.WorkflowHelper, models.WorkflowFilterModule]


def _feature_models(feature):
    """Model names Nautobot's import or export feature query returns for this app, or None before Nautobot 3.3."""
    try:
        from nautobot.extras.utils import FeatureQuery
    except ImportError:  # pragma: no cover
        return None
    try:
        query = FeatureQuery(feature).get_query()
    except Exception:  # pragma: no cover - older Nautobot has no import/export feature
        return None
    return {ct.model for ct in ContentType.objects.filter(query, app_label="nautobot_workflow_engine")}


class ImportExportOptOutTestCase(TestCase):
    """Class flags are plain attributes, so they are harmless on Nautobot versions before 3.3."""

    def test_no_plugin_model_can_be_bulk_imported(self):
        for model in ALL_MODELS:
            with self.subTest(model=model.__name__):
                self.assertIs(model.is_importable_model, False)

    def test_script_source_models_cannot_be_exported(self):
        for model in SCRIPT_SOURCE_MODELS:
            with self.subTest(model=model.__name__):
                self.assertIs(model.is_exportable_model, False)

    def test_other_models_keep_export(self):
        for model in ALL_MODELS:
            if model in SCRIPT_SOURCE_MODELS:
                continue
            with self.subTest(model=model.__name__):
                self.assertTrue(getattr(model, "is_exportable_model", True))

    def test_nautobot_feature_queries_agree(self):
        importable = _feature_models("import")
        exportable = _feature_models("export")
        if importable is None or exportable is None:
            self.skipTest("This Nautobot version has no import/export feature query.")
        self.assertEqual(importable, set())
        self.assertEqual(
            exportable,
            {
                "workflow",
                "workflowrevision",
                "workflowinput",
                "workflowaction",
                "workflowrun",
                "workflowrunobjectreference",
                "awxrun",
                "changefreeze",
            },
        )
