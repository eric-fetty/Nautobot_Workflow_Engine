"""Issues & Feedback Phase 2 PR 7: structured log lines, log_index, debug_log_default_level, and runs/<id>/log/ API."""

from datetime import datetime
from datetime import timezone as dt_timezone
from types import SimpleNamespace
from unittest.mock import patch

from constance import config as constance_config
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from nautobot.users.models import ObjectPermission
from rest_framework.test import APIClient

from nautobot_workflow_engine import auto_report, executors, issue_evidence, owners, run_log
from nautobot_workflow_engine.datasources import save_workflow_definition
from nautobot_workflow_engine.forms import WorkflowEngineSettingsForm
from nautobot_workflow_engine.models import WorkflowRun
from nautobot_workflow_engine.settings_helpers import APP_NAME, DEFAULTS, constance_key, get_setting

User = get_user_model()
_SEQ = 0

DEFINITION = {
    "key": "structured-log-wf",
    "name": "Structured Log Workflow",
    "description": "",
    "category": "Networking",
    "inputs": [
        {"key": "site", "label": "Site", "type": "string"},
        {"key": "api_token", "label": "API Token", "type": "string"},
    ],
    "actions": [{"type": "awx", "name": "step_one", "label": "Step one", "template_id": 3}],
}


def grant_run_perm(user, actions):
    global _SEQ  # pylint: disable=global-statement
    _SEQ += 1
    perm = ObjectPermission.objects.create(name=f"structured-log-perm-{_SEQ}", actions=actions, enabled=True)
    perm.object_types.add(ContentType.objects.get_for_model(WorkflowRun))
    perm.users.add(user)
    return perm


class StructuredFormatTestCase(SimpleTestCase):
    """Structured prefix formatting, multiline line ranges, index cap, and prefix stripping."""

    def test_structured_prefix_and_exact_multiline_line_ranges(self):
        ts = datetime(2026, 12, 17, 18, 30, 0, tzinfo=dt_timezone.utc)
        run = SimpleNamespace(pk="run-123", log="", user_log="", log_index=[])
        run_log.append_log(
            run, "Starting action 'backup'", tidy=True, level="INFO", phase="main", step="backup", timestamp=ts
        )
        run_log.append_log(
            run,
            "Action 'backup' failed: boom\nTraceback (most recent call last):\n  File \"x.py\", line 1\nValueError: bad token=secret123\n",
            level="ERROR",
            phase="main",
            step="backup",
            timestamp=ts,
        )
        lines = run.log.splitlines()
        self.assertEqual(len(lines), 5)
        self.assertEqual(lines[0], "2026-12-17T18:30:00Z INFO [main/backup] run=run-123 | Starting action 'backup'")
        self.assertTrue(
            lines[1].startswith("2026-12-17T18:30:00Z ERROR [main/backup] run=run-123 | Action 'backup' failed: boom")
        )
        self.assertEqual(lines[2], "Traceback (most recent call last):")
        self.assertEqual(lines[4], "ValueError: bad token=[REDACTED]")
        self.assertEqual(len(run.log_index), 2)
        self.assertEqual(
            run.log_index[0],
            {
                "time": "2026-12-17T18:30:00Z",
                "level": "INFO",
                "phase": "main",
                "step": "backup",
                "run": "run-123",
                "start_line": 1,
                "end_line": 1,
            },
        )
        self.assertEqual(run.log_index[1]["start_line"], 2)
        self.assertEqual(run.log_index[1]["end_line"], 5)
        self.assertEqual(run.log_index[1]["level"], "ERROR")
        self.assertEqual(run_log.strip_log_prefix(lines[0]), "Starting action 'backup'")
        self.assertEqual(run_log.strip_log_prefix("plain legacy line"), "plain legacy line")

    def test_log_index_is_bounded_safely(self):
        run = SimpleNamespace(pk="run-cap", log="", user_log="", log_index=[])
        with patch.object(run_log, "MAX_LOG_INDEX_ENTRIES", 5):
            for i in range(8):
                run_log.append_log(run, f"entry {i}", tidy=True, level="INFO", phase="main", step=f"s{i}")
        self.assertEqual(len(run.log_index), 5)
        self.assertEqual([e["step"] for e in run.log_index], ["s3", "s4", "s5", "s6", "s7"])


