"""Issues & Feedback PR 5: email notifications, channels, flood control, the email log and cleanup."""

import datetime as dt
import os
import ssl
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core import mail
from django.core.mail.backends.locmem import EmailBackend as LocmemBackend
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone
from nautobot.extras.models import Secret, SecretsGroup, SecretsGroupAssociation
from rest_framework.test import APIClient

from nautobot_workflow_engine import issue_email
from nautobot_workflow_engine import issues as issue_rules
from nautobot_workflow_engine.models import (
    IssueDelivery,
    IssueEmailChannel,
    Workflow,
    WorkflowIssue,
    WorkflowOwnership,
    WorkflowRun,
)
from nautobot_workflow_engine.run_retention import build_policy, preview, preview_text, run_cleanup
from nautobot_workflow_engine.settings_helpers import get_setting
from nautobot_workflow_engine.tests.test_auto_report import results
from nautobot_workflow_engine.tests.test_issues import API, LOG, _IssuesOn, failed_issue, grant, set_setting, workflow
from nautobot_workflow_engine.tests.test_settings_page import _post_data

User = get_user_model()
TEST_BACKEND = "nautobot_workflow_engine.tests.test_issue_email.RecordingBackend"


class RecordingBackend(LocmemBackend):
    """Django's in-memory backend that remembers how the last connection was made."""

    last_kwargs = {}

    def __init__(self, *args, **kwargs):
        RecordingBackend.last_kwargs = dict(kwargs)
        super().__init__(*args, **kwargs)


class BrokenBackend(LocmemBackend):
    """A mail server that refuses every connection."""

    def open(self):
        raise ConnectionRefusedError("[Errno 111] Connection refused (password=hunter2)")


class _EmailOn(_IssuesOn):
    """Issues and email on, one workflow with an owner, a backup and a reporter."""

    def setUp(self):
        super().setUp()
        set_setting("issues_email_enabled", True)
        set_setting("issues_email_link_base", "https://nautobot.example.com")
        self.wf = workflow()
        self.owner = User.objects.create_user(username="owner1", email="owner1@example.com")
        self.backup = User.objects.create_user(username="backup1", email="backup1@example.com")
        self.reporter = User.objects.create_user(username="reporter1", email="reporter1@example.com")
        self.triager = User.objects.create_user(username="triager1", email="triager1@example.com")
        self.admin = User.objects.create_user(
            username="mail-admin", email="admin@example.com", is_superuser=True, is_staff=True
        )
        WorkflowOwnership.objects.create(workflow=self.wf, user=self.owner, role="owner")
        WorkflowOwnership.objects.create(workflow=self.wf, user=self.backup, role="backup")
        mail.outbox = []

    def report(self, user=None, **kw):
        values = {"kind": "problem", "title": "VLAN form rejects 4000", "description": "password=hunter2 typed"}
        values.update(kw)
        with self.captureOnCommitCallbacks(execute=True):
            return issue_rules.create_report(user or self.reporter, workflow=self.wf, **values)

    def failed_run(self, message="VLAN 4100 is outside 1-4094", revision=None):
        with self.captureOnCommitCallbacks(execute=True):
            run = WorkflowRun.objects.create(
                workflow=self.wf,
                requested_by=self.admin,
                status="failed",
                inputs={"site": "DAL1", "api_token": "s3cret"},
                log=LOG,
                phase_results=results(message),
            )
            if revision is not None:
                WorkflowRun.objects.filter(pk=run.pk).update(revision_number=revision)
        return run


class EmailOffTestCase(_EmailOn, TestCase):
    """Off by default, and off means nothing is queued or opened."""

    def test_off_by_default(self):
        set_setting("issues_email_enabled", False)
        with mock.patch.object(issue_email, "get_connection") as connection:
            issue = self.report()
            with self.captureOnCommitCallbacks(execute=True) as callbacks:
                issue_rules.apply_triage(issue, {"assignee": self.triager, "status": "acknowledged"}, self.admin)
        self.assertEqual(callbacks, [])
        connection.assert_not_called()
        self.assertEqual(mail.outbox, [])
        self.assertFalse(IssueDelivery.objects.exists())

    def test_needs_issues_on_too(self):
        set_setting("issues_enabled", False)
        issue = failed_issue(self.wf, self.admin)
        with self.captureOnCommitCallbacks(execute=True) as callbacks:
            issue_email.notify(issue, "new_failure")
        self.assertEqual(callbacks, [])
        self.assertEqual(issue_email.deliver(issue.pk, "new_failure"), [])


