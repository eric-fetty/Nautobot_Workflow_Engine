"""Issues & Feedback, phase 1 foundation: models, switch, permissions, pages, REST API and the agent bundle."""

from constance import config as constance_config
from django.apps import apps as django_apps
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from nautobot.users.models import ObjectPermission
from rest_framework.test import APIClient

from nautobot_workflow_engine import redaction
from nautobot_workflow_engine.datasources import save_workflow_definition
from nautobot_workflow_engine.default_permissions import (
    DEFAULT_PERMISSIONS,
    ISSUE_PERMISSIONS,
    REPORT_ISSUES,
    TRIAGE_ISSUES,
    VIEW_DEBUG_LOGS,
    VIEW_ISSUES,
    ensure_issue_permissions,
)
from nautobot_workflow_engine.issues import build_bundle, bundle_markdown, bundle_schema, log_excerpt
from nautobot_workflow_engine.models import IssueComment, WorkflowIssue, WorkflowRun
from nautobot_workflow_engine.settings_helpers import DEFAULTS, SETTING_KEYS, constance_key

User = get_user_model()
API = "/api/plugins/workflow-engine"
_SEQ = 0


def grant(user, actions, models, constraints=None):
    """Give ``user`` one object permission over ``models``."""
    global _SEQ  # pylint: disable=global-statement
    _SEQ += 1
    permission = ObjectPermission.objects.create(
        name=f"issue-test-{_SEQ}", actions=actions, constraints=constraints, enabled=True
    )
    for model in models:
        permission.object_types.add(ContentType.objects.get_for_model(model))
    permission.users.add(user)
    return permission


def set_setting(key, value):
    """Store one setting, as the Settings page does."""
    setattr(constance_config, constance_key(key), value)


def workflow(key="provision-vlan"):
    """A small saved workflow."""
    return save_workflow_definition(
        {
            "key": key,
            "name": key.replace("-", " ").title(),
            "description": "",
            "category": "Networking",
            "inputs": [{"key": "site", "label": "Site", "type": "string"}],
            "actions": [{"type": "awx", "name": "create_vlan", "label": "Create VLAN", "template_id": 3}],
        },
        source_repo=None,
    )


LOG = "\n".join(
    [
        "[pre] Executing 0 action(s)",
        "[main] Executing 1 action(s)",
        "[main] Starting action 'create_vlan' (nautobot)",
        "[main] Action 'create_vlan' failed: VLAN 4100 is outside 1-4094 password=hunter2",
        "Traceback (most recent call last):",
        '  File "x.py", line 1, in run',
        "ValueError: VLAN 4100 is outside 1-4094",
    ]
)


class _IssuesOn:
    """Turn the feature on for the test and put every setting back afterwards."""

    def setUp(self):
        super().setUp()
        set_setting("issues_enabled", True)

    def tearDown(self):
        for key in SETTING_KEYS:
            set_setting(key, DEFAULTS[key])
        super().tearDown()


def failed_issue(wf, user, **extra):
    """An issue pointing at a failed run's log."""
    run = WorkflowRun.objects.create(
        workflow=wf,
        requested_by=user,
        inputs={"site": "DAL1", "api_token": "s3cret"},
        status="failed",
        log=LOG,
        phase_results={
            "main": {"results": {"create_vlan": {"status": "failed", "error": "VLAN 4100 is outside 1-4094"}}}
        },
    )
    values = {
        "kind": "auto_failure",
        "title": "Step 'create_vlan' failed: ValueError",
        "workflow": wf,
        "first_run": run,
        "last_run": run,
        "phase": "main",
        "step_name": "create_vlan",
        "error_type": "ValueError",
        "inputs": {"site": "DAL1", "api_token": "s3cret"},
        "log_source": "debug",
        "log_first_line": 3,
        "log_last_line": 7,
    }
    values.update(extra)
    return WorkflowIssue.objects.create(**values)