class LogIndexExcerptTestCase(SimpleTestCase):
    """issue_evidence.log_range and auto_report use log_index when populated and stay legacy-compatible."""

    def test_log_range_uses_log_index_for_exact_failing_step(self):
        run = SimpleNamespace(pk="r1", log="", user_log="", log_index=[])
        run_log.append_log(run, "[main] Executing 2 action(s)", tidy=True, level="INFO", phase="main")
        run_log.append_log(run, "[main] Starting action 'prep' (nautobot)", level="INFO", phase="main", step="prep")
        run_log.append_log(run, "Executed prep.run()", level="INFO", phase="main", step="prep")
        run_log.append_log(run, "[main] Starting action 'deploy' (nautobot)", level="INFO", phase="main", step="deploy")
        run_log.append_log(
            run,
            "[main] Action 'deploy' failed: timeout\nTraceback (most recent call last):\nTimeoutError: timed out",
            level="ERROR",
            phase="main",
            step="deploy",
        )
        found = issue_evidence.log_range(run.log, 200, phase="main", step="deploy", log_index=run.log_index)
        self.assertEqual(found, (4, 7))
        # Respects issues_log_excerpt_lines cap by keeping the end of the failing block.
        capped = issue_evidence.log_range(run.log, 2, phase="main", step="deploy", log_index=run.log_index)
        self.assertEqual(capped, (6, 7))
        # Error type extraction still reads the traceback last line cleanly.
        self.assertEqual(issue_evidence.error_type_from_log(run.log, *found), "TimeoutError")

    def test_log_range_and_auto_report_work_for_run_level_error_with_structured_prefix(self):
        run = SimpleNamespace(
            pk="r2",
            log="",
            user_log="",
            log_index=[],
            phase_results={},
            status="failed",
            workflow=SimpleNamespace(name="Demo"),
        )
        run_log.append_log(run, "Preparing run", tidy=True, level="INFO")
        run_log.append_log(
            run,
            "ERROR: Repository unreachable\nTraceback (most recent call last):\nRuntimeError: offline",
            level="ERROR",
        )
        found = issue_evidence.log_range(run.log, 200, log_index=run.log_index)
        self.assertEqual(found, (2, 4))
        phase, step, err_type, msg = auto_report.failure_facts(run)
        self.assertEqual((phase, step, err_type, msg), ("", "", "RuntimeError", "Repository unreachable"))

    def test_legacy_unindexed_run_falls_back_cleanly(self):
        legacy = "[main] Starting action 'a' (nautobot)\n[main] Action 'a' failed: boom\nValueError: bad"
        self.assertEqual(issue_evidence.log_range(legacy, 200, phase="main", step="a", log_index=[]), (1, 3))


