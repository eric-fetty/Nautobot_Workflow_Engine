"""Issues & Feedback, phase 2 PR 6: fix linking, reporter notices and launch known-issues banner."""

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from nautobot_workflow_engine import issues as issue_rules
from nautobot_workflow_engine import owners, services
from nautobot_workflow_engine.models import (
    EMAIL_EVENT_FIX_LINKED,
    EMAIL_EVENT_STATUS_CHANGED,
    EMAIL_RESULT_SENT,
    ISSUE_KIND_AUTO_FAILURE,
    ISSUE_KIND_FEATURE_REQUEST,
    ISSUE_KIND_PROBLEM,
    ISSUE_KIND_QUESTION,
    ISSUE_STATUS_FIX_PUBLISHED,
    ISSUE_STATUS_IN_PROGRESS,
    ISSUE_STATUS_NEW,
    ISSUE_STATUS_RESOLVED,
    IssueDelivery,
    Workflow,
    WorkflowIssue,
    WorkflowRevision,
    WorkflowRun,
)
from nautobot_workflow_engine.tests.test_issues import API, _IssuesOn, failed_issue, grant, set_setting, workflow
from nautobot_workflow_engine.utilities import sync_rules

User = get_user_model()


def _make_revision(wf, number, *, state=WorkflowRevision.STATE_PUBLISHED, comment="", publish_live=False):
    """Create a WorkflowRevision on wf."""
    rev = WorkflowRevision.objects.create(
        workflow=wf,
        number=number,
        state=state,
        definition={"key": wf.key, "name": wf.name},
        yaml=f"key: {wf.key}\nname: {wf.name}\n",
        content_hash=f"hash-{wf.key}-{number}",
        published_at=timezone.now() if state == WorkflowRevision.STATE_PUBLISHED else None,
        comment=comment,
    )
    if publish_live:
        wf.published_revision = rev
        wf.save(update_fields=["published_revision"])
    return rev


