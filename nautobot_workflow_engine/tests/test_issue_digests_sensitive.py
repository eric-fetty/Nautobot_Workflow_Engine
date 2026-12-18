"""Tests for PR 9: daily issue digests, unacknowledged escalation, Teams docs, and sensitive inputs."""

from datetime import timedelta
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import TestCase, override_settings
from django.utils import timezone
from nautobot.extras.models import Job as JobModel
from nautobot.extras.models import ScheduledJob

from nautobot_workflow_engine import (
    issue_alerts,
    issue_evidence,
    issue_replay,
    issues,
    launch_ui,
    redaction,
    run_log,
)
from nautobot_workflow_engine.forms import DynamicWorkflowForm
from nautobot_workflow_engine.models import (
    EMAIL_EVENT_DIGEST,
    EMAIL_EVENT_ESCALATED,
    EMAIL_EVENT_NEW_REPORT,
    EMAIL_RESULT_CAPPED,
    EMAIL_RESULT_NO_ADDRESS,
    EMAIL_RESULT_SENT,
    ISSUE_STATUS_ACKNOWLEDGED,
    ISSUE_STATUS_NEW,
    ISSUE_STATUS_RESOLVED,
    IssueComment,
    IssueDelivery,
    Workflow,
    WorkflowInput,
    WorkflowIssue,
    WorkflowOwnership,
    WorkflowRun,
)
from nautobot_workflow_engine.schema.builder_payload import builder_from_definition, definition_from_builder
from nautobot_workflow_engine.schema.normalize import normalize
from nautobot_workflow_engine.schema.validate import validate
from nautobot_workflow_engine.tests.test_issues import set_setting

User = get_user_model()


