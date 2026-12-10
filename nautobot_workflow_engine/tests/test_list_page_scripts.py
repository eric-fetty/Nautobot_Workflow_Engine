"""Run History and Reports don't load Nautobot's list-page scripts for parts they don't render.

Those scripts (the filter drawer and the dynamic group assignment modal in generic/object_list.html) logged
"Cannot read properties of null" console errors on both pages.
"""

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

User = get_user_model()


class ListPageScriptTestCase(TestCase):
    def setUp(self):
        self.user = User.objects.create_superuser(username="list-pages", password="x")
        self.client.force_login(self.user)

    def _html(self, name):
        response = self.client.get(reverse(f"plugins:nautobot_workflow_engine:{name}"))
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def test_run_history_and_reports_skip_the_empty_filter_drawer(self):
        for name in ("workflow_run_list", "workflow_report"):
            with self.subTest(page=name):
                html = self._html(name)
                self.assertNotIn("getFilterForms", html)
                self.assertNotIn('id="FilterForm_drawer"', html)

    def test_run_history_and_reports_give_the_dynamic_group_script_its_button(self):
        for name in ("workflow_run_list", "workflow_report"):
            with self.subTest(page=name):
                html = self._html(name)
                self.assertIn('id="dynamic_group_assignment_cancel" hidden', html)
