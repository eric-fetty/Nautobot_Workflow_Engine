"""Issues & Feedback PR 2: the "Code used" record of each run (commit, repository files, AWX jobs)."""

import hashlib
import tempfile
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from nautobot_workflow_engine import code_used, executors, models, redaction
from nautobot_workflow_engine.models import WorkflowRun
from nautobot_workflow_engine.tests.test_repo_filters import _fake_model
from nautobot_workflow_engine.tests.test_run_log import User, _RunsMixin, set_visible_to_all

REPO_ID = "7b0f1c9e-0000-4000-8000-000000000001"
COMMIT = "0123456789abcdef0123456789abcdef01234567"


def fake_run(**extra):
    return SimpleNamespace(log="", user_log="", code_used=None, pk="run-1", workflow_id=None, **extra)


def sample_record(**extra):
    """A finished record as the executor would have left it."""
    run = fake_run()
    run.code_used = {
        "version": code_used.VERSION,
        "repository": {"id": REPO_ID, "name": "PR2 demo scripts", "commit": COMMIT, "branch": "main"},
        "files": [],
        "awx_jobs": [],
        "total_bytes": 0,
        "truncated": False,
    }
    code_used.record_file(run, "scripts/backup.py", "script", "API_TOKEN = 'abc123secret'\nprint('hi')\n", "backup")
    code_used.record_file(run, "scripts/lib/util.py", "helper", "def fmt(x):\n    return x\n", "backup")
    run.code_used.update(extra)
    return run.code_used


class RecordingTestCase(SimpleTestCase):
    """Files are kept once, with a hash of the original and a copy within the caps."""

    def test_a_file_keeps_path_hash_size_and_a_full_copy(self):
        run = fake_run()
        code_used.record_file(run, "/scripts/a.py", "script", "print('é')\n", "step one")
        entry = run.code_used["files"][0]
        self.assertEqual(entry["path"], "scripts/a.py")
        self.assertEqual(entry["sha256"], hashlib.sha256("print('é')\n".encode()).hexdigest())
        self.assertEqual(entry["content"], "print('é')\n")
        self.assertEqual(entry["size"], len("print('é')\n".encode()))
        self.assertEqual(entry["used_by"], ["step one"])
        self.assertFalse(entry["truncated"])

    def test_the_same_file_twice_is_one_entry_with_both_steps(self):
        run = fake_run()
        code_used.record_file(run, "scripts/a.py", "script", "x = 1\n", "one")
        code_used.record_file(run, "scripts/a.py", "script", "x = 1\n", "two")
        self.assertEqual(len(run.code_used["files"]), 1)
        self.assertEqual(run.code_used["files"][0]["used_by"], ["one", "two"])

    def test_a_changed_file_is_recorded_again(self):
        run = fake_run()
        code_used.record_file(run, "scripts/a.py", "script", "x = 1\n")
        code_used.record_file(run, "scripts/a.py", "script", "x = 2\n")
        self.assertEqual(len(run.code_used["files"]), 2)

    def test_a_big_file_is_cut_but_hashed_whole(self):
        run = fake_run()
        text = "a" * (code_used.MAX_FILE_BYTES + 500)
        code_used.record_file(run, "scripts/big.py", "script", text)
        entry = run.code_used["files"][0]
        self.assertTrue(entry["truncated"])
        self.assertEqual(len(entry["content"]), code_used.MAX_FILE_BYTES)
        self.assertEqual(entry["size"], len(text))
        self.assertEqual(entry["sha256"], hashlib.sha256(text.encode()).hexdigest())
        self.assertTrue(run.code_used["truncated"])

    def test_the_run_total_is_capped_and_later_copies_are_left_out(self):
        run = fake_run()
        chunk = "b" * code_used.MAX_FILE_BYTES
        for number in range(12):
            code_used.record_file(run, f"scripts/f{number}.py", "helper", chunk + str(number))
        entries = run.code_used["files"]
        self.assertLessEqual(run.code_used["total_bytes"], code_used.MAX_RUN_BYTES)
        self.assertTrue(run.code_used["truncated"])
        left_out = [entry for entry in entries if entry["omitted"]]
        self.assertTrue(left_out)
        self.assertIsNone(left_out[0]["content"])
        self.assertEqual(len(left_out[0]["sha256"]), 64)

    def test_the_file_count_is_capped(self):
        run = fake_run()
        for number in range(code_used.MAX_FILES + 5):
            code_used.record_file(run, f"scripts/f{number}.py", "helper", f"x = {number}\n")
        entries = run.code_used["files"]
        self.assertEqual(len(entries), code_used.MAX_FILES + 5)
        self.assertEqual(sum(1 for entry in entries if entry["omitted"]), 5)

    def test_recording_never_raises(self):
        run = SimpleNamespace()  # no code_used attribute, no workflow
        code_used.start(run)
        code_used.record_file(run, "scripts/a.py", "script", None)
        code_used.note_awx(run, None, 1, 2)

    def test_start_records_the_repository_and_the_commit(self):
        repo = SimpleNamespace(id=REPO_ID, name="Scripts", current_head=COMMIT, branch="main")
        run = fake_run()
        run.workflow_id, run.workflow = 1, SimpleNamespace(source_repo=repo)
        code_used.start(run)
        self.assertEqual(
            run.code_used["repository"], {"id": REPO_ID, "name": "Scripts", "commit": COMMIT, "branch": "main"}
        )

    def test_start_notes_an_unknown_commit_and_a_commit_that_moved(self):
        repo = SimpleNamespace(id=REPO_ID, name="Scripts", current_head="", branch="")
        run = fake_run()
        run.workflow_id, run.workflow = 1, SimpleNamespace(source_repo=repo)
        code_used.start(run)
        self.assertEqual(run.code_used["repository"]["commit"], "")
        repo.current_head = "a" * 40
        code_used.start(run)
        self.assertNotIn("earlier_commit", run.code_used["repository"])
        repo.current_head = "b" * 40
        code_used.start(run)
        self.assertEqual(run.code_used["repository"]["earlier_commit"], "a" * 40)

    def test_start_without_a_repository(self):
        run = fake_run()
        run.workflow_id, run.workflow = 1, SimpleNamespace(source_repo=None)
        code_used.start(run)
        self.assertIsNone(run.code_used["repository"])

    def test_the_awx_job_and_template_are_kept(self):
        run = fake_run()
        code_used.note_awx(
            run, SimpleNamespace(name="Back up", phase="main"), 77, 3, "https://awx.example/#/jobs/playbook/77"
        )
        self.assertEqual(
            run.code_used["awx_jobs"],
            [
                {
                    "step": "Back up",
                    "phase": "main",
                    "template_id": 3,
                    "job_id": 77,
                    "url": "https://awx.example/#/jobs/playbook/77",
                }
            ],
        )


