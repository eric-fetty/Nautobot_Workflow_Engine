// Small pure helpers for a run's page. The page controller (../run/run_page.js) wires them to the DOM.

const TERMINAL = new Set(["success", "failed", "partial", "canceled", "blocked"]);

export function isTerminal(status) {
    return TERMINAL.has(status);
}

export function escapeHtml(value) {
    return String(value ?? "")
        .replaceAll("&", "&amp;")
        .replaceAll("<", "&lt;")
        .replaceAll(">", "&gt;")
        .replaceAll('"', "&quot;")
        .replaceAll("'", "&#039;");
}

/** The progress bar colour for a run status. */
export function progressClass(status) {
    return { success: "bg-success", failed: "bg-danger", canceled: "bg-secondary", blocked: "bg-dark", partial: "bg-warning", running: "bg-primary" }[status] || "bg-info";
}

/** The badge colour for an AWX job status. */
export function awxStatusClass(status) {
    if (status === "successful") return "nwe-badge-success";
    if (status === "failed" || status === "error") return "bg-danger";
    if (status === "running") return "nwe-badge-running";
    return "bg-secondary";
}

/** Wait before the next poll: the base delay, doubled for each failure in a row, up to a cap. */
export function nextPollDelay(consecutiveErrors, baseMs = 3000, maxMs = 15000) {
    return Math.min(maxMs, baseMs * 2 ** consecutiveErrors);
}

/** "1 line" / "12 lines": how long a log is. An empty log is "0 lines". */
export function lineCountLabel(text) {
    const count = text ? String(text).replace(/\n$/, "").split("\n").length : 0;
    return `${count} line${count === 1 ? "" : "s"}`;
}

/** The keys of the step results the reader has opened, so a refresh can leave them open. */
export function openStepKeys(detailsNodes) {
    const keys = new Set();
    for (const node of detailsNodes) {
        if (node.open) keys.add(node.getAttribute("data-step-key"));
    }
    return keys;
}

/** Open again the step results that were open before a refresh. */
export function reopenSteps(detailsNodes, keys) {
    for (const node of detailsNodes) {
        if (keys.has(node.getAttribute("data-step-key"))) node.open = true;
    }
}

/** Put the full Debug Log on the copy button so Nautobot's ClipboardJS can copy it
    even while the panel is folded (the <pre> is display:none, so the target is empty).
    Do not stop the click: ClipboardJS listens on the document and shows the same
    "Copied!" notice as the User Log. The button sits outside the fold toggle, so
    the panel stays shut. */
export function prepareDebugLogCopy(button, pre) {
    const text = pre ? (pre.textContent || "") : "";
    if (button) button.setAttribute("data-clipboard-text", text);
    return text;
}