class DebugLogDefaultLevelTestCase(TestCase):
    """debug_log_default_level setting (normal vs verbose), file locking, and executor verbosity."""

    def setUp(self):
        self.admin = User.objects.create_user(username="dl-admin", password="x", is_superuser=True, is_staff=True)
        self.workflow = save_workflow_definition(dict(DEFINITION), source_repo=None)

    def tearDown(self):
        setattr(constance_config, constance_key(run_log.DEFAULT_LEVEL_SETTING), DEFAULTS[run_log.DEFAULT_LEVEL_SETTING])
        super().tearDown()

    def test_default_is_normal_and_configurable_on_settings_page(self):
        self.assertEqual(DEFAULTS["debug_log_default_level"], "normal")
        self.assertEqual(run_log.debug_log_default_level(), "normal")
        self.assertFalse(run_log.is_verbose_debug_log())
        self.client.force_login(self.admin)
        url = reverse("plugins:nautobot_workflow_engine:config")
        data = WorkflowEngineSettingsForm.initial_from_settings()
        data["show_disabled"] = "on" if data["show_disabled"] else ""
        data["debug_log_default_level"] = "verbose"
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(get_setting("debug_log_default_level"), "verbose")
        self.assertTrue(run_log.is_verbose_debug_log())

    def test_nautobot_config_locks_debug_log_default_level(self):
        with override_settings(PLUGINS_CONFIG={APP_NAME: {"debug_log_default_level": "verbose"}}):
            self.assertEqual(run_log.debug_log_default_level(), "verbose")
            form = WorkflowEngineSettingsForm()
            self.assertIn("debug_log_default_level", form.file_locked_keys)
            self.assertTrue(form.fields["debug_log_default_level"].disabled)

    def _run_phase_with_level(self, *, level="normal", per_run_verbose=False):
        setattr(constance_config, constance_key(run_log.DEFAULT_LEVEL_SETTING), level)
        run = WorkflowRun.objects.create(
            workflow=self.workflow,
            requested_by=self.admin,
            inputs={"site": "DAL1", "api_token": "tok_secret_999"},
            status="running",
        )
        if per_run_verbose:
            run._verbose_debug_log = True  # pylint: disable=protected-access
        with patch.object(executors, "_run_action_with_context") as mock_action:
            mock_action.return_value = {"status": "success", "return_value": {"rows": 7, "password": "hunter2"}}
            executors._run_workflow_body(run)  # pylint: disable=protected-access
        run.refresh_from_db()
        return run

    def test_normal_omits_inputs_and_step_results_while_verbose_includes_them_redacted(self):
        normal_run = self._run_phase_with_level(level="normal")
        self.assertNotIn("Verbose inputs context", normal_run.log)
        self.assertNotIn("results:", normal_run.log)
        self.assertGreater(len(normal_run.log_index), 0)

        verbose_run = self._run_phase_with_level(level="verbose")
        self.assertIn("Verbose inputs context", verbose_run.log)
        self.assertIn("results:", verbose_run.log)
        self.assertIn("DAL1", verbose_run.log)
        self.assertNotIn("tok_secret_999", verbose_run.log)
        self.assertNotIn("hunter2", verbose_run.log)
        self.assertTrue(any(e["level"] == "DEBUG" for e in verbose_run.log_index))

        override_run = self._run_phase_with_level(level="normal", per_run_verbose=True)
        self.assertIn("Verbose inputs context", override_run.log)
        self.assertIn("results:", override_run.log)


