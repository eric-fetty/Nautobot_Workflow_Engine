"""A run's page: the Steps panel, the folded Debug Log, and the progress data that keeps them live."""

import re
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from nautobot.extras.models import GitRepository

from nautobot_workflow_engine import executors
from nautobot_workflow_engine.datasources import save_workflow_definition
from nautobot_workflow_engine.models import WorkflowHelper, WorkflowRun
from nautobot_workflow_engine.run_steps import OUTPUT_LIMIT, run_step_panel

User = get_user_model()


def _definition():
    return {
        "key": "run-page",
        "name": "Run page",
        "description": "Back up, then change.",
        "category": "Lab",
        "approval_required": False,
        "inputs": [{"key": "ticket", "label": "Change ticket", "type": "string"}],
        "pre_actions": [
            {"type": "nautobot", "name": "check", "label": "Check it answers", "script": "scripts/check.py"}
        ],
        "actions": [
            {"type": "nautobot", "name": "backup", "label": "Back up the config", "script": "scripts/backup.py"},
            {"type": "awx", "name": "reload", "label": "Reload the switch", "template_id": 7, "when": "{{ false }}"},
            {"type": "nautobot", "name": "verify", "label": "Verify the version", "script": "scripts/verify.py"},
        ],
        "post_actions": [
            {"type": "nautobot", "name": "notify", "label": "Tell the NOC", "script": "scripts/notify.py"}
        ],
    }


def ok(value=None):
    return {"status": "success", "return_value": value}


class RunPageTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        repo = GitRepository.objects.create(name="Run page repo", remote_url="https://example.com/run-page.git")
        definition = _definition()
        for key in ("pre_actions", "actions", "post_actions"):
            for action in definition[key]:
                if action.get("script"):
                    WorkflowHelper.objects.create(
                        source_repo=repo, file_path=action["script"], content="def run(**kwargs):\n    return kwargs\n"
                    )
        cls.workflow = save_workflow_definition(definition, source_repo=repo)
        cls.admin = User.objects.create(username="run-page-admin", is_superuser=True)

    def setUp(self):
        self.client.force_login(self.admin)

    def _run(self, status="success", phases=None, **fields):
        return WorkflowRun.objects.create(
            workflow=self.workflow,
            requested_by=self.admin,
            status=status,
            inputs={"ticket": "CHG1"},
            phase_results=phases or {},
            **fields,
        )

    def _page(self, run):
        response = self.client.get(reverse("plugins:nautobot_workflow_engine:workflow_run", kwargs={"pk": run.pk}))
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def _progress(self, run):
        response = self.client.get(
            reverse("plugins:nautobot_workflow_engine:workflow_run_progress", kwargs={"pk": run.pk})
        )
        self.assertEqual(response.status_code, 200)
        return response.json()

    def _states(self, run):
        panel = run_step_panel(run)
        return {step["name"]: step["state"] for phase in panel["phases"] for step in phase["steps"]}