class FixLinkingAPITest(_IssuesOn, TestCase):
    """POST /api/plugins/workflow-engine/issues/<id>/link-fix/ and schema."""

    def setUp(self):
        super().setUp()
        self.wf = workflow("link-fix-wf")
        self.other_wf = workflow("other-link-wf")
        self.rev1 = _make_revision(self.wf, 1, state=WorkflowRevision.STATE_PUBLISHED, publish_live=True)
        self.rev2_draft = _make_revision(self.wf, 2, state=WorkflowRevision.STATE_DRAFT)
        self.other_rev = _make_revision(self.other_wf, 1, state=WorkflowRevision.STATE_PUBLISHED, publish_live=True)

        self.reporter = User.objects.create_user(username="lf-reporter", password="pw", email="reporter@example.com")
        self.viewer = User.objects.create_user(username="lf-viewer", password="pw", email="viewer@example.com")
        self.triager = User.objects.create_user(username="lf-triager", password="pw", email="triager@example.com")
        self.owner = User.objects.create_user(username="lf-owner", password="pw", email="owner@example.com")
        self.agent = User.objects.create_user(username="lf-agent", password="pw", email="agent@example.com")

        grant(self.viewer, ["view"], [WorkflowIssue, Workflow])
        grant(self.reporter, ["view", "add"], [WorkflowIssue, Workflow])
        grant(self.triager, ["view", "change"], [WorkflowIssue, Workflow])
        grant(self.agent, ["view", "change"], [WorkflowIssue])
        grant(self.agent, ["view", "view_debug_log"], [WorkflowRun])
        owners.set_owners(self.wf, [("user", self.owner, "owner")])

        self.issue = failed_issue(self.wf, self.reporter, title="VLAN step fails on empty list")

    def _api(self, user):
        client = APIClient()
        client.force_authenticate(user=user)
        return client

    def test_triager_links_published_revision_never_auto_resolves(self):
        res = self._api(self.triager).post(
            f"{API}/issues/{self.issue.pk}/link-fix/",
            {"revision": 1, "note": "Guarded empty list"},
            format="json",
        )
        self.assertEqual(res.status_code, 200)
        self.issue.refresh_from_db()
        self.assertEqual(self.issue.fixed_in_revision, 1)
        self.assertEqual(self.issue.status, ISSUE_STATUS_FIX_PUBLISHED)
        self.assertIsNone(self.issue.resolved_at)
        self.assertIsNone(self.issue.resolved_by)
        comment = self.issue.comments.order_by("-created", "-pk").first()
        self.assertEqual(comment.kind, "system")
        self.assertIn("r1", comment.body)
        self.assertIn("Guarded empty list", comment.body)

    def test_workflow_owner_can_link_fix_by_uuid_and_draft_keeps_status(self):
        res = self._api(self.owner).post(
            f"{API}/issues/{self.issue.pk}/link-fix/",
            {"revision": str(self.rev2_draft.pk)},
            format="json",
        )
        self.assertEqual(res.status_code, 200)
        self.issue.refresh_from_db()
        self.assertEqual(self.issue.fixed_in_revision, 2)
        self.assertEqual(self.issue.status, ISSUE_STATUS_NEW)

    def test_ai_agent_with_debug_view_and_triage_can_link_fix_with_label(self):
        res = self._api(self.agent).post(
            f"{API}/issues/{self.issue.pk}/link-fix/",
            {"revision": "r1", "agent_name": "nauto-bot"},
            format="json",
        )
        self.assertEqual(res.status_code, 200)
        comment = self.issue.comments.order_by("-created", "-pk").first()
        self.assertEqual(comment.agent_name, "nauto-bot")
        self.assertEqual(self.issue.comments.filter(kind="system").count(), 1)

    def test_plain_viewer_and_reporter_are_forbidden(self):
        for person in (self.viewer, self.reporter):
            res = self._api(person).post(f"{API}/issues/{self.issue.pk}/link-fix/", {"revision": 1}, format="json")
            self.assertEqual(res.status_code, 403)

    def test_validation_errors_name_field_and_suggest_fix(self):
        res = self._api(self.triager).post(f"{API}/issues/{self.issue.pk}/link-fix/", {}, format="json")
        self.assertEqual(res.status_code, 400)
        self.assertIn("revision", res.json())

        res = self._api(self.triager).post(
            f"{API}/issues/{self.issue.pk}/link-fix/", {"revision": 1, "status": "resolved"}, format="json"
        )
        self.assertEqual(res.status_code, 400)
        self.assertIn("status", res.json())

        res = self._api(self.triager).post(
            f"{API}/issues/{self.issue.pk}/link-fix/", {"revision": str(self.other_rev.pk)}, format="json"
        )
        self.assertEqual(res.status_code, 400)
        self.assertIn("different workflow", str(res.json()["revision"]))

        res = self._api(self.triager).post(f"{API}/issues/{self.issue.pk}/link-fix/", {"revision": 99}, format="json")
        self.assertEqual(res.status_code, 400)
        self.assertIn("r2", str(res.json()["revision"]))

    def test_off_when_feature_disabled(self):
        set_setting("issues_enabled", False)
        res = self._api(self.triager).post(f"{API}/issues/{self.issue.pk}/link-fix/", {"revision": 1}, format="json")
        self.assertEqual(res.status_code, 404)

    def test_schema_includes_link_fix(self):
        res = self._api(self.triager).get(f"{API}/issues/schema/?document=link_fix")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["required"], ["revision"])


