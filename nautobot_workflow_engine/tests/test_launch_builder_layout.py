"""Tests for responsive launch form and workflow builder layout rules."""

from pathlib import Path

from django.test import SimpleTestCase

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