class StepStatesTestCase(RunPageTestCase):
    """Each step is pending, running, skipped, succeeded, failed or never ran."""

    def test_a_finished_run_shows_what_each_step_did(self):
        run = self._run(
            phases={
                "pre": {"executed": True, "any_failed": False, "results": {"check": ok({"reachable": True})}},
                "main": {
                    "executed": True,
                    "any_failed": True,
                    "results": {
                        "backup": ok("Saved 12 lines"),
                        "reload": {"status": "skipped", "return_value": None},
                        "verify": {"status": "failed", "return_value": None, "error": "Version is 17.9"},
                    },
                },
                "post": {"executed": True, "any_failed": False, "results": {"notify": ok()}},
            },
            status="failed",
        )
        self.assertEqual(
            self._states(run),
            {
                "check": "succeeded",
                "backup": "succeeded",
                "reload": "skipped",
                "verify": "failed",
                "notify": "succeeded",
            },
        )
        panel = run_step_panel(run)
        self.assertEqual([phase["label"] for phase in panel["phases"]], ["Before", "Main", "After"])
        self.assertEqual(panel["summary"], "5 of 5 steps finished · 1 failed · 1 skipped")

    def test_labels_come_from_the_builder_and_steps_keep_their_order(self):
        panel = run_step_panel(self._run())
        main = next(phase for phase in panel["phases"] if phase["key"] == "main")
        self.assertEqual(
            [step["label"] for step in main["steps"]], ["Back up the config", "Reload the switch", "Verify the version"]
        )
        self.assertEqual(
            [step["what"] for step in main["steps"]], ["Script backup.py", "AWX template 7", "Script verify.py"]
        )

    def test_the_step_that_is_going_is_running_and_the_rest_wait(self):
        run = self._run(
            "running",
            {
                "pre": {"executed": True, "any_failed": False, "results": {"check": ok()}},
                "main": {"executed": False, "any_failed": False, "results": {"backup": ok()}, "current": "reload"},
            },
        )
        self.assertEqual(
            self._states(run),
            {
                "check": "succeeded",
                "backup": "succeeded",
                "reload": "running",
                "verify": "pending",
                "notify": "pending",
            },
        )

    def test_a_scheduled_run_has_its_before_steps_done_and_the_rest_pending(self):
        run = self._run("scheduled", {"pre": {"executed": True, "any_failed": False, "results": {"check": ok()}}})
        self.assertEqual(
            self._states(run),
            {"check": "succeeded", "backup": "pending", "reload": "pending", "verify": "pending", "notify": "pending"},
        )

    def test_a_running_run_without_a_current_step_shows_no_running_step(self):
        # Runs from before step progress was saved only have results once a phase ends.
        run = self._run("running", {"pre": {"executed": True, "any_failed": False, "results": {"check": ok()}}})
        self.assertNotIn("running", self._states(run).values())

    def test_steps_after_a_failed_before_step_never_ran(self):
        run = self._run(
            "failed",
            {
                "pre": {
                    "executed": True,
                    "any_failed": True,
                    "results": {"check": {"status": "failed", "error": "down"}},
                }
            },
        )
        states = self._states(run)
        self.assertEqual(states["check"], "failed")
        self.assertEqual({states[name] for name in ("backup", "reload", "verify", "notify")}, {"not_run"})
        verify = next(s for p in run_step_panel(run)["phases"] for s in p["steps"] if s["name"] == "verify")
        self.assertEqual(verify["reason"], "A Before step failed, so the run stopped")

    def test_canceled_and_blocked_runs_say_why_nothing_ran(self):
        canceled = next(s for p in run_step_panel(self._run("canceled"))["phases"] for s in p["steps"])
        self.assertEqual(canceled["state"], "not_run")
        self.assertEqual(canceled["reason"], "The run was canceled before it started")
        blocked = next(s for p in run_step_panel(self._run("blocked"))["phases"] for s in p["steps"])
        self.assertEqual(blocked["reason"], "Blocked by the change freeze")

    def test_a_result_for_a_step_the_workflow_no_longer_has_is_kept(self):
        run = self._run(
            "success", {"main": {"executed": True, "any_failed": False, "results": {"old_step": ok("done long ago")}}}
        )
        main = next(phase for phase in run_step_panel(run)["phases"] if phase["key"] == "main")
        self.assertEqual(main["steps"][-1]["name"], "old_step")
        self.assertEqual(main["steps"][-1]["state"], "succeeded")

    def test_short_results_show_inline_and_long_ones_fold_away(self):
        run = self._run(
            "success",
            {
                "main": {
                    "executed": True,
                    "any_failed": False,
                    "results": {
                        "backup": ok("Saved 12 lines"),
                        "verify": ok({"version": "17.12.4", "uptime": "2 min"}),
                    },
                }
            },
        )
        steps = {s["name"]: s for p in run_step_panel(run)["phases"] for s in p["steps"]}
        self.assertTrue(steps["backup"]["output_inline"])
        self.assertFalse(steps["verify"]["output_inline"])
        self.assertIn('"version": "17.12.4"', steps["verify"]["output"])

    def test_a_huge_result_is_cut_and_says_so(self):
        run = self._run(
            "success",
            {"main": {"executed": True, "any_failed": False, "results": {"backup": ok("x" * (OUTPUT_LIMIT + 50))}}},
        )
        backup = next(s for p in run_step_panel(run)["phases"] for s in p["steps"] if s["name"] == "backup")
        self.assertEqual(len(backup["output"]), OUTPUT_LIMIT)
        self.assertTrue(backup["output_cut"])

    def test_missing_or_odd_phase_results_do_not_break_the_page(self):
        for stored in ({}, {"pre": None, "main": {"results": None}}, {"main": {"results": {"backup": "odd"}}}):
            run = self._run("success", stored)
            self.assertIn("Steps", self._page(run))