class RecipientsTestCase(_EmailOn, TestCase):
    def test_owners_then_backups_and_never_the_actor(self):
        issue = failed_issue(self.wf, self.admin, assignee=self.triager, reporter=self.reporter)
        names = lambda event, actor=None: [(u.username, r) for u, r in issue_email.recipients(issue, event, actor)]  # noqa: E731
        self.assertEqual(names("new_failure"), [("owner1", "owner")])
        self.assertEqual(names("regression"), [("owner1", "owner"), ("triager1", "assignee")])
        self.assertEqual(names("assigned"), [("triager1", "assignee")])
        self.assertEqual(names("assigned", self.triager), [])
        self.assertEqual(names("status_changed", self.triager), [("reporter1", "reporter")])
        self.owner.email = ""
        self.owner.save()
        self.assertEqual(names("new_report"), [("backup1", "backup"), ("owner1", "owner")])

    def test_group_owners_inactive_people_and_one_email_per_address(self):
        team = Group.objects.create(name="netops-mail")
        member = User.objects.create_user(username="member1", email="OWNER1@example.com")
        gone = User.objects.create_user(username="gone1", email="gone@example.com", is_active=False)
        member.groups.add(team)
        gone.groups.add(team)
        WorkflowOwnership.objects.create(workflow=self.wf, group=team, role="owner")
        issue = failed_issue(self.wf, self.admin)
        people = [user.username for user, _reason in issue_email.recipients(issue, "new_failure")]
        self.assertEqual(people, ["owner1"])


class ReportEmailTestCase(_EmailOn, TestCase):
    def test_new_report_emails_the_owner_with_a_link_and_no_secrets(self):
        issue = self.report()
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.to, ["owner1@example.com"])
        self.assertEqual(message.subject, f"[{issue.reference}] New report: VLAN form rejects 4000")
        self.assertIn(f"https://nautobot.example.com{issue.get_absolute_url()}", message.body)
        self.assertIn("reporter1 reported a problem", message.body)
        self.assertIn("you are an owner of this workflow", message.body)
        html = message.alternatives[0][0]
        self.assertIn(f'href="https://nautobot.example.com{issue.get_absolute_url()}"', html)
        for text in (message.body, html, message.subject):
            self.assertNotIn("hunter2", text)
        # Summary by default: the description isn't sent.
        self.assertNotIn("typed", message.body)
        row = IssueDelivery.objects.get()
        self.assertEqual(
            (row.event, row.result, row.recipient, row.channel_name),
            ("new_report", "sent", "owner1@example.com", "default"),
        )

    def test_api_report_emails_the_owner(self):
        grant(self.reporter, ["view", "add"], [WorkflowIssue])
        grant(self.reporter, ["view"], [Workflow])
        client = APIClient()
        client.force_authenticate(self.reporter)
        with self.captureOnCommitCallbacks(execute=True):
            response = client.post(
                f"{API}/issues/", {"kind": "question", "title": "How?", "workflow": self.wf.key}, format="json"
            )
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual([m.to for m in mail.outbox], [["owner1@example.com"]])

    def test_path_only_without_the_site_address(self):
        set_setting("issues_email_link_base", "")
        issue = self.report()
        body = mail.outbox[0].body
        self.assertIn(f"Open the issue: {issue.get_absolute_url()}", body)
        self.assertIn("Address of this Nautobot", body)

    def test_full_detail_adds_description_and_gates_error_type(self):
        set_setting("issues_email_detail", "full")
        issue = failed_issue(self.wf, self.admin, description="Bad VLAN token=abc123", revision_number=3)
        subject, text, _html = issue_email.render_email(issue, "new_failure", self.owner, "owner")
        self.assertIn("Bad VLAN", text)
        self.assertNotIn("abc123", text)
        self.assertIn("Step:      create_vlan (main)", text)
        self.assertIn("Revision:  3", text)
        self.assertNotIn("Error:", text)
        _s, text, _h = issue_email.render_email(issue, "new_failure", self.admin, "owner")
        self.assertIn("Error:     ValueError", text)
        self.assertNotIn("Traceback", text)
        self.assertTrue(subject.startswith(f"[{issue.reference}] New failure:"))