class PublishAndGitApplyFixLinkingTest(_IssuesOn, TestCase):
    """Hooks in services.publish and utilities.sync_rules._record."""

    def setUp(self):
        super().setUp()
        self.author = User.objects.create_user(username="pub-author", password="pw", email="author@example.com")
        self.reporter = User.objects.create_user(username="pub-reporter", password="pw", email="rep@example.com")
        grant(self.author, ["view", "add", "change", "publish"], [Workflow])
        self.definition = {
            "key": "hook-wf",
            "name": "Hook Workflow",
            "description": "",
            "category": "Networking",
            "inputs": [{"key": "site", "label": "Site", "type": "string"}],
            "actions": [{"type": "awx", "name": "step1", "label": "Step 1", "template_id": 3}],
        }
        with patch("nautobot_workflow_engine.utilities.git_publish.schedule_publish"):
            self.wf, self.rev1 = services.publish(
                user=self.author,
                definition=self.definition,
                workflow=None,
                base_revision=None,
                commit_summary="Initial publish",
            )
        self.issue_ref = WorkflowIssue.objects.create(
            workflow=self.wf,
            reporter=self.reporter,
            kind=ISSUE_KIND_PROBLEM,
            title="Fix via publish comment",
        )
        self.issue_draft = WorkflowIssue.objects.create(
            workflow=self.wf,
            reporter=self.reporter,
            kind=ISSUE_KIND_PROBLEM,
            title="Linked to draft before publish",
            status=ISSUE_STATUS_IN_PROGRESS,
        )

    def test_services_publish_links_referenced_and_draft_issues_without_resolving(self):
        draft = _make_revision(self.wf, 2, state=WorkflowRevision.STATE_DRAFT)
        self.issue_draft.fixed_in_revision = draft.number
        self.issue_draft.save(update_fields=["fixed_in_revision"])

        updated = dict(self.definition, description="Fixed")
        with (
            patch("nautobot_workflow_engine.utilities.git_publish.schedule_publish"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            _, rev2 = services.publish(
                user=self.author,
                definition=updated,
                workflow=self.wf,
                base_revision=draft.number,
                commit_summary=f"Handle empty list (fixes {self.issue_ref.reference})",
            )

        self.issue_ref.refresh_from_db()
        self.issue_draft.refresh_from_db()
        self.assertEqual(self.issue_ref.fixed_in_revision, rev2.number)
        self.assertEqual(self.issue_ref.status, ISSUE_STATUS_FIX_PUBLISHED)
        self.assertIsNone(self.issue_ref.resolved_at)

        self.assertEqual(self.issue_draft.fixed_in_revision, rev2.number)
        self.assertEqual(self.issue_draft.status, ISSUE_STATUS_FIX_PUBLISHED)
        self.assertIsNone(self.issue_draft.resolved_at)

    def test_services_publish_swallows_fix_linking_errors(self):
        updated = dict(self.definition, description="Still publishes")
        with (
            patch("nautobot_workflow_engine.utilities.git_publish.schedule_publish"),
            patch("nautobot_workflow_engine.issues.record_published_fix", side_effect=RuntimeError("boom")),
            self.captureOnCommitCallbacks(execute=True),
        ):
            saved, rev = services.publish(
                user=self.author,
                definition=updated,
                workflow=self.wf,
                base_revision=self.rev1.number,
                commit_summary=f"Fixes {self.issue_ref.reference}",
            )
        self.assertEqual(saved.published_revision_id, rev.pk)

    def test_git_apply_links_referenced_issue_without_resolving(self):
        canonical = dict(self.definition, description="From Git")
        touch = {
            "sha": "abc1234",
            "author": "Alice",
            "at": timezone.now(),
            "message": f"Fix VLAN step ({self.issue_ref.reference})",
        }
        with self.captureOnCommitCallbacks(execute=True):
            sync_rules._record(
                self.wf,
                canonical,
                touch,
                b"key: hook-wf\n",
                "workflows/hook-wf.yaml",
                supersede=True,
                reason="Git sync",
            )
        self.wf.refresh_from_db()
        self.issue_ref.refresh_from_db()
        self.assertEqual(self.issue_ref.fixed_in_revision, self.wf.published_revision.number)
        self.assertEqual(self.issue_ref.status, ISSUE_STATUS_FIX_PUBLISHED)
        self.assertIsNone(self.issue_ref.resolved_at)


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend", DEFAULT_FROM_EMAIL="nwe@example.com")
class ReporterNoticeAndEmailTest(_IssuesOn, TestCase):
    """Email event fix_linked (no duplicates, no debug leaks) and in-app reporter notices."""

    def setUp(self):
        super().setUp()
        set_setting("issues_email_enabled", True)
        self.wf = workflow("notice-wf")
        self.rev1 = _make_revision(self.wf, 1, state=WorkflowRevision.STATE_PUBLISHED, publish_live=True)
        self.reporter = User.objects.create_user(username="nt-rep", password="pw", email="rep@example.com")
        self.assignee = User.objects.create_user(username="nt-ass", password="pw", email="ass@example.com")
        self.triager = User.objects.create_user(username="nt-tri", password="pw", email="tri@example.com")
        grant(self.reporter, ["view", "run"], [Workflow])
        grant(self.reporter, ["view"], [WorkflowIssue])
        grant(self.triager, ["view", "change"], [Workflow, WorkflowIssue])
        self.issue = failed_issue(
            self.wf, self.reporter, reporter=self.reporter, assignee=self.assignee, title="Notice test issue"
        )

    def test_link_fix_sends_single_fix_linked_email_without_duplicate_status_changed(self):
        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            issue_rules.link_fix(self.issue, self.rev1, self.triager)

        deliveries = list(IssueDelivery.objects.filter(issue=self.issue))
        events = {row.event for row in deliveries}
        self.assertEqual(events, {EMAIL_EVENT_FIX_LINKED})
        self.assertNotIn(EMAIL_EVENT_STATUS_CHANGED, events)
        recipients = {row.recipient for row in deliveries if row.result == EMAIL_RESULT_SENT}
        self.assertEqual(recipients, {"rep@example.com", "ass@example.com"})
        self.assertEqual(len(mail.outbox), 2)
        for msg in mail.outbox:
            self.assertIn("r1", msg.body)
            self.assertNotIn("hunter2", msg.body)
            self.assertNotIn("s3cret", msg.body)
            self.assertNotIn("Traceback", msg.body)

    def test_launch_page_shows_reporter_notice_only_to_reporter(self):
        issue_rules.link_fix(self.issue, self.rev1, self.triager)
        other_user = User.objects.create_user(username="nt-other", password="pw")
        grant(other_user, ["view", "run"], [Workflow])

        launch_url = reverse("plugins:nautobot_workflow_engine:workflow_launch", kwargs={"key": self.wf.key})

        c_rep = Client()
        c_rep.force_login(self.reporter)
        res_rep = c_rep.get(launch_url)
        self.assertEqual(res_rep.status_code, 200)
        html_rep = res_rep.content.decode()
        self.assertIn("data-nwe-reporter-notice", html_rep)
        self.assertIn(self.issue.reference, html_rep)
        self.assertIn(self.issue.get_absolute_url(), html_rep)

        c_other = Client()
        c_other.force_login(other_user)
        res_other = c_other.get(launch_url)
        self.assertEqual(res_other.status_code, 200)
        self.assertNotIn("data-nwe-reporter-notice", res_other.content.decode())


class IssueDetailLinkFixUITest(_IssuesOn, TestCase):
    """Issue detail page link-fix form and fix notice banner."""

    def setUp(self):
        super().setUp()
        self.wf = workflow("detail-ui-wf")
        self.rev1 = _make_revision(self.wf, 1, state=WorkflowRevision.STATE_PUBLISHED, publish_live=True)
        self.triager = User.objects.create_user(username="ui-tri", password="pw")
        self.viewer = User.objects.create_user(username="ui-view", password="pw")
        grant(self.triager, ["view", "change"], [WorkflowIssue, Workflow])
        grant(self.viewer, ["view"], [WorkflowIssue, Workflow])
        self.issue = WorkflowIssue.objects.create(
            workflow=self.wf,
            reporter=self.viewer,
            kind=ISSUE_KIND_PROBLEM,
            title="UI link fix test",
        )
        self.link_url = reverse("plugins:nautobot_workflow_engine:workflowissue_link_fix", kwargs={"pk": self.issue.pk})

    def test_get_link_fix_returns_405(self):
        client = Client()
        client.force_login(self.triager)
        res = client.get(self.link_url)
        self.assertEqual(res.status_code, 405)

    def test_post_link_fix_updates_issue_and_renders_notice(self):
        client = Client()
        client.force_login(self.triager)
        res = client.post(self.link_url, {"revision": "1", "note": "Patched template"})
        self.assertEqual(res.status_code, 302)
        self.issue.refresh_from_db()
        self.assertEqual(self.issue.fixed_in_revision, 1)
        self.assertEqual(self.issue.status, ISSUE_STATUS_FIX_PUBLISHED)

        detail = client.get(self.issue.get_absolute_url())
        self.assertEqual(detail.status_code, 200)
        html = detail.content.decode()
        self.assertIn("data-nwe-issue-fix-notice", html)
        self.assertIn("Fix published in revision r1", html)
        self.assertIn("nwe-issue-link-fix-form", html)

    def test_viewer_cannot_see_form_or_link_fix(self):
        client = Client()
        client.force_login(self.viewer)
        detail = client.get(self.issue.get_absolute_url())
        self.assertEqual(detail.status_code, 200)
        self.assertNotIn("nwe-issue-link-fix-form", detail.content.decode())

        res = client.post(self.link_url, {"revision": "1"})
        self.assertEqual(res.status_code, 302)
        self.issue.refresh_from_db()
        self.assertIsNone(self.issue.fixed_in_revision)


class LaunchKnownIssuesBannerTest(_IssuesOn, TestCase):
    """One-line known-issues banner on workflow_launch.html."""

    def setUp(self):
        super().setUp()
        self.wf = workflow("banner-wf")
        _make_revision(self.wf, 1, state=WorkflowRevision.STATE_PUBLISHED, publish_live=True)
        self.with_view = User.objects.create_user(username="bn-view", password="pw")
        self.no_issue_perm = User.objects.create_user(username="bn-plain", password="pw")
        grant(self.with_view, ["view", "run"], [Workflow])
        grant(self.with_view, ["view"], [WorkflowIssue])
        grant(self.no_issue_perm, ["view", "run"], [Workflow])
        self.url = reverse("plugins:nautobot_workflow_engine:workflow_launch", kwargs={"key": self.wf.key})

    def test_banner_excludes_feature_requests_questions_and_closed_issues(self):
        WorkflowIssue.objects.create(workflow=self.wf, kind=ISSUE_KIND_FEATURE_REQUEST, title="Add CSV export")
        WorkflowIssue.objects.create(workflow=self.wf, kind=ISSUE_KIND_QUESTION, title="How does this work?")
        WorkflowIssue.objects.create(
            workflow=self.wf, kind=ISSUE_KIND_PROBLEM, status=ISSUE_STATUS_RESOLVED, title="Old fixed problem"
        )
        client = Client()
        client.force_login(self.with_view)
        res = client.get(self.url)
        self.assertEqual(res.status_code, 200)
        self.assertNotIn("data-nwe-known-issues-banner", res.content.decode())

    def test_banner_shows_link_for_issue_viewer_and_plain_count_without_details_for_others(self):
        WorkflowIssue.objects.create(workflow=self.wf, kind=ISSUE_KIND_PROBLEM, title="Secret VLAN crash")
        WorkflowIssue.objects.create(workflow=self.wf, kind=ISSUE_KIND_AUTO_FAILURE, title="Auto failure crash")

        c_view = Client()
        c_view.force_login(self.with_view)
        html_view = c_view.get(self.url).content.decode()
        self.assertIn("data-nwe-known-issues-banner", html_view)
        self.assertIn("2 open problems", html_view)
        self.assertIn(f"?workflow={self.wf.key}&amp;is_open=true", html_view)

        c_plain = Client()
        c_plain.force_login(self.no_issue_perm)
        html_plain = c_plain.get(self.url).content.decode()
        self.assertIn("data-nwe-known-issues-banner", html_plain)
        self.assertIn("2 open problems", html_plain)
        self.assertNotIn("View open issues", html_plain)
        self.assertNotIn("Secret VLAN crash", html_plain)

    def test_zero_ui_when_issues_disabled(self):
        WorkflowIssue.objects.create(workflow=self.wf, kind=ISSUE_KIND_PROBLEM, title="Open problem")
        set_setting("issues_enabled", False)
        client = Client()
        client.force_login(self.with_view)
        html = client.get(self.url).content.decode()
        self.assertNotIn("data-nwe-known-issues-banner", html)
        self.assertNotIn("data-nwe-reporter-notice", html)