class RedactionTestCase(SimpleTestCase):
    """The output rules hide secrets in values and in log text."""

    def test_secret_keys_are_replaced_at_any_depth(self):
        value = {
            "site": "DAL1",
            "api_token": "x",
            "nested": {"db_password": "p", "items": [{"secret": "s"}]},
            "vlan": 4100,
        }
        self.assertEqual(
            redaction.redact_value(value),
            {
                "site": "DAL1",
                "api_token": "[REDACTED]",
                "nested": {"db_password": "[REDACTED]", "items": [{"secret": "[REDACTED]"}]},
                "vlan": 4100,
            },
        )

    def test_text_patterns(self):
        cases = {
            "password=hunter2 next": "password=[REDACTED] next",
            "Authorization: Bearer abcdefghijkl123": "Authorization: [REDACTED]",
            "clone https://bob:pw@git.example.com/x": "clone https://[REDACTED]@git.example.com/x",
            '{"api_token": "zzz", "site": "DAL1"}': '{"api_token": "[REDACTED]", "site": "DAL1"}',
            "key AKIAABCDEFGHIJKLMNOP used": "key [REDACTED] used",
            "VLAN 4100 failed": "VLAN 4100 failed",
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(redaction.redact_text(text), expected)

    def test_pem_blocks(self):
        text = "a\n-----BEGIN PRIVATE KEY-----\nMIIabc\n-----END PRIVATE KEY-----\nb"
        self.assertEqual(redaction.redact_text(text), "a\n[REDACTED]\nb")


class IssueModelTestCase(TestCase):
    """Numbers, names and import flags."""

    def setUp(self):
        self.user = User.objects.create_user(username="model-user")

    def test_numbers_count_up_and_show_as_wfi(self):
        first = WorkflowIssue.objects.create(title="One")
        second = WorkflowIssue.objects.create(title="Two")
        self.assertEqual(second.number, first.number + 1)
        self.assertEqual(second.reference, f"WFI-{second.number}")
        self.assertEqual(str(second), f"WFI-{second.number}: Two")

    def test_workflow_name_and_key_are_kept(self):
        wf = workflow("kept-name")
        issue = WorkflowIssue.objects.create(title="x", workflow=wf)
        wf.delete()
        issue.refresh_from_db()
        self.assertIsNone(issue.workflow)
        self.assertEqual((issue.workflow_key, issue.workflow_name), ("kept-name", "Kept Name"))

    def test_open_and_closed(self):
        issue = WorkflowIssue.objects.create(title="x")
        self.assertTrue(issue.is_open)
        issue.status = "wont_fix"
        self.assertFalse(issue.is_open)

    def test_models_stay_out_of_bulk_import(self):
        self.assertIs(WorkflowIssue.is_importable_model, False)
        self.assertIs(IssueComment.is_importable_model, False)


class IssuesOffTestCase(TestCase):
    """Off by default: no pages, no API, no permissions."""

    def setUp(self):
        self.admin = User.objects.create_user(username="off-admin", is_superuser=True, is_staff=True)
        self.user = User.objects.create_user(username="off-user")
        grant(self.user, ["view"], [WorkflowIssue])

    def test_switch_is_off_by_default(self):
        self.assertIs(DEFAULTS["issues_enabled"], False)

    def test_pages_are_404(self):
        self.client.force_login(self.user)
        self.assertEqual(
            self.client.get(reverse("plugins:nautobot_workflow_engine:workflowissue_list")).status_code, 404
        )

    def test_admins_get_a_pointer_to_settings(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse("plugins:nautobot_workflow_engine:workflowissue_list"))
        self.assertEqual(response.status_code, 404)
        self.assertContains(response, "Issues &amp; Feedback is turned off", status_code=404)
        self.assertContains(response, reverse("plugins:nautobot_workflow_engine:config"), status_code=404)

    def test_api_is_404(self):
        api = APIClient()
        api.force_authenticate(self.admin)
        issue = WorkflowIssue.objects.create(title="hidden")
        for url in (
            f"{API}/issues/",
            f"{API}/issues/schema/",
            f"{API}/issues/{issue.pk}/bundle/",
            f"{API}/issues/{issue.pk}/comments/",
        ):
            with self.subTest(url=url):
                self.assertEqual(api.get(url).status_code, 404)
        self.assertEqual(api.post(f"{API}/issues/", {"title": "x"}, format="json").status_code, 404)

    def test_permissions_are_not_created_while_off(self):
        self.assertEqual(ensure_issue_permissions(apps=django_apps), [])
        self.assertFalse(ObjectPermission.objects.filter(name__in=[row[0] for row in ISSUE_PERMISSIONS]).exists())


class IssuePermissionsTestCase(_IssuesOn, TestCase):
    """Created when the feature is turned on, unassigned, and separate from the install-time defaults."""

    def test_created_when_turned_on_and_never_assigned(self):
        created = ensure_issue_permissions(apps=django_apps)
        self.assertEqual(set(created), {REPORT_ISSUES, VIEW_ISSUES, TRIAGE_ISSUES, VIEW_DEBUG_LOGS})
        report = ObjectPermission.objects.get(name=REPORT_ISSUES)
        self.assertEqual(report.constraints, {"reporter": "$user"})
        self.assertEqual(sorted(report.actions), ["add", "view"])
        debug = ObjectPermission.objects.get(name=VIEW_DEBUG_LOGS)
        self.assertEqual(debug.actions, ["view_debug_log"])
        self.assertEqual([ct.model for ct in debug.object_types.all()], ["workflowrun"])
        triage = ObjectPermission.objects.get(name=TRIAGE_ISSUES)
        self.assertEqual(sorted(ct.model for ct in triage.object_types.all()), ["issuecomment", "workflowissue"])
        for permission in ObjectPermission.objects.filter(name__in=created):
            self.assertFalse(permission.users.exists() or permission.groups.exists(), permission.name)
        self.assertEqual(ensure_issue_permissions(apps=django_apps), [])

    def test_descriptions_fit_and_names_dont_clash(self):
        max_length = ObjectPermission._meta.get_field("description").max_length
        for row in ISSUE_PERMISSIONS:
            self.assertLessEqual(len(row[1]), max_length, row[0])
        self.assertFalse({row[0] for row in ISSUE_PERMISSIONS} & {row[0] for row in DEFAULT_PERMISSIONS})

    def test_turning_it_on_in_settings_creates_them(self):
        from nautobot_workflow_engine.forms import WorkflowEngineSettingsForm

        set_setting("issues_enabled", False)
        admin = User.objects.create_user(username="perm-admin", is_superuser=True, is_staff=True)
        self.client.force_login(admin)
        data = WorkflowEngineSettingsForm.initial_from_settings()
        data["show_disabled"] = ""
        data["issues_enabled"] = "on"
        response = self.client.post(reverse("plugins:nautobot_workflow_engine:config"), data)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(ObjectPermission.objects.filter(name=VIEW_DEBUG_LOGS).exists())


class IssueApiTestCase(_IssuesOn, TestCase):
    """Report, see your own, triage, comment, bundle and schema."""

    def setUp(self):
        super().setUp()
        self.wf = workflow()
        self.reporter = User.objects.create_user(username="reporter")
        self.other = User.objects.create_user(username="other-reporter")
        self.triager = User.objects.create_user(username="triager")
        self.author = User.objects.create_user(username="author")
        for user in (self.reporter, self.other):
            grant(user, ["view", "add"], [WorkflowIssue], constraints={"reporter": "$user"})
            grant(user, ["view"], [self.wf.__class__])
        grant(self.triager, ["view", "add", "change"], [WorkflowIssue, IssueComment])
        grant(self.author, ["view", "add", "change"], [WorkflowIssue, IssueComment])
        grant(self.author, ["view", "view_debug_log"], [WorkflowRun])

    def api(self, user):
        client = APIClient()
        client.force_authenticate(user)
        return client

    def test_report_and_see_only_your_own(self):
        response = self.api(self.reporter).post(
            f"{API}/issues/",
            {
                "title": "VLAN step fails",
                "description": "token=abc123 in the message",
                "workflow": self.wf.key,
                "inputs": {"forged": True},
                "log_first_line": 1,
                "status": "resolved",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.content)
        issue = WorkflowIssue.objects.get(pk=response.json()["id"])
        self.assertEqual(issue.reporter, self.reporter)
        self.assertEqual(issue.status, "new")
        self.assertEqual(issue.inputs, {})
        self.assertIsNone(issue.log_first_line)
        self.assertEqual(issue.description, "token=[REDACTED] in the message")
        self.assertEqual(issue.workflow_key, self.wf.key)
        self.assertEqual(self.api(self.reporter).get(f"{API}/issues/").json()["count"], 1)
        self.assertEqual(self.api(self.other).get(f"{API}/issues/").json()["count"], 0)
        self.assertEqual(self.api(self.other).get(f"{API}/issues/{issue.pk}/").status_code, 404)
        self.assertEqual(self.api(self.other).get(f"{API}/issues/{issue.pk}/bundle/").status_code, 404)

    def test_failed_run_kind_and_feature_requests_are_checked(self):
        response = self.api(self.reporter).post(f"{API}/issues/", {"title": "x", "kind": "auto_failure"}, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertIn("kind", response.json())
        self.assertEqual(
            self.api(self.reporter)
            .post(f"{API}/issues/", {"title": "x", "kind": "feature_request"}, format="json")
            .status_code,
            201,
        )
        set_setting("issues_allow_feature_requests", False)
        response = self.api(self.reporter).post(
            f"{API}/issues/", {"title": "x", "kind": "feature_request"}, format="json"
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("kind", response.json())

    def test_reporters_cant_triage(self):
        issue = WorkflowIssue.objects.create(title="mine", reporter=self.reporter)
        response = self.api(self.reporter).patch(f"{API}/issues/{issue.pk}/", {"status": "resolved"}, format="json")
        self.assertEqual(response.status_code, 403)

    def test_triage_records_who_and_when(self):
        issue = WorkflowIssue.objects.create(title="t", reporter=self.reporter)
        api = self.api(self.triager)
        response = api.patch(
            f"{API}/issues/{issue.pk}/",
            {"status": "acknowledged", "assignee": "author", "severity": "high"},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["assignee"], "author")
        issue.refresh_from_db()
        self.assertIsNotNone(issue.acknowledged_at)
        entry = issue.comments.get(kind="status_change")
        self.assertIn("Acknowledged", entry.body)
        self.assertIn("High", entry.body)
        response = api.patch(f"{API}/issues/{issue.pk}/", {"status": "resolved", "agent_name": "fixer"}, format="json")
        issue.refresh_from_db()
        self.assertEqual((issue.status, issue.resolved_by), ("resolved", self.triager))
        self.assertEqual(issue.comments.filter(agent_name="fixer").count(), 1)

    def test_triage_errors_name_the_field(self):
        issue = WorkflowIssue.objects.create(title="t")
        api = self.api(self.triager)
        response = api.patch(f"{API}/issues/{issue.pk}/", {"title": "renamed", "inputs": {}}, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(set(response.json()), {"title", "inputs"})
        response = api.patch(f"{API}/issues/{issue.pk}/", {"status": "duplicate"}, format="json")
        self.assertIn("duplicate_of", response.json())
        other = WorkflowIssue.objects.create(title="o")
        response = api.patch(
            f"{API}/issues/{issue.pk}/", {"status": "duplicate", "duplicate_of": other.reference}, format="json"
        )
        self.assertEqual(response.json()["duplicate_of"], other.reference)
        response = api.patch(f"{API}/issues/{issue.pk}/", {"assignee": "nobody-by-that-name"}, format="json")
        self.assertIn("assignee", response.json())

    def test_put_and_bulk_changes_are_refused(self):
        issue = WorkflowIssue.objects.create(title="t")
        api = self.api(self.triager)
        self.assertEqual(api.put(f"{API}/issues/{issue.pk}/", {"title": "x"}, format="json").status_code, 405)
        self.assertEqual(
            api.patch(f"{API}/issues/", [{"id": str(issue.pk), "status": "resolved"}], format="json").status_code, 405
        )

    def test_comments(self):
        issue = WorkflowIssue.objects.create(title="t", reporter=self.reporter)
        response = self.api(self.reporter).post(
            f"{API}/issues/{issue.pk}/comments/", {"body": "Still broken"}, format="json"
        )
        self.assertEqual(response.status_code, 201, response.content)
        response = self.api(self.author).post(
            f"{API}/issues/{issue.pk}/comments/", {"body": "Draft fix ready", "agent_name": "nauto"}, format="json"
        )
        self.assertEqual(response.json()["agent_name"], "nauto")
        viewer = User.objects.create_user(username="viewer")
        grant(viewer, ["view"], [WorkflowIssue])
        self.assertEqual(
            self.api(viewer).post(f"{API}/issues/{issue.pk}/comments/", {"body": "hi"}, format="json").status_code, 403
        )
        response = self.api(self.reporter).post(f"{API}/issues/{issue.pk}/comments/", {"text": "x"}, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertIn("text", response.json())
        listed = self.api(viewer).get(f"{API}/issues/{issue.pk}/comments/").json()
        self.assertEqual([entry["body"] for entry in listed], ["Still broken", "Draft fix ready"])

    def test_bundle_hides_the_log_without_view_debug_logs(self):
        issue = failed_issue(self.wf, self.author, reporter=self.reporter)
        bundle = self.api(self.reporter).get(f"{API}/issues/{issue.pk}/bundle/").json()
        self.assertIsNone(bundle["log_excerpt"])
        self.assertIn("View debug logs", bundle["log_excerpt_hidden_reason"])
        self.assertEqual(bundle["inputs"], {"site": "DAL1", "api_token": "[REDACTED]"})
        self.assertEqual(bundle["failing_step"]["error"], "VLAN 4100 is outside 1-4094")
        self.assertIn("reporter_note", bundle["untrusted_fields"])

    def test_bundle_shows_redacted_capped_log_lines_with_view_debug_logs(self):
        issue = failed_issue(self.wf, self.author)
        bundle = self.api(self.author).get(f"{API}/issues/{issue.pk}/bundle/").json()
        log = bundle["log_excerpt"]
        self.assertEqual(log["lines"], "3-7")
        self.assertIn("password=[REDACTED]", log["text"])
        self.assertNotIn("hunter2", log["text"])
        self.assertTrue(log["full_log_url"].endswith("#run-debug-log"))
        set_setting("issues_log_excerpt_lines", 2)
        log = self.api(self.author).get(f"{API}/issues/{issue.pk}/bundle/").json()["log_excerpt"]
        self.assertEqual(log["lines"], "6-7")
        self.assertTrue(log["truncated"])
        set_setting("issues_log_excerpt_lines", 0)
        bundle = self.api(self.author).get(f"{API}/issues/{issue.pk}/bundle/").json()
        self.assertIsNone(bundle["log_excerpt"])

    def test_snapshot_is_used_once_the_run_is_gone(self):
        issue = failed_issue(self.wf, self.author, log_excerpt_snapshot="kept line\nsecret=abc")
        WorkflowRun.objects.filter(pk=issue.first_run_id).delete()
        issue.refresh_from_db()
        excerpt = log_excerpt(issue, self.author)
        self.assertTrue(excerpt["from_snapshot"])
        self.assertEqual(excerpt["text"], "kept line\nsecret=[REDACTED]")
        self.assertFalse(log_excerpt(issue, self.reporter)["shown"])

    def test_markdown_bundle(self):
        issue = failed_issue(self.wf, self.author, expected="VLAN created")
        response = self.api(self.author).get(f"{API}/issues/{issue.pk}/bundle/?format=md")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response["Content-Type"].startswith("text/markdown"))
        text = response.content.decode()
        self.assertIn(f"# {issue.reference}: ", text)
        self.assertIn("Untrusted content", text)
        self.assertIn("## Log excerpt, lines 3-7", text)
        self.assertNotIn("s3cret", text)
        self.assertEqual(self.api(self.author).get(f"{API}/issues/{issue.pk}/bundle/?format=xml").status_code, 400)

    def test_schema(self):
        schemas = self.api(self.reporter).get(f"{API}/issues/schema/").json()
        self.assertEqual(set(schemas), {"bundle", "report", "triage", "comment"})
        self.assertNotIn("auto_failure", schemas["report"]["properties"]["kind"]["enum"])
        one = self.api(self.reporter).get(f"{API}/issues/schema/?document=bundle").json()
        self.assertEqual(one["title"], "Workflow Engine issue bundle")
        issue = failed_issue(self.wf, self.author)
        bundle = build_bundle(issue, self.author)
        self.assertTrue(set(bundle) <= set(one["properties"]), set(bundle) - set(one["properties"]))
        self.assertTrue(set(one["required"]) <= set(bundle))
        self.assertIn("bundle", bundle_schema())
        self.assertIn(issue.reference, bundle_markdown(bundle))


@override_settings(EXEMPT_VIEW_PERMISSIONS=[])
class IssuePagesTestCase(_IssuesOn, TestCase):
    """List, detail, comment and triage pages."""

    def setUp(self):
        super().setUp()
        self.wf = workflow("pages-wf")
        self.admin = User.objects.create_user(username="pages-admin", is_superuser=True, is_staff=True)
        self.reporter = User.objects.create_user(username="pages-reporter")
        grant(self.reporter, ["view", "add"], [WorkflowIssue], constraints={"reporter": "$user"})
        self.issue = failed_issue(self.wf, self.admin, reporter=self.reporter)

    def test_list_shows_badges(self):
        self.client.force_login(self.admin)
        url = reverse("plugins:nautobot_workflow_engine:workflowissue_list")
        self.assertContains(self.client.get(url), "status_badges.css")
        # Nautobot 3 fills list tables over HTMX.
        response = self.client.get(url, HTTP_HX_REQUEST="true")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.issue.reference)
        self.assertContains(response, "nwe-badge-warning")
        self.assertNotContains(self.client.get(url + "?is_open=false", HTTP_HX_REQUEST="true"), self.issue.reference)

    def test_detail_for_an_author(self):
        self.client.force_login(self.admin)
        response = self.client.get(self.issue.get_absolute_url())
        self.assertEqual(response.status_code, 200)
        for text in (
            "Copy as Markdown",
            "Copy as JSON",
            "data-clipboard-text",
            "Log excerpt",
            "password=[REDACTED]",
            "Full log",
        ):
            self.assertContains(response, text)
        self.assertNotContains(response, "hunter2")
        self.assertNotContains(response, "s3cret")

    def test_detail_for_the_reporter_hides_the_log(self):
        self.client.force_login(self.reporter)
        response = self.client.get(self.issue.get_absolute_url())
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "View debug logs")
        self.assertNotContains(response, "Traceback (most recent call last)")

    def test_comment_and_triage_from_the_page(self):
        self.client.force_login(self.reporter)
        url = reverse("plugins:nautobot_workflow_engine:workflowissue_comment", kwargs={"pk": self.issue.pk})
        self.assertEqual(self.client.post(url, {"body": "Happens every time"}).status_code, 302)
        self.assertTrue(self.issue.comments.filter(body="Happens every time", author=self.reporter).exists())
        self.client.force_login(self.admin)
        edit = reverse("plugins:nautobot_workflow_engine:workflowissue_edit", kwargs={"pk": self.issue.pk})
        self.assertEqual(self.client.get(edit).status_code, 200)
        response = self.client.post(edit, {"status": "in_progress", "severity": "critical", "assignee": self.admin.pk})
        self.assertEqual(
            response.status_code, 302, getattr(response, "context", None) and response.context["form"].errors
        )
        self.issue.refresh_from_db()
        self.assertEqual(
            (self.issue.status, self.issue.severity, self.issue.assignee), ("in_progress", "critical", self.admin)
        )
        self.assertTrue(self.issue.comments.filter(kind="status_change", body__contains="In progress").exists())

    def test_there_is_no_blank_add_form(self):
        self.client.force_login(self.admin)
        self.assertEqual(
            self.client.get(reverse("plugins:nautobot_workflow_engine:workflowissue_add")).status_code, 404
        )

    def test_settings_card(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse("plugins:nautobot_workflow_engine:config"))
        self.assertContains(response, "Issues &amp; Feedback")
        self.assertContains(response, 'id="nwe-settings-issues"')
        self.assertContains(response, "settings/issues.js")


class IssueAssignToMeTestCase(_IssuesOn, TestCase):
    """ "Assign to me" on the issue page and in the issue list."""

    def setUp(self):
        super().setUp()
        self.wf = workflow("assign-wf")
        self.admin = User.objects.create_user(username="assign-admin", is_superuser=True, is_staff=True)
        self.triager = User.objects.create_user(username="assign-triager")
        grant(self.triager, ["view", "change"], [WorkflowIssue])
        self.reporter = User.objects.create_user(username="assign-reporter")
        grant(self.reporter, ["view", "add"], [WorkflowIssue], constraints={"reporter": "$user"})
        self.issue = failed_issue(self.wf, self.admin, reporter=self.reporter)
        self.url = reverse("plugins:nautobot_workflow_engine:workflowissue_assign_to_me", kwargs={"pk": self.issue.pk})
        self.list_url = reverse("plugins:nautobot_workflow_engine:workflowissue_list")

    def test_button_shows_only_for_people_who_can_change_the_issue(self):
        self.client.force_login(self.triager)
        self.assertContains(self.client.get(self.issue.get_absolute_url()), "Assign to me")
        self.assertContains(self.client.get(self.list_url, HTTP_HX_REQUEST="true"), "Assign to me")
        self.client.force_login(self.reporter)
        self.assertNotContains(self.client.get(self.issue.get_absolute_url()), "Assign to me")
        self.assertNotContains(self.client.get(self.list_url, HTTP_HX_REQUEST="true"), "Assign to me")

    def test_button_is_hidden_once_assigned_to_you(self):
        self.issue.assignee = self.triager
        self.issue.save()
        self.client.force_login(self.triager)
        self.assertNotContains(self.client.get(self.issue.get_absolute_url()), "Assign to me")
        self.assertNotContains(self.client.get(self.list_url, HTTP_HX_REQUEST="true"), "Assign to me")
        # Someone else holding it still gets the button.
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(self.issue.get_absolute_url()), "Assign to me")

    def test_assigns_records_it_and_goes_back_to_the_list(self):
        self.client.force_login(self.triager)
        back = self.list_url + "?is_open=true"
        response = self.client.post(self.url, {"next": back})
        self.assertRedirects(response, back, fetch_redirect_response=False)
        self.issue.refresh_from_db()
        self.assertEqual(self.issue.assignee, self.triager)
        entry = self.issue.comments.get(kind="status_change")
        self.assertEqual(entry.author, self.triager)
        self.assertIn("Assignee: nobody", entry.body)
        self.assertIn("assign-triager", entry.body)

    def test_without_change_permission_it_is_refused(self):
        self.client.force_login(self.reporter)
        response = self.client.post(self.url, {"next": self.issue.get_absolute_url()})
        self.assertEqual(response.status_code, 302)
        self.issue.refresh_from_db()
        self.assertIsNone(self.issue.assignee)
        self.assertFalse(self.issue.comments.exists())

    def test_get_is_not_allowed_and_post_needs_csrf(self):
        self.client.force_login(self.triager)
        self.assertEqual(self.client.get(self.url).status_code, 405)
        strict = Client(enforce_csrf_checks=True)
        strict.force_login(self.triager)
        # Nautobot answers a failed CSRF check on its pages with 404, not 403; either way nothing changes.
        self.assertIn(strict.post(self.url, {}).status_code, (403, 404))
        self.issue.refresh_from_db()
        self.assertIsNone(self.issue.assignee)

    def test_an_outside_next_is_ignored(self):
        self.client.force_login(self.triager)
        response = self.client.post(self.url, {"next": "https://evil.example/phish"})
        self.assertRedirects(response, self.issue.get_absolute_url(), fetch_redirect_response=False)


class IssuePageClarityTestCase(_IssuesOn, TestCase):
    """The comment form, the Activity card and the Full log link."""

    def setUp(self):
        super().setUp()
        self.wf = workflow("clarity-wf")
        self.admin = User.objects.create_user(username="clarity-admin", is_superuser=True, is_staff=True)
        self.reporter = User.objects.create_user(username="clarity-reporter")
        grant(self.reporter, ["view", "add"], [WorkflowIssue], constraints={"reporter": "$user"})
        self.issue = failed_issue(self.wf, self.admin, reporter=self.reporter)

    def test_comment_form_and_activity_are_labelled(self):
        self.client.force_login(self.admin)
        response = self.client.get(self.issue.get_absolute_url())
        for text in (
            "Add a comment",
            "steps to reproduce",
            "Post comment",
            "Activity",
            "Status changes, assignments and comments, oldest first",
            "No activity yet.",
        ):
            self.assertContains(response, text)
        self.assertContains(response, 'for="id_body"')

    def test_activity_lists_oldest_first(self):
        IssueComment.objects.create(issue=self.issue, author=self.reporter, body="first entry")
        IssueComment.objects.create(issue=self.issue, author=self.admin, body="second entry")
        self.client.force_login(self.admin)
        html = self.client.get(self.issue.get_absolute_url()).content.decode()
        self.assertLess(html.index("first entry"), html.index("second entry"))
        self.assertNotIn("No activity yet.", html)

    def test_full_log_opens_the_debug_log_only_with_permission(self):
        run = self.issue.last_run
        self.client.force_login(self.admin)
        response = self.client.get(self.issue.get_absolute_url())
        self.assertContains(response, f'href="{run.get_absolute_url()}#run-debug-log"')
        run_page = self.client.get(run.get_absolute_url())
        self.assertContains(run_page, 'id="run-debug-collapse"')
        self.assertContains(run_page, "run_page.js")
        self.client.force_login(self.reporter)
        self.assertNotContains(self.client.get(self.issue.get_absolute_url()), "Full log")
