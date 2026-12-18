"""Issues & Feedback PR 2: write-time redaction, who sees the Debug Log, leaner logs, and run records."""

import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from constance import config as constance_config
from django.apps import apps as django_apps
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.contrib.contenttypes.models import ContentType
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from nautobot.users.models import ObjectPermission

from nautobot_workflow_engine import executors, run_log
from nautobot_workflow_engine.datasources import save_workflow_definition
from nautobot_workflow_engine.default_permissions import (
    DEFAULT_PERMISSIONS,
    VIEW_DEBUG_LOGS,
    ensure_default_permissions,
)
from nautobot_workflow_engine.forms import WorkflowEngineSettingsForm
from nautobot_workflow_engine.models import WorkflowIssue, WorkflowRevision, WorkflowRun
from nautobot_workflow_engine.settings_helpers import DEFAULTS, constance_key, get_setting

User = get_user_model()
PACKAGE = Path(run_log.__file__).resolve().parent
_SEQ = 0


def grant(user, actions, constraints=None):
    """Give ``user`` one object permission on workflow runs."""
    global _SEQ  # pylint: disable=global-statement
    _SEQ += 1
    permission = ObjectPermission.objects.create(
        name=f"run-log-test-{_SEQ}", actions=actions, constraints=constraints, enabled=True
    )
    permission.object_types.add(ContentType.objects.get_for_model(WorkflowRun))
    permission.users.add(user)
    return permission


def set_visible_to_all(value):
    setattr(constance_config, constance_key(run_log.VISIBLE_TO_ALL_SETTING), value)


DEFINITION = {
    "key": "backup-config",
    "name": "Backup config",
    "description": "",
    "category": "Networking",
    "inputs": [{"key": "site", "label": "Site", "type": "string"}],
    "actions": [{"type": "awx", "name": "backup", "label": "Back up", "template_id": 3}],
}


class AppendLogTestCase(SimpleTestCase):
    """One helper writes both logs, redacting first."""

    def test_appends_a_redacted_line_to_the_debug_log(self):
        run = SimpleNamespace(log="first", user_log="", log_index=[])
        written = run_log.append_log(run, "connect password=hunter2 token=abc123")
        self.assertEqual(written, "connect password=[REDACTED] token=[REDACTED]")
        lines = run.log.splitlines()
        self.assertEqual(lines[0], "first")
        self.assertTrue(run_log.STRUCTURED_PREFIX_RE.match(lines[1]))
        self.assertEqual(run_log.strip_log_prefix(lines[1]), "connect password=[REDACTED] token=[REDACTED]")
        self.assertEqual(len(run.log_index), 1)
        self.assertEqual(run.log_index[0]["start_line"], 2)
        self.assertEqual(run.log_index[0]["end_line"], 2)
        self.assertEqual(run.user_log, "")

    def test_keeps_the_leading_newline_style_unless_tidy(self):
        run = SimpleNamespace(log="", user_log=None, log_index=[])
        run_log.append_log(run, "a")
        self.assertTrue(run.log.startswith("\n"))
        self.assertEqual(run_log.strip_log_prefix(run.log.splitlines()[1]), "a")
        self.assertEqual(run.log_index[0]["start_line"], 2)
        run = SimpleNamespace(log="", user_log=None, log_index=[])
        run_log.append_log(run, "a", tidy=True)
        run_log.append_log(run, "b", tidy=True)
        lines = run.log.splitlines()
        self.assertEqual([run_log.strip_log_prefix(line) for line in lines], ["a", "b"])
        self.assertEqual([(e["start_line"], e["end_line"]) for e in run.log_index], [(1, 1), (2, 2)])

    def test_user_and_debug_flags(self):
        run = SimpleNamespace(log="", user_log="", log_index=[])
        run_log.append_log(run, "Blocked. Authorization: Bearer abcdefghijkl", user=True, tidy=True)
        self.assertEqual(run.user_log, "Blocked. Authorization: [REDACTED]")
        self.assertEqual(run_log.strip_log_prefix(run.log), run.user_log)
        run_log.append_log(run, "only for the user", debug=False, user=True, tidy=True)
        self.assertNotIn("only for the user", run.log)
        self.assertTrue(run.user_log.endswith("only for the user"))

    def test_streamed_script_output_is_redacted_without_adding_newlines(self):
        run = SimpleNamespace(log="", user_log="Start\n")
        run_log.append_user_output(run, "api_key=SECRETVALUE ok\n")
        run_log.append_user_output(run, "done")
        self.assertEqual(run.user_log, "Start\napi_key=[REDACTED] ok\ndone")

    def test_pem_jwt_and_url_passwords(self):
        run = SimpleNamespace(log="", user_log="")
        run_log.append_log(
            run,
            "-----BEGIN PRIVATE KEY-----\nMIIabc\n-----END PRIVATE KEY-----\n"
            "jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2lnbmF0dXJl\n"
            "fetch https://admin:pa55@awx.example.com/api",
        )
        self.assertNotIn("MIIabc", run.log)
        self.assertNotIn("eyJzdWIiOiIxIn0", run.log)
        self.assertNotIn("pa55", run.log)
        self.assertIn("https://[REDACTED]@awx.example.com/api", run.log)

    def test_the_typed_inputs_dump_of_older_runs(self):
        run = SimpleNamespace(log="", user_log="")
        run_log.append_log(run, "  api_token: str = tok_live_9f8e7d\n  device: str = leaf-09")
        self.assertNotIn("tok_live_9f8e7d", run.log)
        self.assertIn("device: str = leaf-09", run.log)

    def test_comparisons_are_not_taken_for_secrets(self):
        run = SimpleNamespace(log="", user_log="")
        run_log.append_log(run, "Skipped action 'x' (when='token_valid == true' → False)")
        self.assertIn("token_valid == true", run.log)