def _reset_settings(**overrides):
    defaults = {
        "issues_enabled": True,
        "issues_email_enabled": True,
        "issues_email_channel": "default",
        "issues_email_detail": "summary",
        "issues_email_link_base": "https://nautobot.example.com",
        "issues_notify_cooldown_minutes": 0,
        "issues_max_emails_per_hour": 30,
        "issues_digest_enabled": False,
        "issues_digest_hour": 8,
        "issues_escalate_after_hours": 0,
    }
    defaults.update(overrides)
    for key, value in defaults.items():
        set_setting(key, value)


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend", DEFAULT_FROM_EMAIL="nb@example.com")
class IssueDigestTests(TestCase):
    """Daily digest generation, delivery, empty-skip, dedup, overflow alerts, and scheduling."""

    def setUp(self):
        mail.outbox.clear()
        _reset_settings(issues_digest_enabled=True, issues_digest_hour=8)
        self.owner = User.objects.create_user(username="wf_owner", password="pw", email="owner@example.com")
        self.empty_owner = User.objects.create_user(username="quiet_owner", password="pw", email="quiet@example.com")
        self.no_mail_owner = User.objects.create_user(username="nomail_owner", password="pw", email="")
        self.wf = Workflow.objects.create(key="digest-wf", name="Digest Workflow", enabled=True, raw_definition={})
        self.quiet_wf = Workflow.objects.create(key="quiet-wf", name="Quiet Workflow", enabled=True, raw_definition={})
        self.nomail_wf = Workflow.objects.create(
            key="nomail-wf", name="NoMail Workflow", enabled=True, raw_definition={}
        )
        WorkflowOwnership.objects.create(workflow=self.wf, user=self.owner, role="owner")
        WorkflowOwnership.objects.create(workflow=self.quiet_wf, user=self.empty_owner, role="owner")
        WorkflowOwnership.objects.create(workflow=self.nomail_wf, user=self.no_mail_owner, role="owner")

    def test_disabled_digest_sends_nothing(self):
        set_setting("issues_digest_enabled", False)
        WorkflowIssue.objects.create(workflow=self.wf, workflow_name=self.wf.name, title="Open bug")
        result = issue_alerts.send_daily_digests()
        self.assertEqual(result["sent"], 0)
        self.assertEqual(len(mail.outbox), 0)

    def test_sends_digest_skips_empty_and_dedups_same_day(self):
        open_issue = WorkflowIssue.objects.create(
            workflow=self.wf,
            workflow_name=self.wf.name,
            title="Backup script failed with token=supersecret123",
            severity="high",
            status=ISSUE_STATUS_NEW,
        )
        # Resolved issue on quiet_wf should NOT trigger a digest for quiet_owner.
        WorkflowIssue.objects.create(
            workflow=self.quiet_wf,
            workflow_name=self.quiet_wf.name,
            title="Old fixed bug",
            status=ISSUE_STATUS_RESOLVED,
        )
        # Open issue on nomail_wf logs NO_ADDRESS.
        WorkflowIssue.objects.create(
            workflow=self.nomail_wf,
            workflow_name=self.nomail_wf.name,
            title="Owner has no email",
            status=ISSUE_STATUS_NEW,
        )
        # Overflow alert held back by hourly cap rolls into the digest.
        IssueDelivery.objects.create(
            issue=open_issue,
            event=EMAIL_EVENT_NEW_REPORT,
            user=self.owner,
            recipient=self.owner.email,
            channel_name="default",
            result=EMAIL_RESULT_CAPPED,
        )

        result = issue_alerts.send_daily_digests()
        self.assertEqual(result["sent"], 1)
        self.assertEqual(result["no_address"], 1)
        self.assertEqual(len(mail.outbox), 1)
        msg = mail.outbox[0]
        self.assertEqual(msg.to, ["owner@example.com"])
        self.assertIn("1 open", msg.subject)
        self.assertIn(open_issue.reference, msg.body)
        self.assertIn("Held-back alerts from the last 24h: 1", msg.body)
        self.assertNotIn("supersecret123", msg.body)
        self.assertIn("[REDACTED]", msg.body)

        self.assertTrue(
            IssueDelivery.objects.filter(
                event=EMAIL_EVENT_DIGEST,
                user=self.owner,
                result=EMAIL_RESULT_SENT,
            ).exists()
        )
        self.assertTrue(
            IssueDelivery.objects.filter(
                event=EMAIL_EVENT_DIGEST,
                user=self.no_mail_owner,
                result=EMAIL_RESULT_NO_ADDRESS,
            ).exists()
        )

        # Running again within 20 hours dedups and sends nothing.
        second = issue_alerts.send_daily_digests()
        self.assertEqual(second["sent"], 0)
        self.assertGreaterEqual(second["skipped_dedup"], 1)
        self.assertEqual(len(mail.outbox), 1)

    def test_ensure_issue_schedules_tracks_settings(self):
        User.objects.create_superuser(username="sched_admin", password="pw", email="sched@example.com")
        JobModel.objects.get_or_create(
            module_name="nautobot_workflow_engine.jobs",
            job_class_name="IssueDigestJob",
            defaults={"name": "Send Daily Workflow Issue Digest", "enabled": True},
        )
        JobModel.objects.get_or_create(
            module_name="nautobot_workflow_engine.jobs",
            job_class_name="IssueEscalationJob",
            defaults={"name": "Escalate Unacknowledged Workflow Issues", "enabled": True},
        )
        set_setting("issues_digest_enabled", False)
        set_setting("issues_escalate_after_hours", 0)
        self.assertFalse(issue_alerts.ensure_issue_schedules())
        self.assertFalse(ScheduledJob.objects.filter(name=issue_alerts.DIGEST_SCHEDULE_NAME).exists())

        set_setting("issues_digest_enabled", True)
        set_setting("issues_digest_hour", 14)
        set_setting("issues_escalate_after_hours", 12)
        self.assertTrue(issue_alerts.ensure_issue_schedules())
        digest_sched = ScheduledJob.objects.get(name=issue_alerts.DIGEST_SCHEDULE_NAME)
        esc_sched = ScheduledJob.objects.get(name=issue_alerts.ESCALATION_SCHEDULE_NAME)
        self.assertTrue(digest_sched.enabled)
        self.assertEqual(digest_sched.crontab, "0 14 * * *")
        self.assertTrue(esc_sched.enabled)
        self.assertEqual(esc_sched.crontab, "0 * * * *")
        # Nautobot's scheduler disables schedules without a user, so both must have an owner.
        self.assertIsNotNone(digest_sched.user_id)
        self.assertIsNotNone(esc_sched.user_id)

        # A schedule left without a user (created before this fix) is repaired when enabled.
        ScheduledJob.objects.filter(pk=digest_sched.pk).update(user=None)
        issue_alerts.ensure_issue_schedules()
        digest_sched.refresh_from_db()
        self.assertIsNotNone(digest_sched.user_id)
        self.assertTrue(digest_sched.enabled)

        # Turning off disables the rows cleanly.
        set_setting("issues_digest_enabled", False)
        set_setting("issues_escalate_after_hours", 0)
        self.assertTrue(issue_alerts.ensure_issue_schedules())
        digest_sched.refresh_from_db()
        esc_sched.refresh_from_db()
        self.assertFalse(digest_sched.enabled)
        self.assertFalse(esc_sched.enabled)


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend", DEFAULT_FROM_EMAIL="nb@example.com")
class IssueEscalationTests(TestCase):
    """Unacknowledged-issue escalation trigger, recipient routing, timeline comment, and dedup."""

    def setUp(self):
        mail.outbox.clear()
        _reset_settings(issues_escalate_after_hours=4)
        self.owner = User.objects.create_user(username="esc_owner", password="pw", email="owner@example.com")
        self.escalator = User.objects.create_user(username="esc_lead", password="pw", email="lead@example.com")
        self.wf = Workflow.objects.create(key="esc-wf", name="Escalation Workflow", enabled=True, raw_definition={})
        WorkflowOwnership.objects.create(workflow=self.wf, user=self.owner, role="owner")
        WorkflowOwnership.objects.create(workflow=self.wf, user=self.escalator, role="escalation")

    def test_escalates_stale_new_issue_once_and_skips_fresh_or_acknowledged(self):
        now = timezone.now()
        stale = WorkflowIssue.objects.create(
            workflow=self.wf,
            workflow_name=self.wf.name,
            title="Stale unacknowledged issue",
            status=ISSUE_STATUS_NEW,
        )
        WorkflowIssue.objects.filter(pk=stale.pk).update(created=now - timedelta(hours=6))

        fresh = WorkflowIssue.objects.create(
            workflow=self.wf,
            workflow_name=self.wf.name,
            title="Fresh new issue",
            status=ISSUE_STATUS_NEW,
        )
        WorkflowIssue.objects.filter(pk=fresh.pk).update(created=now - timedelta(hours=1))

        acked = WorkflowIssue.objects.create(
            workflow=self.wf,
            workflow_name=self.wf.name,
            title="Already acknowledged issue",
            status=ISSUE_STATUS_ACKNOWLEDGED,
        )
        WorkflowIssue.objects.filter(pk=acked.pk).update(created=now - timedelta(hours=10))

        first = issue_alerts.escalate_unacknowledged_issues(now=now)
        self.assertEqual(first["escalated"], 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["lead@example.com"])
        self.assertIn("Escalated (unacknowledged)", mail.outbox[0].subject)
        self.assertTrue(
            IssueComment.objects.filter(
                issue=stale,
                kind="system",
                body__startswith=issue_alerts.ESCALATION_COMMENT_PREFIX,
            ).exists()
        )
        self.assertTrue(
            IssueDelivery.objects.filter(
                issue=stale,
                event=EMAIL_EVENT_ESCALATED,
                result=EMAIL_RESULT_SENT,
            ).exists()
        )

        # Second run must NOT re-escalate the same issue.
        second = issue_alerts.escalate_unacknowledged_issues(now=now + timedelta(hours=1))
        self.assertEqual(second["escalated"], 0)
        self.assertEqual(second["skipped_dedup"], 1)
        self.assertEqual(len(mail.outbox), 1)


