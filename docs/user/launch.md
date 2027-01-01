# Running a workflow

Open **Workflows** and choose **Run** on a row. People need permission to view the workflow and to add workflow runs. See [Permissions](permissions.md).

![Launch page for Reboot a device](../assets/images/launch/01-launch-form.png)

## The launch page

- The header shows the workflow's name, category and description. People who can edit it also see **Edit**.
- The form has the workflow's [inputs](inputs.md). Required fields are marked with a red asterisk. Help text sits under each field. A field that depends on another one says so, for example *Choose Location first.*, and object pickers say how many objects are available.
- **What happens** on the right lists the steps in the order they run, with notes such as *waits for the job to finish* or *Only if “Wait for the device to come back online” is Yes*.
- **About** shows how long the job takes by hand, how many runs there were in the last 30 days and how many succeeded, the last run, and a link to **Run history**.
- Under **When should it run?**, the muted help line also says how long the workflow usually takes, for example *Usually takes about 2 min (last 20 successful runs)*. It is the median of the workflow's last 20 successful runs, measured from when each run was booked to when it finished. Runs that were booked well ahead of their scheduled time are left out, because that span is mostly waiting. The line is hidden until the workflow has three successful runs.

Problems are shown on the field as you go. The form can't be sent until required fields are filled in and every value passes its checks. The same checks run again on the server.

## When should it run?

![When should it run? with Run now, Schedule for later and In the change window](../assets/images/launch/02-when-should-it-run.png)

- **Run now** starts as soon as you submit.
- **Schedule for later** asks for a date and time.
- **In the change window** appears when the workflow is tied to ServiceNow. The run is booked for the window of the change ticket you entered and only runs if the change is approved and in an allowed state. See [Schedule and approval](schedule_approval.md).

If the workflow needs approval, the run waits as **Pending Approval** until someone approves it in **Approvals**.

For a scheduled run, the **Before** steps run once when the run is booked. If one fails, the run isn't booked.

## During a change freeze

An administrator can set [change freezes](../admin/change_freezes.md): times when covered workflows don't run. Anyone who can see a workflow sees its freezes:

- A banner on the **Workflows** list and the launch page while a freeze is in effect, with its name, message and end time, and a *Change freeze starts soon* banner shortly before one starts.
- A lock badge on the workflow's row, and the **Run** button is off.
- On the launch page, picking a time for **Schedule for later** shows whether it is inside a freeze or just before one.

![Workflows list with a change freeze banner and locked rows](../assets/images/launch/09-freeze-banner.png)

During a freeze you can't run the workflow now, or schedule it for any time: the **Before** steps of a scheduled run happen when it is booked. Outside a freeze you can't schedule a run into one. A run that was scheduled or approved earlier and comes due in a freeze is marked **Blocked by freeze** and doesn't run; nothing in it starts. A run that was already running keeps going.

![A run marked Blocked by freeze](../assets/images/launch/11-run-blocked-by-freeze.png)

If you have **Override change freezes**, the launch page shows **Override reason** and the button reads **Override and run**. The reason is required, and it is saved on the run and in its log. A scheduled override only counts if you still have the permission when the run fires.

![Launch page during a freeze with the override reason box](../assets/images/launch/10-freeze-override.png)

## Tables and CSV