class OneWriterTestCase(SimpleTestCase):
    """Nothing in the app writes a run log except through run_log."""

    WRITE = re.compile(r"\.(?:log|user_log)\s*(?:\+=|=(?!=))")

    def test_no_direct_log_writes(self):
        offenders = []
        for path in PACKAGE.rglob("*.py"):
            relative = path.relative_to(PACKAGE).as_posix()
            if relative.startswith(("tests/", "migrations/")) or relative == "run_log.py":
                continue
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if self.WRITE.search(line):
                    offenders.append(f"{relative}:{number}: {line.strip()}")
        self.assertEqual(offenders, [], "Write run logs with run_log.append_log / append_user_output")

    def test_every_log_update_fields_also_saves_log_index(self):
        offenders = []
        pattern = re.compile(r"update_fields\s*=\s*\[([^\]]+)\]", re.DOTALL)
        for path in PACKAGE.rglob("*.py"):
            relative = path.relative_to(PACKAGE).as_posix()
            if relative.startswith(("tests/", "migrations/")):
                continue
            text = path.read_text(encoding="utf-8")
            for match in pattern.finditer(text):
                body = match.group(1)
                if '"log"' in body or "'log'" in body:
                    if '"log_index"' not in body and "'log_index'" not in body:
                        line_no = text[: match.start()].count("\n") + 1
                        offenders.append(f"{relative}:{line_no}: {match.group(0).strip()}")
        self.assertEqual(offenders, [], "Every save(update_fields=[..., 'log', ...]) must also include 'log_index'")


class LeanerLogsTestCase(SimpleTestCase):
    """Normal runs don't dump inputs or every step's results; failures and tracebacks stay."""

    def _phase(self, outcome):
        class _Actions(list):
            def order_by(self, *fields):
                return self

            def count(self):
                return len(self)

        action = SimpleNamespace(id=1, name="backup", phase="main", order=0, when="", action_type="nautobot")
        run = SimpleNamespace(
            workflow=SimpleNamespace(source_repo=None, actions=SimpleNamespace(filter=lambda **kw: _Actions([action]))),
            log="",
            user_log="",
            phase_results={},
            pk=None,
            save=lambda update_fields=None: None,
        )
        with patch.object(executors, "get_jinja_environment") as env, patch.object(
            executors, "_run_action_with_context"
        ) as run_action:
            env.return_value.from_string.return_value.render.return_value = "true"
            run_action.side_effect = outcome
            executors._execute_phase_actions(run, {"results": {}}, "main")
        return run.log

    def test_success_has_no_results_line(self):
        log = self._phase(lambda *a: {"status": "success", "return_value": {"password": "p", "rows": 12}})
        self.assertIn("Starting action 'backup'", log)
        self.assertNotIn("Results:", log)
        self.assertNotIn("rows", log)

    def test_a_failed_step_says_why(self):
        log = self._phase(lambda *a: {"status": "failed", "return_value": None, "error": "timeout token=abc"})
        self.assertIn("Action 'backup' ended failed: timeout token=[REDACTED]", log)

    def test_an_exception_keeps_its_traceback(self):
        def boom(*args):
            raise ValueError("bad secret=xyz")

        log = self._phase(boom)
        self.assertIn("Action 'backup' failed: bad secret=[REDACTED]", log)
        self.assertIn("Traceback (most recent call last)", log)

    def test_no_inputs_dump_in_the_executor(self):
        source = (PACKAGE / "executors.py").read_text(encoding="utf-8")
        self.assertNotIn("Enhanced inputs context", source)
        self.assertNotIn("Results: {result", source)