class SensitiveInputTests(TestCase):
    """Schema validation, builder round-trip, launch masking, and redaction for sensitive: true inputs."""

    def setUp(self):
        _reset_settings()
        self.user = User.objects.create_user(username="sens_user", password="pw", email="s@example.com")
        self.wf = Workflow.objects.create(key="sens-wf", name="Sensitive Workflow", enabled=True, raw_definition={})
        # Key name intentionally does NOT match any built-in secret heuristic (no password/token/key/etc.).
        self.wi = WorkflowInput.objects.create(
            workflow=self.wf,
            key="customer_pin",
            label="Customer PIN",
            input_type="string",
            required=True,
            sensitive=True,
        )
        self.plain_wi = WorkflowInput.objects.create(
            workflow=self.wf,
            key="site_code",
            label="Site Code",
            input_type="string",
            required=False,
            sensitive=False,
        )

    def test_schema_and_builder_round_trip(self):
        definition = normalize(
            {
                "key": "sens-demo",
                "name": "Sensitive Demo",
                "inputs": [
                    {
                        "key": "customer_pin",
                        "label": "Customer PIN",
                        "type": "string",
                        "required": True,
                        "sensitive": True,
                    },
                    {"key": "site_code", "label": "Site Code", "type": "string"},
                ],
                "actions": [{"name": "step1", "type": "nautobot", "script": "scripts/noop.py"}],
            }
        )
        self.assertEqual(validate(definition), [])
        payload = builder_from_definition(definition)
        self.assertTrue(payload["inputs"][0]["sensitive"])
        self.assertFalse(payload["inputs"][1]["sensitive"])
        rebuilt = definition_from_builder(payload)
        self.assertTrue(rebuilt["inputs"][0].get("sensitive"))
        self.assertNotIn("sensitive", rebuilt["inputs"][1])

    def test_launch_ui_and_dynamic_form_mask_sensitive_input(self):
        spec = launch_ui.field_spec(self.wi)
        self.assertTrue(spec["sensitive"])
        self.assertFalse(launch_ui.field_spec(self.plain_wi)["sensitive"])

        form = DynamicWorkflowForm(workflow=self.wf)
        self.assertEqual(form.fields["customer_pin"].widget.input_type, "password")
        self.assertEqual(form.fields["site_code"].widget.input_type, "text")

    def test_redaction_in_logs_evidence_bundle_and_replay_pack(self):
        snapshot = {
            "key": self.wf.key,
            "name": self.wf.name,
            "inputs": [
                {"key": "customer_pin", "type": "string", "sensitive": True},
                {"key": "site_code", "type": "string"},
            ],
            "actions": [],
        }
        run = WorkflowRun.objects.create(
            workflow=self.wf,
            requested_by=self.user,
            inputs={"customer_pin": "987654", "site_code": "ORD1"},
            definition_snapshot=snapshot,
            status="failed",
        )
        run_log.append_log(run, "Connecting with customer_pin=987654 for site_code=ORD1", level="INFO", phase="main")
        run_log.append_user_output(run, "customer_pin: 987654\n")
        run.save()

        self.assertNotIn("987654", run.log)
        self.assertIn("[REDACTED]", run.log)
        self.assertIn("ORD1", run.log)
        self.assertNotIn("987654", run.user_log)

        cleaned = issue_evidence.redacted_inputs(run)
        self.assertEqual(cleaned["customer_pin"], redaction.REDACTED)
        self.assertEqual(cleaned["site_code"], "ORD1")

        issue = WorkflowIssue.objects.create(
            workflow=self.wf,
            workflow_name=self.wf.name,
            title="Failed with sensitive input",
            first_run=run,
            last_run=run,
            inputs={"customer_pin": "987654", "site_code": "ORD1"},
            reporter=self.user,
        )
        bundle = issues.build_bundle(issue, self.user)
        self.assertEqual(bundle["inputs"]["customer_pin"], redaction.REDACTED)
        self.assertEqual(bundle["inputs"]["site_code"], "ORD1")

        pack = issue_replay.build_replay_pack(issue, self.user)
        self.assertEqual(pack["inputs"]["customer_pin"], redaction.REDACTED)
        self.assertEqual(pack["inputs"]["site_code"], "ORD1")


