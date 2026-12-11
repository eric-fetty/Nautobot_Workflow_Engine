# Debug Log and Run Records

Every run keeps two logs. The **User Log** holds what the workflow's scripts printed and the
short messages meant for the person who ran it. The **Debug Log** holds the engine's detailed
log: which steps started, skipped or failed, why, and the traceback when something broke. It is
meant for workflow authors, administrators and AI agents that fix workflows.

## Who sees the Debug Log

| Person | Run page and live updates | Log lines on an issue |
| --- | --- | --- |
| Superuser | Yes | Yes |
| Has **Workflow Engine: View debug logs** for the run | Yes | Yes |
| Can see the run, without View debug logs | Only while **Show the Debug Log to everyone who can see a run** is on | No |

The setting is in the **Run history** card on the [Settings page](install.md#settings-page)
(key `debug_log_visible_to_all`).

- **New installs:** it starts **off**, so only superusers and people with View debug logs see
  the Debug Log. Everyone who can see a run still sees its User Log, steps and inputs.
- **Upgrades from 1.7 or earlier:** if the database already has runs, migration 0022 turns it
  **on**, so nobody loses the Debug Log during the upgrade. Turn it off when you have given
  View debug logs to the people who need it. A key set in `PLUGINS_CONFIG` always wins.

When the Debug Log is hidden from someone, the card is left off their run page and the run's
`progress/` JSON (which the page polls for live updates) returns `"log": null` and
`"debug_log_visible": false`. The workflow's definition snapshot (below) follows the same rule.

**View debug logs** is a ready-made permission, created unassigned on every `post_upgrade`
like the others (see [Permissions](../user/permissions.md)). It is the additional action
`view_debug_log` on *Workflow run*. A constraint such as `{"workflow__category": "Networking"}`
limits it to some workflows' runs. It also needs **View runs** (or another permission to see
the run), since it only adds the log to a run page the person can already open.

Log lines on an issue always need View debug logs, whatever the setting says, so a report is
never a side door around the Debug Log.

## Secrets are removed as the logs are written

Every line the engine adds to either log goes through the same redaction rules as Issues &
Feedback (see [Secrets](issues.md#secrets)) before it is saved: values of secret-looking names
(`password=…`, `"api_token": "…"`), authorization headers, JWTs, PEM blocks, cloud access key
IDs and the password in URLs become `[REDACTED]`. Script output (`print()`) is redacted as it
streams into the User Log. Runs recorded before 1.8 were not redacted when written, so both
logs are redacted again when they are shown.

Redaction is pattern-based. It can't recognise a secret printed on its own with no name next to
it, so scripts should still never print secrets.

## What normal runs log

Normal runs keep the Debug Log short:

- No **Enhanced inputs context** dump of every input at the start. The **Workflow Inputs**
  panel on the run page shows what was entered.
- No **Results** line with the full return value of every step. The **Steps** panel shows each
  step's result. A step that fails still gets a line saying how it ended and why, and a step
  that raises still logs its traceback.
- The line for a script step names its parameters instead of printing their values.

## Revision and definition snapshot

Each run records the workflow revision it ran and a copy of the definition it used, so a failure
can be replayed or compared with later revisions exactly. They are saved when the run is
created and again when it starts executing, because a scheduled run executes whatever is
published by then.

- **Revision** shows in the run's summary for everyone who can see the run. When the workflow
  has been published again since, a **now N** badge shows the current revision.
- **Definition snapshot** is a folded card under the Debug Log, shown to the same people as the
  Debug Log, with a copy button. It is the definition as YAML, with secret-looking values
  redacted for display.

Runs from before 1.8 show **Not recorded**. A workflow without a published revision (for
example one loaded from files before revisions existed) records the definition but no number.
The snapshot adds a copy of the definition (usually a few kilobytes) to each run; the optional
[run history cleanup](run_retention.md) removes it with the run.

## Code used

The definition snapshot says what the workflow said. **Code used** says which code ran. It is a
second folded card under the definition snapshot, shown to the same people as the Debug Log
(including when the setting shows the Debug Log to everyone). It is recorded when a run starts
executing and grows as steps load their scripts.

It holds:

- **Repository and commit.** The Git repository the workflow comes from and the commit it was
  synced to when the run started (a link to the repository page for people who may open it). A
  scheduled run records the commit it uses when it starts running; if its "before" steps ran
  earlier from a different commit, that commit is shown too. When the repository hasn't recorded
  a commit, the card says **Not known**.
- **Files.** Every repository file the run actually loaded, and only those: each script step's
  script, the helper files under `scripts/lib` (or anywhere else in the repository) that Python
  imported while the script ran, and each filter module whose filter was called while rendering,
  with the helpers it imports. For each file: the path, a sha256 of the original, its size and a
  full copy you can open and copy.
- **AWX jobs.** The template ID and job ID of each AWX step.

How helpers are found: the engine writes the repository to a temporary package folder for the
run. After a script step, any module newly imported from that folder is recorded. Standard
library and installed packages are never recorded. Because `scripts.*` modules are cleared before
each step, a helper used by two steps is recorded for both. A filter module is recorded only
when one of its filters is called, not just because it is in the repository.

Limits keep the record small: a copy is kept up to **200 KB per file** and **2 MB per run**
(200 files at most). A file over a limit is cut, or left out, and the card says so; its hash and
size are still recorded, and the hash is always of the whole file.

Copies are stored exactly as loaded, because a copy that has been edited can't be replayed. The
repository sync already keeps the same text in Nautobot's database. Secrets are hidden wherever
the copy is shown (the page, the API): private keys, tokens in URLs, JSON Web Tokens, cloud access
key IDs, and any quoted value assigned to a name such as `password`, `token`, `secret` or
`api_key`. Keep real credentials in Nautobot secrets groups rather than in scripts.

The same people can read the full record (with copies) at
`/api/plugins/workflow-engine/runs/<run id>/code-used/`. The run's live-update JSON lists the
files without their contents. Runs from before this release show **Not recorded**. The
[run history cleanup](run_retention.md) removes the record with the run.
