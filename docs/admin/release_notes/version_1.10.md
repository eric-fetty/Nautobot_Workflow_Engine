# v1.10 Release Notes

This document describes all new features and changes in the release. The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/) and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## Release Overview

Version 1.10 is a feature release. It polishes the Run History and Dashboard pages, and it fixes the workflow builder stylesheet that v1.9.0 shipped with unresolved merge conflict markers.

- **Run History.** A compact filter bar filters by workflow, status, user, category and time range. **All**, **Failed**, **Running** and **Pending** shortcuts jump to one status, and **Runs** shows how many runs match. Active filters appear as chips that can be removed one at a time, or all at once with **Clear**. Clicking anywhere on a row opens that run, and a **Dashboard** button opens the reporting dashboard.
- **Dashboard.** Four summary tiles show runs, success rate, failed runs and time saved, and each tile opens Run History with the same filters. The status counts, most-used workflows and success-rate rows also link to the matching runs. Charts follow the light or dark theme.
- **Builder stylesheet fix.** v1.9.0 included `workflow_builder.css` with unresolved merge conflict markers and a missing closing brace, so some builder styles did not apply. v1.10.0 restores the stylesheet, and CI now fails if conflict markers are committed. The builder stylesheet link carries a new cache buster so browsers load the fixed file.
- **Code used.** A run's Code used record could leave out a helper module that a script step imported again after an earlier step had loaded it. The record now keeps those helpers.
- **Docs.** The Run History and Dashboard pages are documented with refreshed screenshots. The Examples tutorial links in the bundled docs were checked: they point to `user/examples_tutorial.html`, which is present, and a crawl of the built docs found no broken internal links.

### Upgrading

- No database migrations and no configuration changes.
- Compatibility is unchanged: Nautobot `>=3.0.0,<4.0.0` and Python `>=3.11,<3.15`.

<!-- towncrier release notes start -->


## v1.10.0 (2026-12-31)

### Changed

- #dashboard-polish - Polished Dashboard: summary tiles for runs, success rate, failed runs and time saved that link to the matching runs in Run History, a compact filter bar, and drill-down links from the status, most-used and success-rate panels.
- #run-history-polish - Polished Run History: a compact filter bar (workflow, status, user, category and time range), All/Failed/Running/Pending status shortcuts with a run count, removable active-filter chips with Clear, clickable rows, and a Dashboard button.

### Fixed

- #builder-css-conflict-markers - Fixed the workflow builder stylesheet shipped in v1.9.0, which contained unresolved merge conflict markers and a missing closing brace, so some builder styles did not apply.
- #code-used-module-identity - Fixed the Code used record sometimes leaving out a helper module that a script step imported again after an earlier step had loaded it.

### Documentation

- #run-history-dashboard-docs - Updated the Run History and Dashboard documentation and screenshots for the polished pages.

### Housekeeping

- #conflict-marker-guard - Added a CI check that fails when unresolved merge conflict markers are committed.