class WebhooksDocsTests(TestCase):
    """Verify the Teams webhook documentation exists and is linked in mkdocs.yml."""

    def test_teams_webhook_doc_present_and_linked(self):
        repo_root = Path(__file__).resolve().parents[2]
        doc = (repo_root / "docs/admin/issues_webhooks.md").read_text(encoding="utf-8")
        self.assertIn("AdaptiveCard", doc)
        self.assertIn("WorkflowIssue", doc)
        mkdocs = (repo_root / "mkdocs.yml").read_text(encoding="utf-8")
        self.assertIn("admin/issues_webhooks.md", mkdocs)


class StudioSensitiveCheckboxTests(TestCase):
    """The Workflow Builder (studio.js) shows a Sensitive switch on every input and round-trips it."""

    def test_studio_builder_has_sensitive_switch_and_loads_it(self):
        static = Path(__file__).resolve().parents[1] / "static" / "nautobot_workflow_engine" / "js" / "builder"
        studio = (static / "studio.js").read_text(encoding="utf-8")
        store = (static / "store.js").read_text(encoding="utf-8")
        self.assertIn('"data-bind": `${base}.sensitive`, checked: Boolean(input.sensitive) }, "Sensitive"', studio)
        self.assertIn("input.sensitive = Boolean(item.sensitive);", store)
        self.assertIn('"required", "sensitive", "default"', store)
        template = (
            Path(__file__).resolve().parents[1] / "templates/nautobot_workflow_engine/workflow_builder.html"
        ).read_text(encoding="utf-8")
        self.assertIn("studio.js", template)

    def test_studio_payload_round_trips_sensitive(self):
        payload = builder_from_definition(
            normalize(
                {
                    "key": "sens-studio",
                    "name": "Sensitive Studio",
                    "inputs": [{"key": "customer_pin", "type": "string", "sensitive": True}],
                    "actions": [],
                }
            )
        )
        self.assertTrue(payload["inputs"][0]["sensitive"])
        # What the studio sends back after ticking/unticking the switch.
        payload["inputs"][0]["sensitive"] = True
        self.assertTrue(definition_from_builder(payload)["inputs"][0].get("sensitive"))
        payload["inputs"][0]["sensitive"] = False
        self.assertNotIn("sensitive", definition_from_builder(payload)["inputs"][0])
