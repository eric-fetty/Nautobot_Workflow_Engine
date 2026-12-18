// A run's page: follows the run while it goes and keeps the page current.
// The server draws the Steps panel (`steps_html`); this only swaps it in and keeps what the reader opened.

import {
    awxStatusClass,
    escapeHtml,
    isTerminal,
    lineCountLabel,
    nextPollDelay,
    prepareDebugLogCopy,
    openStepKeys,
    progressClass,
    reopenSteps,
} from "../shared/run_page.js";

const root = document.getElementById("nwe-run");

if (root) {
    const progressUrl = root.getAttribute("data-progress-url");
    let consecutiveErrors = 0;
    let stopPolling = false;
    let currentProgressPercent = 5;
    let lastStepsHtml = null;

    const byId = (id) => document.getElementById(id);

    function setProgressBar(percent, text, klass, animated, force) {
        const bar = byId("live-progress-bar");
        const label = byId("live-progress-text");
        if (!bar || !label) return;
        let safe = Math.max(0, Math.min(100, parseInt(percent || 0, 10)));
        if (!force) safe = Math.max(currentProgressPercent, safe);
        currentProgressPercent = safe;
        bar.style.width = `${safe}%`;
        bar.setAttribute("aria-valuenow", String(safe));
        bar.className = `progress-bar ${animated ? "progress-bar-striped progress-bar-animated " : ""}${klass || "bg-secondary"}`;
        label.textContent = text || "Live updates";
    }

    function renderStatusBadge(badge, fallbackStatus) {
        const label = badge && badge.label ? badge.label : String(fallbackStatus || "").replace(/^./, (m) => m.toUpperCase());
        const klass = badge && badge.class ? badge.class : "bg-secondary";
        const icon = badge && badge.icon ? badge.icon : "mdi-help-circle";
        return `<span class="badge ${escapeHtml(klass)}"><i class="mdi ${escapeHtml(icon)}"></i> ${escapeHtml(label)}</span>`;
    }

    function updateLog(preId, emptyId, value) {
        const pre = byId(preId);
        const empty = byId(emptyId);
        if (!pre) return;
        if (value && value.length > 0) {
            pre.style.display = "block";
            if (pre.textContent !== value) {
                const stickToBottom = pre.scrollHeight - pre.scrollTop - pre.clientHeight < 10;
                pre.textContent = value;
                if (stickToBottom) pre.scrollTop = pre.scrollHeight;
            }
            if (empty) empty.style.display = "none";
        } else {
            pre.style.display = "none";
            if (empty) empty.style.display = "block";
        }
    }

    function updateAwxRows(awxRuns) {
        const body = byId("awx-runs-body");
        if (!body) return;
        let rows = "";
        (awxRuns || []).forEach((run) => {
            let job = '<span class="text-muted">-</span>';
            if (run.job_id) {
                job = run.url
                    ? `<a href="${escapeHtml(run.url)}" target="_blank" rel="noopener">${escapeHtml(run.job_id)} <i class="mdi mdi-open-in-new"></i></a>`
                    : escapeHtml(run.job_id);
            }
            const action = run.url
                ? `<a href="${escapeHtml(run.url)}" target="_blank" rel="noopener" class="btn btn-sm btn-secondary"><i class="mdi mdi-open-in-new"></i> View in AWX</a>`
                : "";
            rows += `<tr><td>${escapeHtml(run.template_id)}</td><td>${job}</td><td><span class="badge ${awxStatusClass(run.status)}">${escapeHtml(run.status || "unknown")}</span></td><td>${action}</td></tr>`;
        });
        if (rows) {
            body.innerHTML = rows;
            body.style.display = "table-row-group";
        }
    }

    /** Swap in the server-drawn Steps panel, but only when it changed, and keep opened results open. */
    function updateSteps(html) {
        const host = byId("nwe-run-steps");
        if (!host || typeof html !== "string" || html === lastStepsHtml) return;
        lastStepsHtml = html;
        const open = openStepKeys(host.querySelectorAll("details[data-step-key]"));
        host.innerHTML = html;
        reopenSteps(host.querySelectorAll("details[data-step-key]"), open);
    }

    /** Keep the Code used card current while a run loads scripts: the summary, and the body when it changed. */
    function updateCodeUsed(payload) {
        const body = byId("run-code-body");
        if (!body || !payload.debug_log_visible) return;
        const record = payload.code_used;
        const summary = byId("run-code-summary");
        if (summary) {
            const files = record ? record.files.length : 0;
            const commit = record && record.repository && record.repository.commit ? ` · ${record.repository.commit.slice(0, 7)}` : "";
            summary.textContent = record ? `${files} file${files === 1 ? "" : "s"}${commit}` : "not recorded";
        }
        if (typeof payload.code_used_html !== "string") return;
        const open = openStepKeys(body.querySelectorAll("details[data-step-key]"));
        body.innerHTML = payload.code_used_html;
        reopenSteps(body.querySelectorAll("details[data-step-key]"), open);
        body.setAttribute("data-code-count", record ? String(record.files.length + record.awx_jobs.length) : "0");
    }

    function applyProgress(payload) {
        const badge = byId("run-status-badge-container");
        if (badge) badge.innerHTML = renderStatusBadge(payload.status_badge, payload.status);

        const postWarning = byId("post-action-warning");
        if (postWarning) postWarning.style.display = payload.has_post_action_errors ? "block" : "none";

        const done = Boolean(payload.is_terminal || isTerminal(payload.status));
        setProgressBar(payload.progress_percent, payload.progress_text, progressClass(payload.status), !done, false);

        const duration = byId("run-execution-duration");
        if (duration) {
            const text = payload.execution_duration_display || "-";
            const muted = text === "Still running..." || text === "-" ? ' class="text-muted"' : "";
            duration.innerHTML = `<small${muted}>${escapeHtml(text)}</small>`;
        }

        updateSteps(payload.steps_html);
        updateCodeUsed(payload);
        updateLog("run-user-log", "run-user-log-empty", payload.user_log || "");
        // null when this person may not see the Debug Log; the card isn't on the page then either.
        if (typeof payload.log === "string") {
            updateLog("run-debug-log", "run-debug-log-empty", payload.log);
            const count = byId("run-debug-count");
            if (count) count.textContent = lineCountLabel(payload.log);
        }
        updateAwxRows(payload.awx_runs || []);

        if (done) stopPolling = true;
    }

    function scheduleNextPoll() {
        if (stopPolling) return;
        window.setTimeout(pollProgress, nextPollDelay(consecutiveErrors));
    }

    function pollProgress() {
        if (stopPolling) return;
        const codeBody = byId("run-code-body");
        const known = codeBody ? codeBody.getAttribute("data-code-count") : null;
        const url = known === null ? progressUrl : `${progressUrl}${progressUrl.includes("?") ? "&" : "?"}code_n=${encodeURIComponent(known)}`;
        fetch(url, { method: "GET", headers: { "X-Requested-With": "XMLHttpRequest" }, credentials: "same-origin" })
            .then((response) => {
                if (response.status === 404 || response.status === 403) {
                    stopPolling = true;
                    setProgressBar(100, "Live updates unavailable", "bg-secondary", false, true);
                    return null;
                }
                if (!response.ok) throw new Error(`Progress poll failed with status ${response.status}`);
                return response.json();
            })
            .then((payload) => {
                if (!payload) return;
                consecutiveErrors = 0;
                applyProgress(payload);
            })
            .catch(() => {
                consecutiveErrors += 1;
                setProgressBar(currentProgressPercent, "Reconnecting live updates…", "bg-warning", true, false);
            })
            .finally(scheduleNextPoll);
    }

    // The debug log is folded away until someone opens it. Open at the bottom, where the latest lines are.
    const debugPanel = byId("run-debug-collapse");
    if (debugPanel) {
        debugPanel.addEventListener("shown.bs.collapse", () => {
            const pre = byId("run-debug-log");
            if (pre) pre.scrollTop = pre.scrollHeight;
        });
    }

    // The log <pre> is display:none while folded, so ClipboardJS would copy nothing
    // from the target. Put the text on the button first, then let the click reach
    // Nautobot's ClipboardJS, which copies it and shows the same "Copied!" notice
    // as the User Log. The button sits outside the fold toggle, so the panel stays shut.
    const debugCopy = root.querySelector(".nwe-run-debug .nwe-run-copy");
    if (debugCopy) {
        debugCopy.addEventListener(
            "click",
            () => {
                prepareDebugLogCopy(
                    debugCopy.querySelector("[data-clipboard-target], [data-clipboard-text]"),
                    byId("run-debug-log"),
                );
            },
            true,
        );
    }

    setProgressBar(currentProgressPercent, "Connecting live updates…", "bg-info", true, false);
    pollProgress();
}
