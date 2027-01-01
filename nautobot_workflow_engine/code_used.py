"""What code a run used: the Git commit, the repository files it loaded, and the AWX jobs it started.

A run's definition snapshot says what the workflow *said*; this says what *ran*. It is kept on
``WorkflowRun.code_used`` (JSON) and shown, to the people who may see the Debug Log, on the run
page's "Code used" card, in the progress JSON (without file contents) and at
``/api/plugins/workflow-engine/runs/<id>/code-used/`` (with them).

What is recorded, and when
- ``start`` runs when execution starts (and again when a scheduled run's main phase starts): the
  repository, and the commit it was synced to, because a scheduled run uses what is there then.
- A script step: its file, plus every other repository file Python imported while the script ran
  (helpers under ``scripts/lib`` and so on). Imports are found by comparing ``sys.modules`` before
  and after the step and keeping new modules whose file is inside the run's materialized package
  folder, so only files the run really used are kept, never the whole repository. Files that
  were already imported before the step started (say by an earlier step in the same worker) are
  not seen again; the earlier step recorded them.
- A Jinja filter module: when one of its filters is first called while the run is rendering.
  Modules loaded for the filter registry but never called are not recorded.
- An AWX step: the template ID and the job ID it launched.

Each file keeps its path, a sha256 of the original bytes and a full copy. Caps: 200 KB per file,
2 MB of copies per run and 200 files. Past a cap the copy is cut (``truncated``) or left out
(``omitted``) and the hash, size and path are still kept. The copy is stored exactly as it was
loaded: it is the same text the repository sync already keeps in the database, and replaying
needs it unchanged. Secrets are hidden on every way out with ``redaction.redact_code``.

Recording never stops a run: every public function swallows its own errors and logs a warning.
"""

import contextvars
import hashlib
import logging
import os
import sys

from . import redaction

logger = logging.getLogger(__name__)

VERSION = 1
MAX_FILE_BYTES = 200 * 1024
MAX_RUN_BYTES = 2 * 1024 * 1024
MAX_FILES = 200
MAX_STEPS_PER_FILE = 20
GENERATED_MARKERS = ("# auto-generated package", "# workflow temp package")

KIND_SCRIPT = "script"
KIND_HELPER = "helper"
KIND_FILTER = "filter"

_bound_run = contextvars.ContextVar("nwe_code_used_run", default=None)


def bind(run):
    """Make ``run`` the run that filter calls are recorded on. Returns a token for ``unbind``."""
    return _bound_run.set(run)


def unbind(token):
    """Undo ``bind``."""
    try:
        _bound_run.reset(token)
    except (ValueError, LookupError):
        pass


def _empty():
    return {
        "version": VERSION,
        "repository": None,
        "files": [],
        "awx_jobs": [],
        "total_bytes": 0,
        "truncated": False,
    }


def _current(run):
    value = getattr(run, "code_used", None)
    return value if isinstance(value, dict) else _empty()


def _repo_commit(repo):
    for attr in ("current_head", "head", "commit"):
        value = getattr(repo, attr, None)
        if value:
            return str(value)
    return ""


def start(run):
    """Record the repository and commit this run is about to use. Safe to call twice (scheduled runs)."""
    try:
        code = _current(run)
        repo = getattr(run.workflow, "source_repo", None) if run.workflow_id else None
        if repo is not None and getattr(repo, "id", None):
            commit = _repo_commit(repo)
            previous = code.get("repository") or {}
            info = {"id": str(repo.id), "name": str(getattr(repo, "name", "") or ""), "commit": commit}
            if getattr(repo, "branch", ""):
                info["branch"] = str(repo.branch)
            if previous.get("commit") and previous.get("commit") != commit:
                # A scheduled run's "before" steps ran when it was booked, from an older sync.
                info["earlier_commit"] = previous["commit"]
            code["repository"] = info
        else:
            code["repository"] = None
        run.code_used = code
    except Exception:  # pylint: disable=broad-except
        logger.warning("Could not record the repository for run %s", getattr(run, "pk", ""), exc_info=True)


def _sha256(text):
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


def _clip(text, limit):
    data = text.encode("utf-8", "replace")
    if len(data) <= limit:
        return text, False
    return data[:limit].decode("utf-8", "ignore"), True


def record_file(run, path, kind, content, step=""):
    """Add a repository file this run loaded (once per path and content), within the caps."""
    try:
        path = str(path).replace("\\", "/").lstrip("/")
        content = content if isinstance(content, str) else str(content or "")
        digest = _sha256(content)
        code = _current(run)
        for entry in code["files"]:
            if entry["path"] == path and entry["sha256"] == digest:
                if step and step not in entry["used_by"] and len(entry["used_by"]) < MAX_STEPS_PER_FILE:
                    entry["used_by"].append(step)
                    run.code_used = code
                return
        size = len(content.encode("utf-8", "replace"))
        entry = {
            "path": path,
            "kind": kind,
            "sha256": digest,
            "size": size,
            "content": None,
            "truncated": False,
            "omitted": False,
            "used_by": [step] if step else [],
        }
        if len(code["files"]) >= MAX_FILES or code["total_bytes"] >= MAX_RUN_BYTES:
            entry["omitted"] = True
            code["truncated"] = True
        else:
            room = min(MAX_FILE_BYTES, MAX_RUN_BYTES - code["total_bytes"])
            kept, cut = _clip(content, room)
            entry["content"] = kept
            entry["truncated"] = cut
            code["total_bytes"] += len(kept.encode("utf-8", "replace"))
            if cut:
                code["truncated"] = True
        code["files"].append(entry)
        run.code_used = code
    except Exception:  # pylint: disable=broad-except
        logger.warning("Could not record %s for run %s", path, getattr(run, "pk", ""), exc_info=True)