class TriageEmailTestCase(_EmailOn, TestCase):
    def test_assigned_and_status_changed(self):
        issue = self.report()
        mail.outbox = []
        with self.captureOnCommitCallbacks(execute=True):
            issue_rules.apply_triage(issue, {"assignee": self.triager, "status": "acknowledged"}, self.admin)
        sent = sorted((m.to[0], m.subject) for m in mail.outbox)
        self.assertEqual(
            sent,
            [
                ("reporter1@example.com", f"[{issue.reference}] Now acknowledged: VLAN form rejects 4000"),
                ("triager1@example.com", f"[{issue.reference}] Assigned to you: VLAN form rejects 4000"),
                ("triager1@example.com", f"[{issue.reference}] Now acknowledged: VLAN form rejects 4000"),
            ],
        )
        status_mail = next(m for m in mail.outbox if m.to == ["reporter1@example.com"])
        self.assertIn("mail-admin changed the status from New to Acknowledged.", status_mail.body)

    def test_assign_to_me_sends_nothing_to_yourself(self):
        issue = self.report()
        mail.outbox = []
        with self.captureOnCommitCallbacks(execute=True):
            issue_rules.assign_to_me(issue, self.triager)
        self.assertEqual(mail.outbox, [])

    def test_cooldown_holds_back_the_same_email(self):
        issue = self.report()
        mail.outbox = []
        for status in ("acknowledged", "in_progress"):
            with self.captureOnCommitCallbacks(execute=True):
                issue_rules.apply_triage(issue, {"status": status}, self.admin)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(
            list(
                IssueDelivery.objects.filter(event="status_changed")
                .order_by("created")
                .values_list("result", flat=True)
            ),
            ["sent", "cooldown"],
        )
        set_setting("issues_notify_cooldown_minutes", 0)
        with self.captureOnCommitCallbacks(execute=True):
            issue_rules.apply_triage(issue, {"status": "acknowledged"}, self.admin)
        self.assertEqual(len(mail.outbox), 2)

    def test_no_address_is_logged_not_sent(self):
        self.reporter.email = ""
        self.reporter.save()
        issue = self.report()
        with self.captureOnCommitCallbacks(execute=True):
            issue_rules.apply_triage(issue, {"status": "acknowledged"}, self.admin)
        row = IssueDelivery.objects.get(event="status_changed")
        self.assertEqual((row.result, row.user, row.recipient), ("no_address", self.reporter, ""))


class AutoFailureEmailTestCase(_EmailOn, TestCase):
    def setUp(self):
        super().setUp()
        set_setting("issues_auto_report_enabled", True)
        set_setting("issues_notify_cooldown_minutes", 0)

    def test_first_failure_milestones_and_regression(self):
        self.failed_run()
        issue = WorkflowIssue.objects.get()
        self.assertEqual([m.subject for m in mail.outbox], [f"[{issue.reference}] New failure: {issue.title}"])
        for _ in range(8):
            self.failed_run()
        self.assertEqual(len(mail.outbox), 1)
        self.failed_run()
        issue.refresh_from_db()
        self.assertEqual(issue.occurrence_count, 10)
        self.assertEqual(mail.outbox[-1].subject, f"[{issue.reference}] Seen 10 times: {issue.title}")
        self.assertIn("happened 10 times", mail.outbox[-1].body)
        with self.captureOnCommitCallbacks(execute=True):
            issue_rules.apply_triage(issue, {"status": "resolved"}, self.admin)
        count = len(mail.outbox)
        self.failed_run()
        self.assertEqual(mail.outbox[-1].subject, f"[{issue.reference}] Regression: {issue.title}")
        self.assertEqual(len(mail.outbox), count + 1)

    def test_wont_fix_repeats_are_quiet(self):
        self.failed_run()
        issue = WorkflowIssue.objects.get()
        WorkflowIssue.objects.filter(pk=issue.pk).update(status="wont_fix", occurrence_count=9)
        mail.outbox = []
        self.failed_run()
        self.assertEqual(mail.outbox, [])

    def test_storm_never_passes_the_hourly_limit(self):
        set_setting("issues_max_emails_per_hour", 2)
        for _ in range(105):
            self.failed_run()
        self.assertEqual(WorkflowIssue.objects.count(), 1)
        self.assertEqual(len(mail.outbox), 2)
        self.assertEqual(
            list(IssueDelivery.objects.order_by("created").values_list("event", "result")),
            [("new_failure", "sent"), ("repeat", "sent"), ("repeat", "capped")],
        )

    def test_mail_errors_never_break_the_issue(self):
        with mock.patch.object(issue_email, "get_connection", side_effect=RuntimeError("smtp exploded token=abc")):
            self.failed_run()
        issue = WorkflowIssue.objects.get()
        self.assertEqual(issue.occurrence_count, 1)
        row = IssueDelivery.objects.get()
        self.assertEqual(row.result, "failed")
        self.assertIn("smtp exploded", row.error)
        self.assertNotIn("abc", row.error)
        with mock.patch.object(issue_email, "_deliver", side_effect=RuntimeError("boom")):
            self.assertEqual(issue_email.deliver(issue.pk, "new_failure"), [])


