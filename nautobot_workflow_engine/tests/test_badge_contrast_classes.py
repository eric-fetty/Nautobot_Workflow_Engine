"""Badges and pills use the plugin's own contrast-checked classes, not Nautobot's remapped ones.

Nautobot gives coloured badges the page background as text colour, and its .text-dark is grey,
so "bg-warning text-dark" renders grey on orange. The replacements live in
static/nautobot_workflow_engine/css/status_badges.css. Rendered contrast is measured with
Playwright on the test stack (light and dark themes).
"""

import re
from pathlib import Path

from django.test import SimpleTestCase

APP_DIR = Path(__file__).resolve().parent.parent
SOURCE_SUFFIXES = {".html", ".py", ".js"}
# Class combinations that Nautobot's badge remap makes hard to read.
BANNED = [
    re.compile(r"\bbg-warning\s+text-dark\b"),
    re.compile(r"\bbg-info\s+text-dark\b"),
    re.compile(r"\btext-bg-(secondary|light|dark)\b"),
]


def _source_files():
    for path in APP_DIR.rglob("*"):
        if path.suffix in SOURCE_SUFFIXES and "tests" not in path.relative_to(APP_DIR).parts:
            if "static" in path.parts and path.suffix != ".js":
                continue
            yield path


class BadgeClassTestCase(SimpleTestCase):
    """Static check: no template, Python or JS file brings back a low-contrast badge class."""

    def test_no_low_contrast_badge_classes(self):
        hits = []
        for path in _source_files():
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
                if "progress" in line:
                    continue  # progress bars carry no text
                for pattern in BANNED:
                    if pattern.search(line):
                        hits.append(f"{path.relative_to(APP_DIR)}:{number}: {line.strip()[:120]}")
        self.assertEqual(hits, [], "Use the nwe-badge-* classes from status_badges.css:\n" + "\n".join(hits))

    def test_badge_css_defines_the_status_classes(self):
        css = (APP_DIR / "static" / "nautobot_workflow_engine" / "css" / "status_badges.css").read_text(
            encoding="utf-8"
        )
        for name in ("warning", "success", "running", "scheduled", "blocked", "disabled", "neutral", "danger"):
            with self.subTest(name=name):
                self.assertIn(f".badge.nwe-badge-{name}", css)