class RunLogApiTestCase(TestCase):
    """GET /api/plugins/workflow-engine/runs/<id>/log/?step=&level=&from=&to=."""

    @classmethod
    def setUpTestData(cls):
        cls.workflow = save_workflow_definition(dict(DEFINITION), source_repo=None)
        cls.admin = User.objects.create_user(username="api-admin", is_superuser=True)
        cls.no_perm = User.objects.create_user(username="api-noperm")
        cls.viewer = User.objects.create_user(username="api-viewer")
        grant_run_perm(cls.viewer, ["view"])
        cls.debug_viewer = User.objects.create_user(username="api-debug")
        grant_run_perm(cls.debug_viewer, ["view", "view_debug_log"])
        cls.owner = User.objects.create_user(username="api-owner")
        grant_run_perm(cls.owner, ["view"])
        owners.set_owners(cls.workflow, [("user", cls.owner, "owner")])

    def setUp(self):
        self.client_api = APIClient()
        self.run = WorkflowRun.objects.create(
            workflow=self.workflow,
            requested_by=self.admin,
            inputs={"site": "DAL1"},
            status="failed",
        )
        ts = datetime(2026, 12, 17, 18, 30, 0, tzinfo=dt_timezone.utc)
        run_log.append_log(
            self.run, "[main] Executing 2 action(s)", tidy=True, level="INFO", phase="main", timestamp=ts
        )
        run_log.append_log(
            self.run, "[main] Starting action 'prep'", level="INFO", phase="main", step="prep", timestamp=ts
        )
        run_log.append_log(
            self.run, "Verbose detail token=sec1", level="DEBUG", phase="main", step="prep", timestamp=ts
        )
        run_log.append_log(
            self.run,
            "[main] Action 'deploy' failed: bad\nTraceback:\nValueError: nope",
            level="ERROR",
            phase="main",
            step="deploy",
            timestamp=ts,
        )
        self.run.save(update_fields=["log", "log_index"])
        self.url = reverse("plugins-api:nautobot_workflow_engine-api:workflowrun-log", kwargs={"pk": self.run.pk})

    def tearDown(self):
        setattr(
            constance_config, constance_key(run_log.VISIBLE_TO_ALL_SETTING), DEFAULTS[run_log.VISIBLE_TO_ALL_SETTING]
        )
        super().tearDown()

    def test_permissions(self):
        # Unauthenticated
        self.assertIn(self.client_api.get(self.url).status_code, (401, 403))
        # No view_workflowrun -> 404
        self.client_api.force_authenticate(self.no_perm)
        self.assertEqual(self.client_api.get(self.url).status_code, 404)
        # view_workflowrun only -> 403 while debug_log_visible_to_all is False
        self.client_api.force_authenticate(self.viewer)
        self.assertEqual(self.client_api.get(self.url).status_code, 403)
        # Workflow owner with view_workflowrun -> 200
        self.client_api.force_authenticate(self.owner)
        self.assertEqual(self.client_api.get(self.url).status_code, 200)
        # view_debug_log -> 200
        self.client_api.force_authenticate(self.debug_viewer)
        self.assertEqual(self.client_api.get(self.url).status_code, 200)
        # debug_log_visible_to_all=True lets viewer read it -> 200
        setattr(constance_config, constance_key(run_log.VISIBLE_TO_ALL_SETTING), True)
        self.client_api.force_authenticate(self.viewer)
        self.assertEqual(self.client_api.get(self.url).status_code, 200)

    def test_filtering_by_step_level_and_line_range(self):
        self.client_api.force_authenticate(self.debug_viewer)
        res = self.client_api.get(self.url)
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertTrue(body["indexed"])
        self.assertEqual(body["total_lines"], 6)
        self.assertEqual(len(body["entries"]), 4)
        self.assertNotIn("sec1", body["text"])

        # Filter by step
        res_step = self.client_api.get(f"{self.url}?step=prep").json()
        self.assertEqual(len(res_step["entries"]), 2)
        self.assertTrue(all(e["step"] == "prep" for e in res_step["entries"]))

        # Filter by level (case-insensitive)
        res_err = self.client_api.get(f"{self.url}?level=error").json()
        self.assertEqual(len(res_err["entries"]), 1)
        self.assertEqual(res_err["entries"][0]["step"], "deploy")
        self.assertEqual(res_err["entries"][0]["start_line"], 4)
        self.assertEqual(res_err["entries"][0]["end_line"], 6)
        self.assertEqual([row["line"] for row in res_err["lines"]], [4, 5, 6])

        # Filter by line range
        res_range = self.client_api.get(f"{self.url}?from=2&to=5").json()
        self.assertEqual([row["line"] for row in res_range["lines"]], [2, 3, 4, 5])
        self.assertEqual(res_range["from_line"], 2)
        self.assertEqual(res_range["to_line"], 5)

    def test_validation_errors(self):
        self.client_api.force_authenticate(self.debug_viewer)
        r1 = self.client_api.get(f"{self.url}?level=BOGUS")
        self.assertEqual(r1.status_code, 400)
        self.assertIn("level", r1.json())
        r2 = self.client_api.get(f"{self.url}?from=0")
        self.assertEqual(r2.status_code, 400)
        self.assertIn("from", r2.json())
        r3 = self.client_api.get(f"{self.url}?to=abc")
        self.assertEqual(r3.status_code, 400)
        self.assertIn("to", r3.json())
        r4 = self.client_api.get(f"{self.url}?from=5&to=2")
        self.assertEqual(r4.status_code, 400)
        self.assertIn("to", r4.json())

    def test_legacy_unindexed_run_slicing_and_redaction(self):
        legacy = WorkflowRun.objects.create(
            workflow=self.workflow,
            requested_by=self.admin,
            inputs={"site": "DAL1"},
            status="failed",
            log="line 1\nline 2 password=hunter2\nline 3",
            log_index=[],
        )
        url = reverse("plugins-api:nautobot_workflow_engine-api:workflowrun-log", kwargs={"pk": legacy.pk})
        self.client_api.force_authenticate(self.debug_viewer)
        res = self.client_api.get(f"{url}?from=2&to=3")
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertFalse(body["indexed"])
        self.assertEqual(body["entries"], [])
        self.assertEqual(body["total_lines"], 3)
        self.assertEqual(
            body["lines"], [{"line": 2, "text": "line 2 password=[REDACTED]"}, {"line": 3, "text": "line 3"}]
        )
        self.assertNotIn("hunter2", body["text"])