class RunPageMarkupTestCase(RunPageTestCase):
    def test_the_page_has_a_header_a_steps_panel_and_the_inputs(self):
        run = self._run(
            "failed",
            {
                "pre": {"executed": True, "any_failed": False, "results": {"check": ok()}},
                "main": {
                    "executed": True,
                    "any_failed": True,
                    "results": {"backup": {"status": "failed", "return_value": None, "error": "Disk full on flash:"}},
                },
            },
        )
        content = self._page(run)
        self.assertIn("<h1>", content)
        self.assertIn("Run page", content)
        self.assertIn('id="run-status-badge-container"', content)
        for heading in ("Steps", "Workflow Inputs", "User Log", "Debug Log"):
            self.assertIn(heading, content)
        # The panel names each step and shows the failure in place.
        self.assertIn("Back up the config", content)
        self.assertRegex(content, r'<pre class="nwe-step-error" role="alert">Disk full on flash:</pre>')
        self.assertRegex(content, r'data-state="failed"')
        self.assertRegex(content, r'data-state="not_run"')

    def test_the_page_keeps_the_ids_the_live_updates_use(self):
        content = self._page(self._run("running"))
        for element_id in (
            "live-progress-bar",
            "live-progress-text",
            "run-status-badge-container",
            "post-action-warning",
            "run-execution-duration",
            "run-user-log",
            "run-debug-log",
            "nwe-run-steps",
        ):
            self.assertIn(f'id="{element_id}"', content)

    def test_the_debug_log_is_folded_away_until_opened(self):
        content = self._page(self._run(log="line one\nline two"))
        toggle = re.search(r'<button type="button" class="nwe-run-toggle collapsed"[^>]*>', content)
        self.assertIsNotNone(toggle)
        self.assertIn('aria-expanded="false"', toggle.group(0))
        self.assertIn('data-bs-target="#run-debug-collapse"', toggle.group(0))
        self.assertRegex(content, r'<div id="run-debug-collapse" class="collapse">')
        self.assertNotRegex(content, r'id="run-debug-collapse" class="collapse show"')
        # Still on the page so it can be copied, and it counts its lines.
        self.assertRegex(content, r'<pre id="run-debug-log"[^>]*>line one\nline two</pre>')
        self.assertIn("2 lines", content)

    def test_the_user_log_stays_open(self):
        content = self._page(self._run(user_log="Backed up leaf-01"))
        self.assertRegex(content, r'<pre id="run-user-log"[^>]*>Backed up leaf-01</pre>')
        self.assertNotIn("run-user-collapse", content)

    def test_run_again_and_cancel_are_in_the_header(self):
        content = self._page(self._run("scheduled"))
        self.assertIn("Run Again", content)
        self.assertIn("Cancel Run", content)
        self.assertNotIn("Cancel Run", self._page(self._run("success")))

    def test_step_text_is_escaped(self):
        run = self._run(
            "failed",
            {
                "main": {
                    "executed": True,
                    "any_failed": True,
                    "results": {"backup": {"status": "failed", "error": "<script>alert(1)</script>"}},
                }
            },
        )
        content = self._page(run)
        self.assertNotIn("<script>alert(1)</script>", content)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", content)


class RunProgressTestCase(RunPageTestCase):
    def test_progress_carries_the_steps_panel(self):
        run = self._run(
            "running",
            {
                "pre": {"executed": True, "any_failed": False, "results": {"check": ok()}},
                "main": {"executed": False, "any_failed": False, "results": {}, "current": "backup"},
            },
        )
        payload = self._progress(run)
        self.assertIn('data-state="running"', payload["steps_html"])
        self.assertIn("Back up the config", payload["steps_html"])
        self.assertIn("1 of 5 steps finished", payload["steps_html"])
        self.assertIn("1/5 steps finished", payload["progress_text"])

    def test_progress_follows_the_run_as_steps_finish(self):
        run = self._run(
            "running",
            {"main": {"executed": False, "any_failed": False, "results": {}, "current": "backup"}},
        )
        self.assertIn('data-step-key="main:backup"', self._progress(run)["steps_html"])
        run.phase_results = {
            "main": {"executed": False, "any_failed": False, "results": {"backup": ok("done")}, "current": "reload"}
        }
        run.save()
        html = self._progress(run)["steps_html"]
        self.assertRegex(html, r'data-step-key="main:backup" data-state="succeeded"')
        self.assertRegex(html, r'data-step-key="main:reload" data-state="running"')

    def test_a_finished_run_is_terminal_and_blocked_counts(self):
        self.assertTrue(self._progress(self._run("success"))["is_terminal"])
        self.assertTrue(self._progress(self._run("blocked"))["is_terminal"])
        self.assertFalse(self._progress(self._run("running"))["is_terminal"])

    def test_the_progress_endpoint_still_hides_runs_the_user_cannot_see(self):
        run = self._run()
        outsider = User.objects.create(username="run-page-outsider")
        self.client.force_login(outsider)
        response = self.client.get(
            reverse("plugins:nautobot_workflow_engine:workflow_run_progress", kwargs={"pk": run.pk})
        )
        self.assertEqual(response.status_code, 404)


