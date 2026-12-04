# v1.6 Release Notes

This document describes all new features and changes in the release. The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/) and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## Release Overview

Version 1.6 is a feature and security release.

- **Run page.** A run's page now opens with a clear header and summary, then a live **Steps** panel that lists the Before, Main and After steps with each step's status and its result or error, and updates while the run is going. Steps that never started are marked "not run" with the reason. The Debug Log starts collapsed. Copy buttons on the User Log and Debug Log stay visible, copy the full log without opening or closing the panel, and show a "Copied!" notice.
- **Success rate.** Canceled runs are left out of the workflow success rate, the same way blocked runs already were.
- **Security.** CI jobs now run with a read-only token. Workflow and script paths are checked to stay inside the Git repository. Catalog and builder redirects follow a server-built same-site edit URL. The object-parameter model check no longer uses a backtracking regex. The locked Nautobot version is 3.2.11, which includes Django 5.2.20 (a security release) plus netutils and social-auth updates. The docs dependency pymdown-extensions is 11.0.2, fixing regular-expression denial-of-service issues.

### Upgrading

- There are no new database migrations in this release.
- After upgrading, clear any page caches. Django 5.2.20's security fixes recommend this.
- If you use SAML and rely on identity-provider-initiated logins, set `SOCIAL_AUTH_SAML_ALLOW_IDP_INITIATED = True` in `nautobot_config.py`. Nautobot 3.2.11 disables those by default because of social-auth-core 7.x.
- Compatibility is unchanged: Nautobot `>=3.0.0,<4.0.0` and Python `>=3.11,<3.15`.

<!-- towncrier release notes start -->


## v1.6.0 (2026-12-04)

### Security

- #codeql-hardening - Hardened code flagged by CodeQL: CI jobs now run with a read-only `GITHUB_TOKEN`; workflow and script paths are checked to stay inside the Git repository before any file is read, written, or removed; post-save redirects in the catalog and builder follow a server-built same-site `edit_url`; and the object-parameter model check no longer uses a backtracking regex.
- #nautobot-3.2.11 - Updated the locked Nautobot version from 3.2.9 to 3.2.11, which brings in Django 5.2.20 (Django's December 2, 2026 security release: two high-severity fixes for `RasterField` file writes and SQL injection in `range`/`in` lookups, one moderate `truncatechars_html` XSS fix and four low-severity fixes; clear any page caches after upgrading), netutils 1.19.3 and social-auth-core 7.3. Nautobot 3.2.10 and 3.2.11 also include their own security fixes. Because of social-auth-core 7.x, IdP-initiated SAML logins are now disabled by default in Nautobot; administrators who use them must set `SOCIAL_AUTH_SAML_ALLOW_IDP_INITIATED = True` in `nautobot_config.py`. The plugin's supported Nautobot range (`>=3.0.0,<4.0.0`) is unchanged.
- #pymdown-extensions-11.0.2-dependencies - Updated the docs dependency `pymdown-extensions` from 10.21.3 to 11.0.2 to fix regular-expression denial-of-service issues (GHSA-9xwg-3r6f-jcx2 / GHSA-gm37-52c6-37mw).

### Added

- #run-page-steps - Added a live Steps panel to a run's page. It lists the Before, Main and After steps with each one pending, running, succeeded, failed, skipped or not run, plus its result or error, and it updates while the run goes. The executor now saves each step's result as soon as it finishes instead of waiting for the end of the phase.

### Changed

- #exclude-canceled-success-rate - Canceled runs are now left out of the workflow success rate, the same way blocked runs already were.
- #run-page-layout - Tidied a run's page. It now has a clear header with the workflow name and status, a summary with progress and run facts, and groups steps, inputs, AWX jobs and logs. The Debug Log is folded closed by default and opens with a click. Its copy button stays visible in the header and copies the full log without opening the panel.

### Fixed

- #changelog-url - The PyPI project's Changelog link now opens the release notes index instead of the old v1.2 notes.
