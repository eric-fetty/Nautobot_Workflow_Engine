import { diffSteps } from "../nautobot_workflow_engine/static/nautobot_workflow_engine/js/builder/diff_summary.js";
import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";

test("studio.js defines all action-block and input-group helpers it calls", () => {
    const src = fs.readFileSync(
        path.resolve("nautobot_workflow_engine/static/nautobot_workflow_engine/js/builder/studio.js"),
        "utf8",
    );
    for (const fn of ["isInputGroup", "allInputs", "resolveInputRef", "isActionBlock", "resolveStepRef"]) {
        assert.ok(src.includes(`function ${fn}(`), `${fn} must be defined in studio.js`);
    }
});


test("diffSteps tracks moved steps and block lifecycle without undefined", () => {
    const oldActions = { pre: [], main: [{ name: "reboot", label: "Reboot device", script: "a.py" }], post: [] };
    const newActions = {
        pre: [],
        main: [{ type: "block", title: "Maintenance", when: "{{ inputs.confirm }}", steps: [{ name: "reboot", label: "Reboot device", script: "a.py" }] }],
        post: [],
    };
    const changes = diffSteps(oldActions, newActions).map((c) => c[1]);
    assert.ok(changes.some((m) => m.includes("Added block 'Maintenance'")), `missing added block: ${changes}`);
    assert.ok(changes.some((m) => m.includes("Moved step Reboot device into block 'Maintenance'")), `missing moved step: ${changes}`);
    assert.ok(!changes.some((m) => m.includes("Removed step")), `should not flag moved step as removed: ${changes}`);
    assert.ok(!changes.some((m) => m.includes("undefined")), `must never contain undefined: ${changes}`);

    const renamed = {
        pre: [],
        main: [{ type: "block", title: "Reboot window", when: "{{ inputs.force }}", steps: [{ name: "reboot", label: "Reboot device", script: "b.py" }] }],
        post: [],
    };
    const rChanges = diffSteps(newActions, renamed).map((c) => c[1]);
    assert.ok(rChanges.some((m) => m.includes("Renamed block 'Maintenance' to 'Reboot window'")));
    assert.ok(rChanges.some((m) => m.includes("Block 'Reboot window': condition changed")));
    assert.ok(rChanges.some((m) => m.includes("Reboot device: the script changed")));
});


test("diffSteps recognizes canonical { block, steps } objects without flagging moved steps as removed", () => {
    const oldActions = { pre: [], main: [{ name: "reboot", label: "Reboot device", script: "a.py" }], post: [] };
    const newActions = { pre: [], main: [{ block: "Maintenance", when: null, steps: [{ name: "reboot", label: "Reboot device", script: "a.py" }] }], post: [] };
    const msgs = diffSteps(oldActions, newActions).map((c) => c[1]);
    assert.ok(msgs.some((m) => m.includes("Added block 'Maintenance'")), `got: ${msgs}`);
    assert.ok(msgs.some((m) => m.includes("Moved step Reboot device into block 'Maintenance'")), `got: ${msgs}`);
    assert.ok(!msgs.some((m) => m.includes("Removed step")), `must not flag moved step as removed: ${msgs}`);
});