class ViewAndRedactionTestCase(SimpleTestCase):
    """Copies are stored as loaded and hidden on the way out."""

    def test_an_old_run_has_no_record(self):
        self.assertIsNone(code_used.view(None, with_content=True))
        self.assertIsNone(code_used.view({}, with_content=True))

    def test_view_hides_literal_secrets_but_the_store_keeps_the_original(self):
        record = sample_record()
        self.assertIn("abc123secret", record["files"][0]["content"])
        shown = code_used.view(record, with_content=True)
        self.assertNotIn("abc123secret", str(shown))
        script = shown["files"][0]
        self.assertIn("API_TOKEN = '[REDACTED]'", script["content"])
        self.assertTrue(script["redacted"])
        self.assertFalse(shown["files"][1]["redacted"])
        self.assertEqual(script["sha256"], record["files"][0]["sha256"])

    def test_view_without_content_sends_no_code(self):
        shown = code_used.view(sample_record(), with_content=False)
        self.assertNotIn("content", shown["files"][0])
        self.assertTrue(shown["files"][0]["has_content"])
        self.assertEqual(shown["files"][0]["short_sha256"], shown["files"][0]["sha256"][:12])
        self.assertNotIn("abc123secret", str(shown))

    def test_code_redaction_leaves_ordinary_code_alone(self):
        text = (
            "# basic configuration for the backup\n"
            "token = get_token()\n"
            "password = os.environ['PASSWORD']\n"
            "if token == 'x':\n    pass\n"
            "headers = {'Authorization': f'Bearer {token}'}\n"
        )
        self.assertEqual(redaction.redact_code(text), text)

    def test_code_redaction_hides_literals_and_keys(self):
        text = (
            "password = 'hunter2'\n"
            'API_KEY: "k-123456"\n'
            "cfg = {'secret_value': 'shh-it-is'}\n"
            "url = 'https://admin:s3cret@10.0.0.1/api'\n"
            "bearer = 'Bearer abcdefghijklmnopqrstuvwxyz0123'\n"
            "-----BEGIN RSA PRIVATE KEY-----\nMIIabc\n-----END RSA PRIVATE KEY-----\n"
        )
        shown = redaction.redact_code(text)
        for leaked in ("hunter2", "k-123456", "shh-it-is", "s3cret", "abcdefghijklmnopqrstuvwxyz0123", "MIIabc"):
            self.assertNotIn(leaked, shown)
        self.assertIn("password = '[REDACTED]'", shown)