class _RunsMixin:
    @classmethod
    def setUpTestData(cls):
        cls.workflow = save_workflow_definition(dict(DEFINITION), source_repo=None)
        cls.revision = WorkflowRevision.objects.create(
            workflow=cls.workflow, number=3, state="published", source="api", definition=dict(DEFINITION)
        )
        cls.workflow.published_revision = cls.revision
        cls.workflow.save()
        cls.admin = User.objects.create(username="runlog-admin", is_superuser=True)
        cls.viewer = User.objects.create(username="runlog-viewer")
        grant(cls.viewer, ["view"])
        cls.author = User.objects.create(username="runlog-author")
        grant(cls.author, ["view", "view_debug_log"])

    def tearDown(self):
        set_visible_to_all(DEFAULTS[run_log.VISIBLE_TO_ALL_SETTING])
        super().tearDown()

    def _run(self, **fields):
        values = {
            "workflow": self.workflow,
            "requested_by": self.admin,
            "inputs": {"site": "DAL1"},
            "status": "failed",
            "log": "step one\nold line password=hunter2",
            "user_log": "Backed up leaf-01",
        }
        values.update(fields)
        return WorkflowRun.objects.create(**values)


class VisibilityRuleTestCase(_RunsMixin, TestCase):
    """Superuser and View debug logs always; others only while the setting is on."""

    def test_default_is_hidden(self):
        self.assertIs(DEFAULTS["debug_log_visible_to_all"], False)
        self.assertIs(run_log.debug_log_visible_to_all(), False)

    def test_who_sees_it(self):
        run = self._run()
        self.assertTrue(run_log.can_see_debug_log(self.admin, run))
        self.assertTrue(run_log.can_see_debug_log(self.author, run))
        self.assertFalse(run_log.can_see_debug_log(self.viewer, run))
        self.assertFalse(run_log.can_see_debug_log(AnonymousUser(), run))
        set_visible_to_all(True)
        self.assertTrue(run_log.can_see_debug_log(self.viewer, run))
        stranger = User.objects.create(username="runlog-stranger")
        self.assertFalse(run_log.can_see_debug_log(stranger, run))

    def test_a_constraint_limits_view_debug_logs(self):
        scoped = User.objects.create(username="runlog-scoped")
        grant(scoped, ["view"])
        grant(scoped, ["view_debug_log"], constraints={"workflow__category": "Other"})
        self.assertFalse(run_log.can_see_debug_log(scoped, self._run()))

    def test_the_permission_is_ready_made_and_unassigned(self):
        row = next(row for row in DEFAULT_PERMISSIONS if row[0] == VIEW_DEBUG_LOGS)
        self.assertEqual(row[2], [("nautobot_workflow_engine", "workflowrun")])
        self.assertEqual(row[3], ["view_debug_log"])
        ObjectPermission.objects.filter(name=VIEW_DEBUG_LOGS).delete()
        self.assertIn(VIEW_DEBUG_LOGS, ensure_default_permissions(apps=django_apps))
        permission = ObjectPermission.objects.get(name=VIEW_DEBUG_LOGS)
        self.assertFalse(permission.users.exists() or permission.groups.exists())


