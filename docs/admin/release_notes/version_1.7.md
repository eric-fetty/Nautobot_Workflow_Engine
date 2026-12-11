# v1.7 Release Notes

This document describes all new features and changes in the release. The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/) and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## Release Overview

Version 1.7 is a feature release. It is tested in CI against both the locked Nautobot 3.2.11 and Nautobot 3.3.0.

- **Condition builder.** Step conditions can be built from rules on inputs and earlier steps (equals, in, contains, empty, number and true/false comparisons) combined in AND/OR groups. Conditions can be saved as structured YAML, documented by a JSON Schema at `builder/schema/?document=condition`, or kept as Jinja. Jinja switches back to the builder only when nothing would be lost, and existing Jinja conditions are unchanged.
- **Typical run time.** The launch page shows how long a workflow usually takes, in the muted help line under "When should it run?": the median of its last 20 successful runs. It stays hidden until there are three successful runs.
- **Prometheus metrics.** Workflow run metrics (counts by workflow and status, a run time histogram, finished and failed counts, and pending approvals) are added to Nautobot's `/metrics` endpoint. Nautobot's metrics are off by default; turn them on with `METRICS_ENABLED = True`.
- **Run history cleanup.** An optional daily cleanup of old finished runs, off by default. An administrator turns it on from the Settings page and chooses the age, the finished statuses it may delete, and how many of the newest runs of each workflow to keep. Running, pending, pending-approval and scheduled runs are never deleted.
- **Fixes.** Status badges, the change-freeze state pill, status pills and orange accent buttons now meet WCAG AA contrast in light and dark themes. Release packages now include the built documentation, so the in-app docs link works on a pip install. Two console errors on the Run History and Reports pages are fixed. Workflow Engine models, including the new cleanup summary model, are no longer offered by Nautobot 3.3's Import Objects job.

### Upgrading

- One new database migration, `0020_runretentionrecord`, adds a small table that records what each run history cleanup removed. Run history cleanup stays off unless an administrator turns it on.
- Workflow files that use a structured `when` condition need version 1.7.0 or later. Workflows that use Jinja conditions are unchanged.
- Tested on Nautobot 3.3.0 (CI) alongside the locked Nautobot 3.2.11. Compatibility is unchanged: Nautobot `>=3.0.0,<4.0.0` and Python `>=3.11,<3.15`.

<!-- towncrier release notes start -->


## v1.7.0 (2026-12-10)

### Added

- #prometheus-run-metrics - Added Prometheus metrics for workflow runs (counts by workflow and status, run time histogram, finished and failed counts for the failure rate, and pending approvals) to Nautobot's `/metrics` endpoint.
- #run-retention - Added optional run history cleanup, off by default. On the Settings page an administrator can turn on a daily job that deletes finished runs older than a chosen number of days, weeks or months, for the statuses they pick, and can keep the newest N runs of each workflow. Running, pending, pending-approval and scheduled runs are never deleted. The count that would be deleted shows on the page before saving, the job logs what it removed, and a summary record of each cleanup stays in the change log. Adds one small database table (migration 0020).
- #typical-runtime - The launch page shows how long a workflow usually takes, added to the muted help line under "When should it run?": the median of its last 20 successful runs. It is hidden until there are three successful runs, and replaces the old "Typically takes" row in the About panel.
- Added a condition builder for step conditions: rules on inputs and earlier steps with equals, in, contains, empty, number and true/false comparisons, combined in AND/OR groups. Conditions can be saved as structured YAML (documented with a JSON Schema at `builder/schema/?document=condition`) or kept as Jinja, and Jinja switches back to the builder only when nothing would be lost. Existing Jinja conditions are unchanged; workflow files that use a structured `when` need this version or later.

### Changed

- #import-objects-opt-out - Nautobot 3.3's Import Objects job no longer offers any Workflow Engine model, because workflows, revisions, inputs, actions, runs and change freezes are written by the builder, Git sync or the engine. The helper script and Jinja filter models are also left out of the Export Object List job, so their Python source is not exported to users who cannot already see it.

### Fixed

- #badge-contrast - Status badges, the change-freeze state pill, status pills and the orange accent buttons now meet WCAG AA contrast (at least 4.5:1) in Nautobot's light and dark themes.
- #bundled-docs-in-packages - Release packages (wheel and sdist) now include the built documentation, so the in-app docs link works on a pip install. The publish workflow builds the docs before packaging, and CI checks that the packages contain them.
- #list-page-console-errors - Fixed two JavaScript console errors ("Cannot read properties of null") on the Run History and Reports pages. They came from Nautobot list-page scripts for the filter drawer and the dynamic group assignment modal, which these pages do not render.
- #retention-import-opt-out - The run history cleanup summary model (`RunRetentionRecord`) is no longer offered by Nautobot 3.3's Import Objects job, like the other Workflow Engine models.

### Housekeeping

- #nautobot-3.3-ci - CI now also runs the unit tests against Nautobot 3.3.0 (Python 3.12) next to the primary job, which keeps using the Nautobot version locked in `poetry.lock`. The plugin still supports Nautobot `>=3.0.0,<4.0.0`.