def imports_since(pkg_root, modules_before, skip_path=""):
    """Repository files imported since ``modules_before``: ``[(relative path, kind, text)]``.

    Only modules whose file is inside ``pkg_root`` (the folder the repository was written to for this
    run) count, so standard library and installed packages are never recorded. Empty or loader-written
    ``__init__.py`` package markers are skipped.
    """
    found = []
    root = os.path.realpath(str(pkg_root)) + os.sep
    for name, module in list(sys.modules.items()):
        if modules_before.get(name) is module:
            continue
        file_name = getattr(module, "__file__", None)
        if not file_name:
            continue
        real = os.path.realpath(file_name)
        if not real.startswith(root):
            continue
        relative = real[len(root) :].replace(os.sep, "/")
        if relative == skip_path:
            continue
        try:
            with open(real, encoding="utf-8", errors="replace") as handle:
                text = handle.read()
        except OSError:
            continue
        if text.startswith(GENERATED_MARKERS) or (relative.endswith("__init__.py") and not text.strip()):
            continue  # package markers the loader writes, not repository code
        found.append((relative, KIND_FILTER if relative.startswith("filters/") else KIND_HELPER, text))
    return sorted(found)


def record_script_step(run, action, script_path, script_content, pkg_root, modules_before):
    """After a script step: record the script and the repository modules imported while it ran."""
    step = getattr(action, "name", "") or ""
    try:
        if not isinstance(script_content, str):
            with open(os.path.join(str(pkg_root), script_path), encoding="utf-8", errors="replace") as handle:
                script_content = handle.read()
        record_file(run, script_path, KIND_SCRIPT, script_content, step)
        for relative, kind, text in imports_since(pkg_root, modules_before, skip_path=script_path):
            record_file(run, relative, kind, text, step)
    except Exception:  # pylint: disable=broad-except
        logger.warning("Could not record the imports of step %s", step, exc_info=True)


def snapshot_modules():
    """Every imported module by name, to compare against after a step.

    The module objects themselves are kept, not their ``id()``. A module unloaded after the snapshot
    can be replaced by a newly imported module allocated at the same address, and comparing ids would
    then treat that new import as already loaded and leave it out of the record.
    """
    return dict(sys.modules)


def note_filter(files):
    """A repository filter was just called: record its module and the helpers it imported on the bound run.

    ``files`` is ``[(path, kind, text)]``, worked out once when the filter registry was loaded.
    """
    run = _bound_run.get()
    if run is None:
        return
    for path, kind, text in files:
        record_file(run, path, kind, text)


def note_awx(run, action, job_id, template_id, url=""):
    """An AWX step launched a job: keep the template and job IDs."""
    try:
        code = _current(run)
        code["awx_jobs"].append(
            {
                "step": getattr(action, "name", "") or "",
                "phase": getattr(action, "phase", "") or "",
                "template_id": template_id,
                "job_id": job_id,
                "url": url or "",
            }
        )
        run.code_used = code
    except Exception:  # pylint: disable=broad-except
        logger.warning("Could not record the AWX job for run %s", getattr(run, "pk", ""), exc_info=True)


# ---------- reading it back ----------


def _short(digest):
    return (digest or "")[:12]


def view(code, *, with_content):
    """The record ready to show or send: contents redacted (or left out), nothing else changed.

    Returns None for a run that has no record (runs from before 1.8).
    """
    if not isinstance(code, dict) or code.get("version") != VERSION:
        return None
    files = []
    for number, entry in enumerate(code.get("files") or [], start=1):
        item = {key: entry.get(key) for key in ("path", "kind", "sha256", "size", "truncated", "omitted", "used_by")}
        item["short_sha256"] = _short(entry.get("sha256"))
        item["target"] = f"#code-file-{number}"
        content = entry.get("content")
        item["has_content"] = content is not None
        if with_content and content is not None:
            hidden = redaction.redact_code(content)
            item["content"] = hidden
            item["redacted"] = hidden != content
        files.append(item)
    return {
        "version": code.get("version"),
        "repository": code.get("repository"),
        "files": files,
        "awx_jobs": list(code.get("awx_jobs") or []),
        "total_bytes": code.get("total_bytes", 0),
        "truncated": bool(code.get("truncated")),
        "limits": {"file_bytes": MAX_FILE_BYTES, "run_bytes": MAX_RUN_BYTES, "files": MAX_FILES},
    }
