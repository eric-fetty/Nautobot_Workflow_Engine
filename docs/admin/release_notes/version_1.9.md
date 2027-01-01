# v1.9 Release Notes

This document describes all new features and changes in the release. The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/) and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## Release Overview

Version 1.9 is a feature release. It redesigns the workflow builder and launch form, and adds input groups, action blocks, input suggestions and a richer script starter. It is tested in CI against the locked Nautobot 3.3.2.

- **Builder layout.** Inputs and steps are edited in modal dialogs opened from their rows. The Details step lists required fields first, with a single red `*`. Category suggests existing values, and tags can be created inline. Buttons have a subtle shaded fill, and **Publish changes** is a solid primary button. **Discard draft** is grayed out until the draft has changes.
- **Preview pane.** The Launch form preview on the right stays on screen while the page scrolls and scrolls on its own when the form is long. It can be resized or collapsed, and it has a subtle glow around its border.
- **Issues.** One red count covers the whole workflow, including step problems such as a missing script or an empty required parameter. Clicking the count opens an **Issues** list, and clicking an issue jumps to it.
- **Input groups.** Related inputs can be grouped under a collapsible heading in the builder, the launch form and the preview. A group can have its own `when` condition, and while a group is hidden its required inputs do not block submission. Inputs move into and out of groups by dragging.
- **Action blocks.** Related steps in the Before, Main or Always run at the end phase can be grouped into a collapsible block with an optional `when` condition that applies to every step in it. The run page labels each step with its block and reports blocks that were skipped.
- **Input suggestions.** When a new Nautobot object input relates to an earlier object input, such as an Interface after a Device, the builder offers to link them with a dependent filter.
- **Script starter.** **New script…** can wire all workflow inputs and earlier step results into a new script in one click, and the generated file unpacks them as typed local variables with comments.
- **Condition value pickers.** When a condition tests a choice or object input, the value is picked from that input's real options. Object inputs that allow **Create new** offer **+ Create new**, **is set** and **is empty**, so authors no longer need to type `__create__`.
- **Launch form.** The launch form uses wide screens with a responsive two-column layout.

### Upgrading

- Two new database migrations, `0030_workflowinput_groups` and `0031_workflowaction_blocks`, add optional group and block fields to inputs and steps. Existing data is kept, and existing workflows keep working unchanged.
- **Manual effort per run (minutes)** is now required only when publishing from the builder. Workflows that are already published keep working without it, and workflows managed in Git YAML may still omit `manual_duration_minutes`.
- Compatibility is unchanged: Nautobot `>=3.0.0,<4.0.0` and Python `>=3.11,<3.15`.

<!-- towncrier release notes start -->


## v1.9.0 (2026-12-31)

### Added

- #action-blocks - Added collapsible action block headers (`- block: ...`) with optional `when:` conditions inside pre/main/post action lists, run-page block labels and block-skip reporting, and inline builder controls.
- #builder-input-suggestions - Added subtle, dismissible inline dependent-choice suggestions in the workflow builder when a new Nautobot object input relates to an earlier object input.
- #input-groups - Added nested input groups with optional conditions and collapsible launch/preview fieldsets.
- #script-step-starter - Enhanced the builder's Python script starter file to unpack typed local variables with comments for workflow inputs and earlier step results, and added a one-click button to wire them into a new script step.

### Changed

- #launch-builder-layout - Made the workflow launch form use wide screens cleanly with a responsive two-column field layout; updated the workflow builder with modal editors for inputs and steps, a unified Issues modal with click-through, a sticky collapsible and resizable preview pane, and required Manual effort per run (minutes) on builder publish.