class ScriptStepRecordingTestCase(SimpleTestCase):
    """A script step records the script and the repository files it imported, and nothing else."""

    def run_step(self, files, script, name="backup"):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for relative, text in files.items():
                path = root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
            run = fake_run()
            run.save = lambda **kwargs: None
            action = SimpleNamespace(script_path=script, name=name)
            row = SimpleNamespace(content=files[script])
            with patch.object(executors, "_materialize_repo_package", return_value=str(root)), patch.object(
                executors, "_get_internal_manager"
            ) as manager:
                manager.return_value.get.return_value = row
                result = executors._run_nautobot_script(action, {}, run, SimpleNamespace(id=1))
        return result, run

    def test_script_and_imported_helper_are_recorded_and_unused_files_are_not(self):
        suffix = uuid.uuid4().hex[:8]
        files = {
            f"scripts/backup_{suffix}.py": (
                "import json\nfrom scripts.lib.util import fmt\n\ndef run(params):\n    return {'out': fmt(json.dumps(1))}\n"
            ),
            "scripts/lib/util.py": "def fmt(value):\n    return f'<{value}>'\n",
            "scripts/lib/unused.py": "UNUSED = True\n",
        }
        result, run = self.run_step(files, f"scripts/backup_{suffix}.py")
        self.assertEqual(result, {"out": "<1>"})
        recorded = {entry["path"]: entry for entry in run.code_used["files"]}
        self.assertEqual(sorted(recorded), [f"scripts/backup_{suffix}.py", "scripts/lib/util.py"])
        self.assertEqual(recorded[f"scripts/backup_{suffix}.py"]["kind"], "script")
        self.assertEqual(recorded["scripts/lib/util.py"]["kind"], "helper")
        self.assertEqual(recorded["scripts/lib/util.py"]["content"], files["scripts/lib/util.py"])
        self.assertEqual(recorded["scripts/lib/util.py"]["used_by"], ["backup"])

    def test_a_helper_imported_inside_run_is_recorded(self):
        suffix = uuid.uuid4().hex[:8]
        files = {
            f"scripts/late_{suffix}.py": "def run(params):\n    from scripts.lib.late import value\n    return value\n",
            "scripts/lib/late.py": "value = 5\n",
        }
        result, run = self.run_step(files, f"scripts/late_{suffix}.py")
        self.assertEqual(result, 5)
        self.assertIn("scripts/lib/late.py", [entry["path"] for entry in run.code_used["files"]])

    def test_a_script_that_fails_still_records_what_it_loaded(self):
        suffix = uuid.uuid4().hex[:8]
        files = {
            f"scripts/boom_{suffix}.py": "from scripts.lib.util import fmt\n\ndef run(params):\n    raise ValueError('no')\n",
            "scripts/lib/util.py": "def fmt(value):\n    return value\n",
        }
        with self.assertRaises(ValueError):
            self.run_step(files, f"scripts/boom_{suffix}.py")

    def test_a_helper_reloaded_at_the_same_address_is_still_recorded(self):
        """A helper imported again after the snapshot counts even if it reuses a freed module's address."""
        import sys
        import types

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "scripts" / "lib").mkdir(parents=True)
            helper = root / "scripts" / "lib" / "util.py"
            helper.write_text("def fmt(value):\n    return value\n", encoding="utf-8")
            stale = types.ModuleType("scripts.lib.util")
            stale.__file__ = str(helper)
            fresh = types.ModuleType("scripts.lib.util")
            fresh.__file__ = str(helper)
            saved = sys.modules.get("scripts.lib.util")
            try:
                sys.modules["scripts.lib.util"] = stale
                before = code_used.snapshot_modules()
                # The earlier module is unloaded, and the next import lands on a different object.
                sys.modules["scripts.lib.util"] = fresh
                found = code_used.imports_since(root, before)
            finally:
                if saved is None:
                    sys.modules.pop("scripts.lib.util", None)
                else:
                    sys.modules["scripts.lib.util"] = saved
        self.assertIsNot(stale, fresh)
        self.assertEqual([item[0] for item in found], ["scripts/lib/util.py"])

    def test_the_snapshot_keeps_earlier_modules_alive(self):
        """Holding the earlier modules stops a later import from being allocated at their address."""
        import gc
        import sys
        import types
        import weakref

        name = "wfe_snapshot_probe"
        module = types.ModuleType(name)
        sys.modules[name] = module
        ref = weakref.ref(module)
        before = code_used.snapshot_modules()
        sys.modules.pop(name)
        del module
        gc.collect()
        try:
            self.assertIsNotNone(ref(), "snapshot_modules must keep the modules it saw")
            self.assertIs(before[name], ref())
        finally:
            del before