A table input is an editable grid with **Add row**, **Download template** and **Import CSV**. See [Tables and CSV import](inputs.md#tables-and-csv-import).

## Run history and run details

**Workflows → Run History** lists runs with their workflow and category, status, who started them, when, how long the run took and how long the form took to fill in. Click anywhere on a row to open that run.

The filter bar across the top narrows the list by **Workflow**, **Status**, **User**, **Category** and **Time range**, and applies each choice as soon as you pick it. Under it, the **All**, **Failed**, **Running** and **Pending** shortcuts jump to one status while keeping your other filters, and **Runs** shows how many runs match. Each active filter appears as a chip; click its **×** to remove just that filter, or **Clear** to remove them all. **Dashboard** at the top right opens the reporting dashboard.

![Run History](../assets/images/launch/05-run-history.png)

### Searching runs

On Run History, the search box at the top of the page shows **in: Run History**, the same way it shows **in: Devices** on the Devices list. Type there and press Enter to filter the run list. Search matches the workflow name, who started the run, its status, its change ticket, and the values entered on the run's form: text, numbers, choices (value or label), list items, table cells, and the names of the devices, VMs and other objects that were picked. For example, search for `CHG0012345` or `leaf-01` to find every run that used that ticket or switch. Remove the **in: Run History** badge to search everything instead.

Runs also show up in Nautobot's global search, from any page, under **Workflow Runs**.

Object names are recorded when the run is saved. If an object is renamed later, search for its old name, or open the object and use its **Workflow runs** panel.

### Runs on a device or virtual machine page

Device and virtual machine pages have a **Workflow runs** panel listing the latest runs whose form picked that device or VM, with the workflow, status, who started it and when. **View in Run History** (or **View all *N* runs** when there are more than five) opens Run History narrowed to that object; **Show all runs** there removes the narrowing.

Search results, the panel and the narrowed list only include runs you're allowed to see (**View runs**). The panel isn't shown to people without that permission. An administrator can show the panel on other object types, such as prefixes or locations, from the app's Settings page; see [Workflow runs panel](../admin/install.md#workflow-runs-panel-on-object-pages).

### A run's page

A run's page opens with the workflow's name, its status and a progress bar, then who started the run, when, the change ticket, and how long it took. **Run history** goes back to the list, **Run Again** starts the workflow again with the same answers, and **Cancel Run** appears while the run is waiting or going.

The **Steps** panel lists every step in the order the run does them: **Before**, then **Main**, then **After**. Each step shows one of these states:

| State | What it means |
|---|---|
| **Pending** | The run hasn't reached this step yet. |
| **Running** | The step is going now. |
| **Succeeded** | The step finished. Its result shows under the step: short results inline, longer ones behind **Result**. |
| **Failed** | The step failed. The error shows under the step. |
| **Skipped** | The step's **Run only if…** condition wasn't met, and the page says so. |
| **Not run** | The run ended before this step started, for example because a Before step failed, or the run was canceled or blocked by a freeze. The page says why. |

![A run's detail page](../assets/images/launch/06-run-detail.png)

A failed run shows where it went wrong without opening any log: the failed steps carry their errors, and the steps that still ran after them are marked too.

![A failed run's Steps panel](../assets/images/launch/12-run-steps-failed.png)

While a run is going, the page updates itself every few seconds. The progress bar, the elapsed time, the Steps panel, the AWX Jobs table and both logs all move without reloading, and a result you opened stays open. Each step's state is saved as soon as that step finishes, so the panel doesn't wait for the end of a phase.

**Workflow Inputs** shows what was entered on the form, and **AWX Jobs** lists the AWX jobs the run started. The **User Log** shows what the scripts printed. The **Debug Log** holds the engine's detailed log. It is folded closed when the page opens, with its line count showing; click its heading to open it. Depending on a setting, the Debug Log may be shown only to administrators and people with **View debug logs**; then it isn't on the page for anyone else. Secrets are removed from both logs as they are written. The summary shows the workflow **Revision** the run used, and people who can see the Debug Log also get a folded **Definition snapshot** of the workflow as it ran and a folded **Code used** card listing the Git commit, the repository files the run loaded (with their contents) and the AWX job IDs. See [Debug Log and Run Records](../admin/debug_log.md). Each log's heading has a copy button that copies that log as plain text. The Debug Log's button is there even while the log is folded closed, and copying does not open the log.

![A run's detail page](../assets/images/launch/06-run-detail.png)

Devices, VMs, prefixes and other objects picked on the form appear under **Workflow Inputs** as their names, each with its type, and link to the object's page. A multi-object input lists one per object. An object you're not allowed to view shows its name without a link. An object deleted since the run shows the name it had at the time, struck through and marked **deleted**.

![Picked objects on a run's page](../assets/images/launch/07-run-inputs-objects.png)

| Status | Meaning |
| --- | --- |
| Scheduled | Booked for later. |
| Pending Approval | Waiting for an approver. |
| Pending | Queued for a worker. |
| Running | Running now. |
| Success | Everything required succeeded. |
| Failed | A required step failed. |
| Partial | Some steps succeeded and some failed. |
| Canceled | Canceled before it started. |

**Cancel Run** stops a run that is still **Scheduled** or **Pending Approval**. A running workflow can't be interrupted. See the [FAQ](faq.md).

**Run Again** on the run's page opens the launch form with that run's inputs already filled in. The address includes `?from_run=<id>`. The form is filled only when you are allowed to view that run; otherwise you get an empty form.