class RunPageGateTestCase(_RunsMixin, TestCase):
    """The run page and its progress JSON follow the rule; both logs are redacted when shown."""

    def _page(self, user, run):
        self.client.force_login(user)
        response = self.client.get(reverse("plugins:nautobot_workflow_engine:workflow_run", kwargs={"pk": run.pk}))
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def _progress(self, user, run):
        self.client.force_login(user)
        response = self.client.get(
            reverse("plugins:nautobot_workflow_engine:workflow_run_progress", kwargs={"pk": run.pk})
        )
        self.assertEqual(response.status_code, 200)
        return response.json()

    def test_hidden_from_a_viewer(self):
        run = self._run()
        content = self._page(self.viewer, run)
        self.assertIn("User Log", content)
        self.assertIn("Backed up leaf-01", content)
        self.assertNotIn("run-debug-log", content)
        self.assertNotIn("Debug Log", content)
        self.assertNotIn("Definition snapshot", content)
        self.assertNotIn("old line", content)
        payload = self._progress(self.viewer, run)
        self.assertIsNone(payload["log"])
        self.assertIs(payload["debug_log_visible"], False)
        self.assertEqual(payload["user_log"], "Backed up leaf-01")

    def test_shown_to_view_debug_logs_and_redacted(self):
        run = self._run()
        content = self._page(self.author, run)
        self.assertRegex(content, r'<pre id="run-debug-log"[^>]*>step one\nold line password=\[REDACTED\]</pre>')
        self.assertNotIn("hunter2", content)
        payload = self._progress(self.author, run)
        self.assertEqual(payload["log"], "step one\nold line password=[REDACTED]")
        self.assertIs(payload["debug_log_visible"], True)

    def test_setting_on_shows_it_to_viewers(self):
        set_visible_to_all(True)
        run = self._run()
        self.assertIn('id="run-debug-log"', self._page(self.viewer, run))
        self.assertIsNotNone(self._progress(self.viewer, run)["log"])

    def test_old_user_logs_are_redacted_when_shown(self):
        run = self._run(user_log="Logged in with password=letmein")
        content = self._page(self.viewer, run)
        self.assertNotIn("letmein", content)
        self.assertNotIn("letmein", self._progress(self.viewer, run)["user_log"])


class RevisionAndSnapshotTestCase(_RunsMixin, TestCase):
    """Each run records its revision and a copy of the definition (Q19)."""

    def test_a_new_run_records_both(self):
        run = self._run()
        run.refresh_from_db()
        self.assertEqual(run.revision, self.revision)
        self.assertEqual(run.revision_number, 3)
        self.assertEqual(run.definition_snapshot["key"], "backup-config")
        self.assertIsInstance(run.definition_snapshot, dict)

    def test_snapshot_is_a_copy(self):
        run = self._run()
        self.workflow.raw_definition["name"] = "Changed later"
        self.workflow.save()
        run.refresh_from_db()
        self.assertEqual(run.definition_snapshot["name"], "Backup config")

    def test_given_values_are_kept(self):
        run = self._run(definition_snapshot={"key": "given"}, revision_number=1)
        run.refresh_from_db()
        self.assertEqual(run.definition_snapshot, {"key": "given"})

    def test_revision_survives_deletion(self):
        run = self._run()
        other = WorkflowRevision.objects.create(
            workflow=self.workflow, number=4, state="superseded", source="api", definition={}
        )
        run.revision = other
        run.revision_number = 4
        run.save()
        other.delete()
        run.refresh_from_db()
        self.assertIsNone(run.revision)
        self.assertEqual(run.revision_number, 4)

    def test_without_a_published_revision(self):
        self.workflow.published_revision = None
        self.workflow.save()
        self.revision.state = "superseded"
        self.revision.save()
        run = self._run()
        self.assertIsNone(run.revision_number)
        self.assertEqual(run.definition_snapshot["key"], "backup-config")

    def test_execution_refreshes_the_record(self):
        run = self._run(status="running", log="")
        newer = WorkflowRevision.objects.create(
            workflow=self.workflow, number=5, state="published", source="api", definition=dict(DEFINITION)
        )
        self.workflow.published_revision = newer
        self.workflow.save()
        run.workflow.refresh_from_db()
        with patch.object(executors, "_should_show_workflow", return_value=True), patch.object(
            executors, "_build_enhanced_inputs_context", return_value={"site": "DAL1"}
        ), patch.object(executors, "_build_execution_context", return_value={"results": {}}), patch.object(
            executors, "_execute_phase_actions", return_value={"any_failed": False, "results": {}}
        ):
            executors._run_workflow_synchronous(run)
        run.refresh_from_db()
        self.assertEqual(run.revision_number, 5)
        self.assertNotIn("Enhanced inputs context", run.log)
        self.assertNotIn("DAL1", run.log)

    def test_run_page_shows_revision_and_snapshot(self):
        run = self._run()
        self.client.force_login(self.author)
        content = self.client.get(run.get_absolute_url()).content.decode()
        self.assertRegex(content, r'id="run-revision">\s*3')
        self.assertIn("Definition snapshot", content)
        self.assertIn("key: backup-config", content)
        # Publishing again shows the current revision next to the one that ran.
        newer = WorkflowRevision.objects.create(
            workflow=self.workflow, number=6, state="published", source="api", definition=dict(DEFINITION)
        )
        self.workflow.published_revision = newer
        self.workflow.save()
        content = self.client.get(run.get_absolute_url()).content.decode()
        self.assertIn('<span class="badge nwe-badge-neutral"', content)
        self.assertIn("now 6", content)

    def test_viewer_sees_revision_but_not_snapshot(self):
        run = self._run()
        self.client.force_login(self.viewer)
        content = self.client.get(run.get_absolute_url()).content.decode()
        self.assertRegex(content, r'id="run-revision">\s*3')
        self.assertNotIn("Definition snapshot", content)

    def test_old_runs_say_not_recorded(self):
        run = self._run()
        WorkflowRun.objects.filter(pk=run.pk).update(revision=None, revision_number=None, definition_snapshot=None)
        self.client.force_login(self.author)
        content = self.client.get(run.get_absolute_url()).content.decode()
        self.assertIn("Not recorded", content)
        self.assertNotIn("Definition snapshot", content)

    def test_snapshot_display_is_redacted(self):
        definition = dict(DEFINITION, description="Uses password=hunter2 for now")
        run = self._run(definition_snapshot=definition)
        self.client.force_login(self.author)
        content = self.client.get(run.get_absolute_url()).content.decode()
        self.assertNotIn("hunter2", content)
        self.assertIn("key: backup-config", content)

    def test_an_issue_takes_the_run_revision(self):
        run = self._run()
        issue = WorkflowIssue.objects.create(title="Fails", workflow=self.workflow, first_run=run, last_run=run)
        self.assertEqual(issue.revision_number, 3)