class FilterRecordingTestCase(SimpleTestCase):
    """A filter module is recorded when one of its filters is called, with the helpers it imports."""

    def setUp(self):
        self.repo = SimpleNamespace(id=4242)
        executors.clear_repo_script_cache(self.repo)
        self.addCleanup(executors.clear_repo_script_cache, self.repo)

    def test_called_filter_module_and_its_helper_are_recorded_but_not_idle_ones(self):
        helpers = [
            SimpleNamespace(
                file_path="scripts/lib/text_helpers.py", content="def clean(v):\n    return str(v).strip()\n"
            )
        ]
        filters = [
            SimpleNamespace(
                file_path="filters/string_filters.py",
                content=(
                    "from scripts.lib.text_helpers import clean\n\n"
                    "def shout(value):\n    return clean(value).upper()\n\n"
                    "FILTERS = {'shout': shout}\n"
                ),
            ),
            SimpleNamespace(file_path="filters/idle_filters.py", content="FILTERS = {'idle': lambda v: v}\n"),
        ]
        run = fake_run()
        token = code_used.bind(run)
        try:
            with patch.object(models, "WorkflowHelper", _fake_model(helpers)), patch.object(
                models, "WorkflowFilterModule", _fake_model(filters)
            ):
                rendered = executors._render("{{ value | shout }}", {"value": " hi "}, repo=self.repo)
        finally:
            code_used.unbind(token)
        self.assertEqual(rendered, "HI")
        recorded = {entry["path"]: entry["kind"] for entry in run.code_used["files"]}
        self.assertEqual(recorded, {"filters/string_filters.py": "filter", "scripts/lib/text_helpers.py": "helper"})

    def test_filters_called_with_no_run_bound_record_nothing(self):
        filters = [SimpleNamespace(file_path="filters/a.py", content="FILTERS = {'same': lambda v: v}\n")]
        with patch.object(models, "WorkflowHelper", _fake_model([])), patch.object(
            models, "WorkflowFilterModule", _fake_model(filters)
        ):
            self.assertEqual(executors._render("{{ v | same }}", {"v": 1}, repo=self.repo), "1")


class _CodeRunsMixin(_RunsMixin):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.nobody = User.objects.create(username="codeused-nobody")

    def _recorded_run(self, **fields):
        return self._run(code_used=sample_record(), **fields)


