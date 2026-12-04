import assert from "node:assert/strict";
import test from "node:test";

import {
    awxStatusClass,
    escapeHtml,
    isTerminal,
    lineCountLabel,
    nextPollDelay,
    onDebugLogCopyClick,
    openStepKeys,
    progressClass,
    reopenSteps,
} from "../nautobot_workflow_engine/static/nautobot_workflow_engine/js/shared/run_page.js";

function details(key, open = false) {
    return { open, getAttribute: (name) => (name === "data-step-key" ? key : null) };
}

test("a blocked run is finished, like the other end states", () => {
    for (const status of ["success", "failed", "partial", "canceled", "blocked"]) assert.equal(isTerminal(status), true, status);
    for (const status of ["pending", "pending_approval", "scheduled", "running"]) assert.equal(isTerminal(status), false, status);
});

test("results the reader opened stay open after the panel is redrawn", () => {
    const before = [details("main:verify", true), details("main:stage", false), details("post:notify", true)];
    const open = openStepKeys(before);
    assert.deepEqual([...open].sort(), ["main:verify", "post:notify"]);
    const after = [details("main:verify"), details("main:stage"), details("post:notify"), details("main:new")];
    reopenSteps(after, open);
    assert.deepEqual(after.map((node) => node.open), [true, false, true, false]);
});

test("a result that is gone after the redraw is simply forgotten", () => {
    const open = openStepKeys([details("main:old", true)]);
    const after = [details("main:verify")];
    reopenSteps(after, open);
    assert.equal(after[0].open, false);
});

test("the log line count reads naturally", () => {
    assert.equal(lineCountLabel(""), "0 lines");
    assert.equal(lineCountLabel(null), "0 lines");
    assert.equal(lineCountLabel("one"), "1 line");
    assert.equal(lineCountLabel("one\ntwo\n"), "2 lines");
});

test("polling slows down after failures and never waits more than the cap", () => {
    assert.equal(nextPollDelay(0), 3000);
    assert.equal(nextPollDelay(1), 6000);
    assert.equal(nextPollDelay(2), 12000);
    assert.equal(nextPollDelay(3), 15000);
    assert.equal(nextPollDelay(10), 15000);
});

test("status colours", () => {
    assert.equal(progressClass("success"), "bg-success");
    assert.equal(progressClass("failed"), "bg-danger");
    assert.equal(progressClass("running"), "bg-primary");
    assert.equal(progressClass("scheduled"), "bg-info");
    assert.equal(awxStatusClass("successful"), "bg-success");
    assert.equal(awxStatusClass("error"), "bg-danger");
    assert.equal(awxStatusClass("pending"), "bg-secondary");
});

test("text from a run is escaped before it goes into the page", () => {
    assert.equal(escapeHtml('<img src=x onerror="a">&\''), "&lt;img src=x onerror=&quot;a&quot;&gt;&amp;&#039;");
    assert.equal(escapeHtml(null), "");
});

test("copying the debug log uses the full text and does not toggle the panel", () => {
    const calls = [];
    const event = { stopPropagation: () => calls.push("stop") };
    const button = { attrs: {}, setAttribute(name, value) { this.attrs[name] = value; } };
    const pre = { textContent: "line 1\nline 2" };
    assert.equal(onDebugLogCopyClick(event, button, pre), "line 1\nline 2");
    assert.deepEqual(calls, ["stop"]);
    assert.equal(button.attrs["data-clipboard-text"], "line 1\nline 2");
    assert.equal(onDebugLogCopyClick(event, button, null), "");
    assert.equal(onDebugLogCopyClick(event, button, { textContent: "" }), "");
});