class _Actions(list):
    def order_by(self, *fields):
        return _Actions(sorted(self, key=lambda item: item.order))

    def count(self):
        return len(self)


class _Manager:
    def __init__(self, actions):
        self.actions = actions

    def filter(self, **kwargs):
        return _Actions([action for action in self.actions if action.phase == kwargs.get("phase")])


class _Run:
    """Stands in for a WorkflowRun and keeps a copy of what was saved each time."""

    def __init__(self, actions, phase_results=None):
        self.pk = "fake"
        self.workflow = SimpleNamespace(source_repo=None, actions=_Manager(actions))
        self.log = ""
        self.phase_results = phase_results if phase_results is not None else {}
        self.saved = []

    def save(self, update_fields=None):
        import copy

        self.saved.append((tuple(update_fields or ()), copy.deepcopy(self.phase_results)))


def _action(name, order, when="", phase="main"):
    return SimpleNamespace(id=order, name=name, phase=phase, order=order, when=when, action_type="nautobot")


class ExecutorSavesStepProgressTestCase(TestCase):
    """The executor saves each step as it starts and finishes, so the page can follow along."""

    def _execute(self, run, actions_outcomes, phase="main", fail_fast=False):
        def fake(action, _ctx, _run):
            outcome = actions_outcomes[action.name]
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        ctx = {"inputs": {}, "results": {}}
        with patch.object(executors, "_run_action_with_context", side_effect=fake):
            return executors._execute_phase_actions(run, ctx, phase=phase, fail_fast=fail_fast)

    def _snapshots(self, run, phase="main"):
        return [saved[phase] for fields, saved in run.saved if "phase_results" in fields and phase in saved]

    def test_each_step_is_saved_as_running_and_then_as_finished(self):
        run = _Run([_action("one", 0), _action("two", 1)])
        self._execute(run, {"one": ok("a"), "two": ok("b")})
        shots = self._snapshots(run)
        self.assertEqual(
            [(s["current"], sorted(s["results"])) for s in shots],
            [
                ("one", []),
                (None, ["one"]),
                ("two", ["one"]),
                (None, ["one", "two"]),
            ],
        )
        self.assertTrue(all(shot["executed"] is False for shot in shots))

    def test_a_skipped_step_is_saved_without_being_marked_running(self):
        run = _Run([_action("one", 0, when="{{ false }}"), _action("two", 1)])
        self._execute(run, {"two": ok()})
        shots = self._snapshots(run)
        self.assertEqual(shots[0]["results"]["one"]["status"], "skipped")
        self.assertIsNone(shots[0]["current"])

    def test_a_failed_step_is_saved_with_its_error(self):
        run = _Run([_action("one", 0), _action("two", 1)])
        self._execute(run, {"one": RuntimeError("boom"), "two": ok()})
        last = self._snapshots(run)[-1]
        self.assertTrue(last["any_failed"])
        self.assertEqual(last["results"]["one"]["error"], "boom")

    def test_progress_never_marks_a_phase_executed(self):
        # Scheduled runs treat executed=True on "pre" as "already done at booking". Only a finished phase may set it.
        run = _Run([_action("check", 0, phase="pre")], {"pre": {"executed": False}})
        self._execute(run, {"check": ok()}, phase="pre", fail_fast=True)
        self.assertTrue(all(shot["executed"] is False for shot in self._snapshots(run, "pre")))

    def test_a_save_that_fails_does_not_stop_the_run(self):
        run = _Run([_action("one", 0), _action("two", 1)])

        save = run.save

        def broken(update_fields=None):
            if update_fields == ["phase_results"]:
                raise RuntimeError("database went away")
            return save(update_fields)

        run.save = broken
        summary = self._execute(run, {"one": ok(), "two": ok()})
        self.assertFalse(summary["any_failed"])
        self.assertEqual(sorted(summary["results"]), ["one", "two"])

    def test_the_summary_the_executor_returns_is_unchanged(self):
        run = _Run([_action("one", 0)])
        summary = self._execute(run, {"one": ok("a")})
        self.assertEqual(summary, {"any_failed": False, "results": {"one": ok("a")}})