class RunPageAndProgressTestCase(_CodeRunsMixin, TestCase):
    """Same gate as the Debug Log: the card, the progress JSON and the API."""

    def _page(self, user, run):
        self.client.force_login(user)
        response = self.client.get(reverse("plugins:nautobot_workflow_engine:workflow_run", kwargs={"pk": run.pk}))
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def _progress(self, user, run, **query):
        self.client.force_login(user)
        response = self.client.get(
            reverse("plugins:nautobot_workflow_engine:workflow_run_progress", kwargs={"pk": run.pk}), query
        )
        self.assertEqual(response.status_code, 200)
        return response.json()

    def test_the_card_shows_repo_commit_and_files_with_secrets_hidden(self):
        content = self._page(self.author, self._recorded_run())
        self.assertIn("Code used", content)
        self.assertIn("PR2 demo scripts", content)
        self.assertIn(COMMIT[:12], content)
        self.assertIn("scripts/lib/util.py", content)
        self.assertIn("2 files", content)
        self.assertIn("def fmt(x):", content)
        self.assertIn("print(&#x27;hi&#x27;)", content.replace("&#39;", "&#x27;"))
        self.assertNotIn("abc123secret", content)
        self.assertIn("Values that look like secrets are hidden", content)
        self.assertRegex(content, r'id="run-code-collapse" class="collapse"')

    def test_the_card_is_hidden_from_a_viewer(self):
        content = self._page(self.viewer, self._recorded_run())
        self.assertNotIn("Code used", content)
        self.assertNotIn("scripts/backup.py", content)

    def test_the_setting_shows_it_to_a_viewer(self):
        set_visible_to_all(True)
        self.assertIn("Code used", self._page(self.viewer, self._recorded_run()))

    def test_an_old_run_says_not_recorded(self):
        content = self._page(self.author, self._run())
        self.assertIn("Code used", content)
        self.assertIn("Not recorded", content)
        payload = self._progress(self.author, self._run())
        self.assertIsNone(payload["code_used"])

    def test_the_progress_json_lists_files_without_code(self):
        payload = self._progress(self.author, self._recorded_run())
        record = payload["code_used"]
        self.assertEqual(record["repository"]["commit"], COMMIT)
        self.assertEqual([entry["path"] for entry in record["files"]], ["scripts/backup.py", "scripts/lib/util.py"])
        self.assertNotIn("content", record["files"][0])
        self.assertNotIn("abc123secret", str(payload))

    def test_the_progress_json_is_empty_for_a_viewer(self):
        payload = self._progress(self.viewer, self._recorded_run())
        self.assertIsNone(payload["code_used"])
        self.assertIsNone(payload["code_used_html"])
        self.assertNotIn("scripts/backup.py", str(payload))

    def test_the_card_body_is_sent_only_when_the_count_is_out_of_date(self):
        run = self._recorded_run()
        stale = self._progress(self.author, run, code_n="1")
        self.assertIn("scripts/lib/util.py", stale["code_used_html"])
        self.assertNotIn("abc123secret", stale["code_used_html"])
        current = self._progress(self.author, run, code_n="2")
        self.assertIsNone(current["code_used_html"])

    def test_the_api_gives_full_copies_to_the_right_people(self):
        run = self._recorded_run()
        url = reverse("plugins-api:nautobot_workflow_engine-api:workflowrun-code-used", kwargs={"pk": run.pk})
        self.client.force_login(self.author)
        body = self.client.get(url).json()
        self.assertTrue(body["recorded"])
        self.assertEqual(body["code_used"]["repository"]["commit"], COMMIT)
        self.assertIn("def fmt(x):", body["code_used"]["files"][1]["content"])
        self.assertNotIn("abc123secret", str(body))
        self.client.force_login(self.viewer)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.client.force_login(self.nobody)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(url).status_code, 200)
        set_visible_to_all(True)
        self.client.force_login(self.viewer)
        self.assertEqual(self.client.get(url).status_code, 200)

    def test_the_api_says_not_recorded_for_an_old_run(self):
        url = reverse("plugins-api:nautobot_workflow_engine-api:workflowrun-code-used", kwargs={"pk": self._run().pk})
        self.client.force_login(self.author)
        self.assertEqual(self.client.get(url).json(), {"run": url.split("/")[-3], "recorded": False, "code_used": None})


class ExecutionRecordsTestCase(_CodeRunsMixin, TestCase):
    """A real run saves what it used: the commit moment, and the AWX job ID."""

    def test_an_awx_run_records_the_template_and_job_id_and_the_field_is_saved(self):
        run = self._run(status="pending", log="", user_log="")
        response = SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"job": 77, "id": 77})
        with patch.object(
            executors,
            "_awx_integration",
            return_value=SimpleNamespace(remote_url="https://awx.example", verify_ssl=True),
        ), patch.object(executors, "parse_awx_auth", return_value=("", "")), patch.object(
            executors.requests, "post", return_value=response
        ), patch("nautobot_workflow_engine.tasks.poll_awx_job"), patch.object(
            executors, "_wait_for_awx_completion", return_value=("successful", {})
        ):
            executors._run_workflow_synchronous(run)
        run = WorkflowRun.objects.get(pk=run.pk)
        self.assertEqual(run.code_used["repository"], None)
        job = run.code_used["awx_jobs"][0]
        self.assertEqual((job["template_id"], job["job_id"], job["step"]), (3, 77, "backup"))
        self.assertEqual(job["url"], "https://awx.example/#/jobs/playbook/77")

    def test_a_new_run_has_no_record_until_it_executes(self):
        self.assertIsNone(self._run().code_used)
        field = WorkflowRun._meta.get_field("code_used")
        self.assertTrue(field.null)
        self.assertTrue(field.blank)