class ChannelTestCase(_EmailOn, TestCase):
    def setUp(self):
        super().setUp()
        self.channel = IssueEmailChannel.objects.create(
            name="relay", host="smtp.example.com", port=2525, from_address="wfe@example.com", verify_tls=False
        )
        set_setting("issues_email_channel", "relay")

    def test_channel_settings_and_secrets_group_sign_in(self):
        group = SecretsGroup.objects.create(name="smtp-relay")
        for secret_type, variable in (("username", "NWE_TEST_SMTP_USER"), ("password", "NWE_TEST_SMTP_PASS")):
            secret = Secret.objects.create(
                name=f"smtp-{secret_type}", provider="environment-variable", parameters={"variable": variable}
            )
            SecretsGroupAssociation.objects.create(
                secrets_group=group, secret=secret, access_type="Generic", secret_type=secret_type
            )
        self.channel.secrets_group = group
        self.channel.save()
        with mock.patch.dict(os.environ, {"NWE_TEST_SMTP_USER": "mailer", "NWE_TEST_SMTP_PASS": "pa55"}):
            with mock.patch.object(issue_email, "CHANNEL_BACKEND", TEST_BACKEND):
                self.report()
        self.assertEqual(mail.outbox[0].from_email, "wfe@example.com")
        kwargs = RecordingBackend.last_kwargs
        self.assertEqual(
            (kwargs["host"], kwargs["port"], kwargs["username"], kwargs["password"]),
            ("smtp.example.com", 2525, "mailer", "pa55"),
        )
        self.assertTrue(kwargs["use_tls"])
        self.assertFalse(kwargs["use_ssl"])
        self.assertFalse(kwargs["verify_tls"])
        row = IssueDelivery.objects.get()
        self.assertEqual((row.channel_name, row.result), ("relay", "sent"))
        self.assertNotIn("pa55", row.error)

    def test_missing_or_off_channel_is_logged(self):
        self.channel.enabled = False
        self.channel.save()
        self.report()
        row = IssueDelivery.objects.get()
        self.assertEqual(row.result, "failed")
        self.assertIn("turned off", row.error)
        self.assertEqual(mail.outbox, [])

    def test_events_and_lowest_severity(self):
        self.channel.events = ["new_failure"]
        self.channel.save()
        with mock.patch.object(issue_email, "CHANNEL_BACKEND", TEST_BACKEND):
            self.report()
            self.assertEqual(mail.outbox, [])
            self.channel.events = []
            self.channel.min_severity = "high"
            self.channel.save()
            self.report(title="Second")
            self.assertEqual(mail.outbox, [])
            self.report(title="Third", kind="question")
            issue = WorkflowIssue.objects.get(title="Third")
            WorkflowIssue.objects.filter(pk=issue.pk).update(severity="critical")
            issue_email.deliver(issue.pk, "new_report")
        self.assertEqual(len(mail.outbox), 1)

    def test_connection_failure_is_redacted(self):
        with mock.patch.object(
            issue_email, "CHANNEL_BACKEND", "nautobot_workflow_engine.tests.test_issue_email.BrokenBackend"
        ):
            issue = self.report()
        row = IssueDelivery.objects.get(issue=issue)
        self.assertEqual(row.result, "failed")
        self.assertIn("Connection refused", row.error)
        self.assertNotIn("hunter2", row.error)

    def test_certificate_checks(self):
        on = issue_email.ChannelEmailBackend(host="x", verify_tls=True).ssl_context
        off = issue_email.ChannelEmailBackend(host="x", verify_tls=False).ssl_context
        self.assertEqual(on.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(on.check_hostname)
        self.assertEqual(off.verify_mode, ssl.CERT_NONE)


class TestSendTestCase(_EmailOn, TestCase):
    def test_settings_page_button_works_while_email_is_off(self):
        set_setting("issues_email_enabled", False)
        client = Client()
        client.force_login(self.admin)
        response = client.post(reverse("plugins:nautobot_workflow_engine:issue_email_test"), follow=True)
        self.assertContains(response, "Sent a test email to admin@example.com through default.")
        self.assertEqual(mail.outbox[0].subject, "Workflow Engine test email")
        self.assertEqual(IssueDelivery.objects.get().event, "test")
        self.assertEqual(client.get(reverse("plugins:nautobot_workflow_engine:issue_email_test")).status_code, 405)

    def test_settings_page_button_is_admin_only(self):
        client = Client()
        client.force_login(self.owner)
        response = client.post(reverse("plugins:nautobot_workflow_engine:issue_email_test"))
        self.assertIn(response.status_code, (302, 403))
        self.assertEqual(mail.outbox, [])

    def test_no_address(self):
        self.admin.email = ""
        self.admin.save()
        ok, detail = issue_email.send_test(self.admin.email, user=self.admin)
        self.assertFalse(ok)
        self.assertIn("no email address", detail)

    def test_api_test_endpoint(self):
        channel = IssueEmailChannel.objects.create(
            name="relay2", host="smtp.example.com", from_address="wfe@example.com"
        )
        client = APIClient()
        client.force_authenticate(self.owner)
        url = f"{API}/email-channels/{channel.pk}/test/"
        self.assertEqual(client.post(url, {}, format="json").status_code, 404)
        client.force_authenticate(self.admin)
        with mock.patch.object(issue_email, "CHANNEL_BACKEND", TEST_BACKEND):
            response = client.post(url, {"to": "ops@example.com"}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()["ok"])
        self.assertEqual(mail.outbox[0].to, ["ops@example.com"])
        self.assertEqual(client.post(url, {"to": "not-an-address"}, format="json").status_code, 400)

    def test_settings_tab_has_editable_recipient_prefilled(self):
        client = Client()
        client.force_login(self.admin)
        page = client.get(reverse("plugins:nautobot_workflow_engine:config") + "?tab=email")
        self.assertContains(page, 'id="nwe-test-email-to"')
        self.assertContains(page, 'name="to"')
        self.assertContains(page, 'value="admin@example.com"')
        self.assertContains(page, 'for="nwe-test-email-to"')
        self.assertNotContains(page, "Send a test email to admin@example.com")
        # The address box sits in the settings form's markup but belongs to the separate test form.
        self.assertContains(page, 'form="nwe-email-test-form"')

    def test_settings_sends_to_a_custom_address(self):
        client = Client()
        client.force_login(self.admin)
        response = client.post(
            reverse("plugins:nautobot_workflow_engine:issue_email_test"), {"to": " ops@example.com "}
        )
        self.assertRedirects(
            response, reverse("plugins:nautobot_workflow_engine:config") + "?tab=email", fetch_redirect_response=False
        )
        self.assertEqual(mail.outbox[0].to, ["ops@example.com"])
        self.assertEqual(IssueDelivery.objects.get().recipient, "ops@example.com")

    def test_settings_rejects_blank_or_invalid_address(self):
        client = Client()
        client.force_login(self.admin)
        url = reverse("plugins:nautobot_workflow_engine:issue_email_test")
        back = reverse("plugins:nautobot_workflow_engine:config") + "?tab=email"
        response = client.post(url, {"to": "   "}, follow=True)
        self.assertRedirects(response, back)
        self.assertContains(response, "Enter an email address to send the test email to.")
        response = client.post(url, {"to": "not-an-address"}, follow=True)
        self.assertRedirects(response, back)
        self.assertContains(response, "not-an-address is not a valid email address.")
        self.assertEqual(mail.outbox, [])
        self.assertFalse(IssueDelivery.objects.exists())

    def test_channel_page_has_editable_recipient_prefilled(self):
        channel = IssueEmailChannel.objects.create(name="relay3", host="smtp.example.com")
        client = Client()
        client.force_login(self.admin)
        page = client.get(channel.get_absolute_url())
        self.assertContains(page, 'id="nwe-channel-test-to"')
        self.assertContains(page, 'value="admin@example.com"')

    def test_channel_page_sends_to_a_custom_address_and_rejects_bad_ones(self):
        channel = IssueEmailChannel.objects.create(name="relay4", host="smtp.example.com")
        client = Client()
        client.force_login(self.admin)
        url = reverse("plugins:nautobot_workflow_engine:issueemailchannel_test", kwargs={"pk": channel.pk})
        with mock.patch.object(issue_email, "CHANNEL_BACKEND", TEST_BACKEND):
            response = client.post(url, {"to": "ops@example.com"})
            self.assertRedirects(response, channel.get_absolute_url(), fetch_redirect_response=False)
            self.assertEqual(mail.outbox[-1].to, ["ops@example.com"])
            response = client.post(url, {}, follow=True)
            self.assertEqual(mail.outbox[-1].to, ["admin@example.com"])
            before = len(mail.outbox)
            response = client.post(url, {"to": ""}, follow=True)
            self.assertContains(response, "Enter an email address to send the test email to.")
            response = client.post(url, {"to": "nope"}, follow=True)
            self.assertContains(response, "nope is not a valid email address.")
            self.assertEqual(len(mail.outbox), before)

    def test_api_accepts_recipient_and_rejects_blank(self):
        channel = IssueEmailChannel.objects.create(name="relay5", host="smtp.example.com")
        client = APIClient()
        client.force_authenticate(self.admin)
        url = f"{API}/email-channels/{channel.pk}/test/"
        with mock.patch.object(issue_email, "CHANNEL_BACKEND", TEST_BACKEND):
            response = client.post(url, {"recipient": "ops@example.com"}, format="json")
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(mail.outbox[-1].to, ["ops@example.com"])
            response = client.post(url, {}, format="json")
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(mail.outbox[-1].to, ["admin@example.com"])
            self.assertEqual(client.post(url, {"to": ""}, format="json").status_code, 400)
            bad = client.post(url, {"recipient": "nope"}, format="json")
            self.assertEqual(bad.status_code, 400)
            self.assertIn("recipient", bad.json())


class ChannelPagesAndApiTestCase(_EmailOn, TestCase):
    def test_pages(self):
        channel = IssueEmailChannel.objects.create(
            name="relay", host="smtp.example.com", from_address="wfe@example.com"
        )
        set_setting("issues_email_channel", "relay")
        client = Client()
        client.force_login(self.admin)
        for name, kwargs in (
            ("issueemailchannel_list", {}),
            ("issueemailchannel", {"pk": channel.pk}),
            ("issueemailchannel_add", {}),
            ("issuedelivery_list", {}),
        ):
            with self.subTest(name=name):
                response = client.get(reverse(f"plugins:nautobot_workflow_engine:{name}", kwargs=kwargs))
                self.assertEqual(response.status_code, 200)
        detail = client.get(channel.get_absolute_url())
        self.assertContains(detail, "In use")
        self.assertContains(detail, 'id="nwe-channel-test-to"')
        with mock.patch.object(issue_email, "CHANNEL_BACKEND", TEST_BACKEND):
            response = client.post(
                reverse("plugins:nautobot_workflow_engine:issueemailchannel_test", kwargs={"pk": channel.pk}),
                follow=True,
            )
        self.assertContains(response, "Sent a test email to admin@example.com through relay.")
        self.assertEqual(
            client.get(
                reverse("plugins:nautobot_workflow_engine:issueemailchannel_test", kwargs={"pk": channel.pk})
            ).status_code,
            405,
        )
        set_setting("issues_enabled", False)
        self.assertEqual(
            client.get(reverse("plugins:nautobot_workflow_engine:issueemailchannel_list")).status_code, 404
        )

    def test_add_form_validates(self):
        client = Client()
        client.force_login(self.admin)
        response = client.post(
            reverse("plugins:nautobot_workflow_engine:issueemailchannel_add"),
            {
                "name": "bad",
                "host": "smtp://x",
                "port": 70000,
                "security": "starttls",
                "from_address": "a@example.com",
                "timeout_seconds": 10,
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Enter the server name only")
        self.assertContains(response, "between 1 and 65535")
        self.assertFalse(IssueEmailChannel.objects.exists())

    def test_api_crud_and_log(self):
        client = APIClient()
        client.force_authenticate(self.admin)
        response = client.post(
            f"{API}/email-channels/",
            {
                "name": "relay",
                "host": "smtp.example.com",
                "port": 587,
                "from_address": "wfe@example.com",
                "events": ["regression", "new_failure"],
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()["events"], ["new_failure", "regression"])
        bad = client.post(
            f"{API}/email-channels/", {"name": "x", "host": "a b", "from_address": "wfe@example.com"}, format="json"
        )
        self.assertEqual(bad.status_code, 400)
        self.assertIn("host", bad.json())
        self.report()
        log = client.get(f"{API}/email-deliveries/?result=sent").json()
        self.assertEqual(log["count"], 1)
        self.assertEqual(log["results"][0]["event"], "new_report")
        self.assertEqual(client.post(f"{API}/email-deliveries/", {}, format="json").status_code, 405)
        client.force_authenticate(self.owner)
        self.assertEqual(client.get(f"{API}/email-channels/").status_code, 403)

    def test_issue_page_counts_emails_for_log_readers(self):
        issue = self.report()
        client = Client()
        client.force_login(self.admin)
        self.assertContains(client.get(issue.get_absolute_url()), "1 sent")

    def test_settings_page_saves_email_settings(self):
        IssueEmailChannel.objects.create(name="relay", host="smtp.example.com", from_address="wfe@example.com")
        client = Client()
        client.force_login(self.admin)
        page = client.get(reverse("plugins:nautobot_workflow_engine:config"))
        self.assertContains(page, "Send email notifications")
        self.assertContains(page, 'form="nwe-email-test-form"')
        response = client.post(
            reverse("plugins:nautobot_workflow_engine:config"),
            _post_data(
                issues_email_enabled="on",
                issues_email_channel="relay",
                issues_email_link_base="https://nb.example.com/",
                issues_max_emails_per_hour=5,
            ),
        )
        self.assertEqual(
            response.status_code, 302, getattr(response, "context", None) and response.context["form"].errors
        )
        self.assertEqual(get_setting("issues_email_channel"), "relay")
        self.assertEqual(get_setting("issues_email_link_base"), "https://nb.example.com")
        self.assertEqual(get_setting("issues_max_emails_per_hour"), 5)
        bad = client.post(
            reverse("plugins:nautobot_workflow_engine:config"),
            _post_data(issues_email_link_base="https://nb.example.com/?x=1"),
        )
        self.assertContains(bad, "without ? or #")


class CleanupTestCase(_EmailOn, TestCase):
    def test_old_email_log_and_closed_issues(self):
        now = timezone.now()
        old_closed = failed_issue(self.wf, self.admin, status="resolved")
        open_issue = failed_issue(self.wf, self.admin)
        WorkflowIssue.objects.filter(pk=old_closed.pk).update(resolved_at=now - dt.timedelta(days=40))
        old = IssueDelivery.objects.create(
            issue=open_issue, event="new_failure", result="sent", recipient="a@example.com"
        )
        IssueDelivery.objects.filter(pk=old.pk).update(created=now - dt.timedelta(days=91))
        IssueDelivery.objects.create(issue=open_issue, event="new_failure", result="sent", recipient="b@example.com")
        policy = build_policy(enabled=True, age=365, statuses=["success"])
        self.assertIn("1 email log entry", preview_text(preview(policy, now=now)))
        self.assertEqual(run_cleanup(policy, dry_run=True, now=now)["deliveries_removed"], 1)
        set_setting("retention_closed_issue_days", 30)
        result = run_cleanup(policy, now=now)
        self.assertEqual((result["deliveries_removed"], result["closed_issues_removed"]), (1, 1))
        self.assertEqual(list(WorkflowIssue.objects.values_list("pk", flat=True)), [open_issue.pk])
        self.assertEqual(IssueDelivery.objects.count(), 1)

    def test_cleanup_off_deletes_nothing(self):
        IssueDelivery.objects.create(event="test", result="sent")
        IssueDelivery.objects.update(created=timezone.now() - dt.timedelta(days=400))
        run_cleanup(build_policy(enabled=False))
        self.assertEqual(IssueDelivery.objects.count(), 1)