class StepsPanelRedactionTestCase(_RunsMixin, TestCase):
    """The Steps panel shows errors and outputs redacted; the stored results stay as they were."""

    def test_error_and_output_are_redacted_for_display(self):
        from nautobot_workflow_engine.run_steps import run_step_panel

        results = {
            "backup": {
                "status": "failed",
                "return_value": {"lines": 12, "api_token": "tok_live_1"},
                "error": "Login refused for https://netops:Winter2026@leaf.example.net",
            }
        }
        run = self._run(phase_results={"main": {"executed": True, "any_failed": True, "results": results}})
        step = next(
            step for phase in run_step_panel(run)["phases"] for step in phase["steps"] if step["name"] == "backup"
        )
        self.assertNotIn("Winter2026", step["error"])
        self.assertNotIn("tok_live_1", step["output"])
        self.assertIn('"lines": 12', step["output"])
        run.refresh_from_db()
        self.assertEqual(run.phase_results["main"]["results"]["backup"]["return_value"]["api_token"], "tok_live_1")


class UpgradeMigrationTestCase(_RunsMixin, TestCase):
    """Migration 0022 keeps the Debug Log visible on installs that already have runs."""

    def test_no_runs_keeps_it_hidden(self):
        WorkflowRun.objects.all().delete()
        self.assertFalse(run_log.keep_debug_log_visible_on_upgrade(django_apps, None))
        self.assertIs(get_setting("debug_log_visible_to_all"), False)

    def test_existing_runs_turn_it_on(self):
        self._run()
        self.assertTrue(run_log.keep_debug_log_visible_on_upgrade(django_apps, None))
        self.assertIs(get_setting("debug_log_visible_to_all"), True)

    def test_nautobot_config_wins(self):
        self._run()
        with override_settings(PLUGINS_CONFIG={"nautobot_workflow_engine": {"debug_log_visible_to_all": False}}):
            self.assertFalse(run_log.keep_debug_log_visible_on_upgrade(django_apps, None))
        self.assertIs(bool(getattr(constance_config, constance_key("debug_log_visible_to_all"))), False)


class SettingsPageTestCase(_RunsMixin, TestCase):
    """The switch is on the Settings page, in the Run history card."""

    def test_form_has_the_switch(self):
        form = WorkflowEngineSettingsForm(initial=WorkflowEngineSettingsForm.initial_from_settings())
        self.assertIn("debug_log_visible_to_all", form.fields)
        self.assertIs(form.initial["debug_log_visible_to_all"], False)

    def test_saving_turns_it_on(self):
        self.client.force_login(User.objects.create(username="runlog-settings", is_superuser=True, is_staff=True))
        data = WorkflowEngineSettingsForm.initial_from_settings()
        data["show_disabled"] = ""
        data["debug_log_visible_to_all"] = "on"
        response = self.client.post(reverse("plugins:nautobot_workflow_engine:config"), data)
        self.assertEqual(response.status_code, 302)
        self.assertIs(run_log.debug_log_visible_to_all(), True)
        page = self.client.get(reverse("plugins:nautobot_workflow_engine:config")).content.decode()
        self.assertIn("Show the Debug Log to everyone who can see a run", page)
