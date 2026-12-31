"""Tests for responsive launch form, workflow builder layout, and builder publish rules."""

from pathlib import Path

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from rest_framework.test import APIClient

from nautobot_workflow_engine.datasources import save_workflow_definition

STATIC_DIR = Path(__file__).resolve().parent.parent / "static" / "nautobot_workflow_engine"


class LaunchBuilderLayoutTestCase(SimpleTestCase):
    """Verify responsive layout and dark-theme contrast rules are present."""

    def test_launch_css_uses_wide_container_and_responsive_field_grid(self):
        css = (STATIC_DIR / "css" / "launch.css").read_text(encoding="utf-8")
        self.assertIn("max-width: 82rem;", css)
        self.assertIn("@container (min-width: 40rem)", css)
        self.assertIn("grid-template-columns: repeat(2, minmax(0, 1fr));", css)
        self.assertIn('[data-type="listdict"]', css)
        self.assertIn("grid-column: 1 / -1;", css)
        self.assertIn('html[data-bs-theme="dark"] .nwe-launch .nwe-freeze-hint', css)

    def test_builder_css_has_responsive_panes_and_preview_toggle(self):
        css = (STATIC_DIR / "css" / "workflow_builder.css").read_text(encoding="utf-8")
        self.assertIn(".nwe-panes.preview-hidden", css)
        self.assertIn("#studio-editor", css)
        self.assertIn("@container (max-width: 34rem)", css)

    def test_studio_js_supports_preview_toggle(self):
        js = (STATIC_DIR / "js" / "builder" / "studio.js").read_text(encoding="utf-8")
        self.assertIn("previewHidden", js)
        self.assertIn('data-action": "toggle-preview"', js)
        self.assertIn("preview-hidden", js)


class BuilderManualDurationRuleTestCase(TestCase):
    """manual_duration_minutes is required on builder publish but optional for YAML/Git sync."""

    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create(username="pub_tester", is_superuser=True)
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

    def _base_definition(self, **extra):
        defn = {
            "key": "manual-effort-check",
            "name": "Manual effort check",
            "description": "Checks builder-only manual effort rule.",
            "inputs": [],
            "actions": [{"type": "awx", "name": "step_one", "label": "Step one", "template_id": 1}],
        }
        defn.update(extra)
        return defn

    def test_git_sync_save_allows_missing_manual_duration_minutes(self):
        wf = save_workflow_definition(self._base_definition(), source_repo=None)
        self.assertEqual(wf.key, "manual-effort-check")
        self.assertIsNone(wf.manual_duration_minutes)

    def test_builder_publish_rejects_missing_zero_negative_and_bool_manual_duration(self):
        save_workflow_definition(self._base_definition(), source_repo=None)
        url = reverse(
            "plugins-api:nautobot_workflow_engine-api:workflow-publish", kwargs={"key": "manual-effort-check"}
        )
        for bad_val in (None, 0, -5, True):
            defn = self._base_definition()
            if bad_val is not None:
                defn["manual_duration_minutes"] = bad_val
            resp = self.client.post(
                url, {"source": "builder", "base_revision": None, "definition": defn}, format="json"
            )
            self.assertEqual(
                resp.status_code, 400, f"Expected 400 for {bad_val!r}, got {resp.status_code}: {resp.data}"
            )
            pointers = {err.get("pointer") for err in resp.data.get("errors", [])}
            self.assertIn("/manual_duration_minutes", pointers)

    def test_yaml_source_publish_does_not_hit_builder_manual_duration_gate(self):
        save_workflow_definition(self._base_definition(), source_repo=None)
        url = reverse(
            "plugins-api:nautobot_workflow_engine-api:workflow-publish", kwargs={"key": "manual-effort-check"}
        )
        resp = self.client.post(
            url,
            {"source": "yaml", "base_revision": None, "definition": self._base_definition()},
            format="json",
        )
        codes = {err.get("code") for err in (resp.data.get("errors") or [])} if isinstance(resp.data, dict) else set()
        self.assertNotIn("manual_duration_required", codes)
