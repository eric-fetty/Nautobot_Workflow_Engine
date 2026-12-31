import { readFileSync } from "node:fs";
import { diffInputs } from "../nautobot_workflow_engine/static/nautobot_workflow_engine/js/builder/diff_summary.js";
import test from "node:test";
import assert from "node:assert/strict";
import { evaluateCondition } from "../nautobot_workflow_engine/static/nautobot_workflow_engine/js/shared/conditions.js";

test("evaluateCondition supports input group visibility rules", () => {
    const allRule = {
        all: [
            { var: "inputs.configure_vlan", op: "is_true" },
            { var: "inputs.env", op: "equals", value: "prod" },
        ],
    };
    assert.equal(evaluateCondition(allRule, { configure_vlan: true, env: "prod" }), true);
    assert.equal(evaluateCondition(allRule, { configure_vlan: true, env: "dev" }), false);
    assert.equal(evaluateCondition(allRule, { configure_vlan: false, env: "prod" }), false);

    const anyRule = {
        any: [
            { var: "inputs.role", op: "in", value: ["core", "edge"] },
            { var: "inputs.override", op: "is_true" },
        ],
    };
    assert.equal(evaluateCondition(anyRule, { role: "access", override: false }), false);
    assert.equal(evaluateCondition(anyRule, { role: "edge", override: false }), true);
    assert.equal(evaluateCondition(anyRule, { role: "access", override: true }), true);
});

import fs from "node:fs";
import path from "node:path";

test("studio.js defines all input-group helpers it calls and has no stale isInputSection refs", () => {
    const src = fs.readFileSync(
        path.resolve("nautobot_workflow_engine/static/nautobot_workflow_engine/js/builder/studio.js"),
        "utf8",
    );
    assert.ok(src.includes("function isInputGroup("), "isInputGroup must be defined");
    assert.ok(src.includes("function allInputs("), "allInputs must be defined");
    assert.ok(src.includes("function resolveInputRef("), "resolveInputRef must be defined");
    assert.equal(src.includes("isInputSection"), false, "stale isInputSection reference found");
});


test("diffInputs tracks moved inputs and group lifecycle without undefined", () => {
    const oldInputs = [
        { key: "device", label: "Device", type: "object" },
        { key: "vlan", label: "VLAN", type: "integer" },
    ];
    const newInputs = [
        { key: "device", label: "Device", type: "object" },
        { type: "group", title: "VLAN options", when: { device: "sw1" }, inputs: [{ key: "vlan", label: "VLAN", type: "integer" }] },
    ];
    const changes = diffInputs(oldInputs, newInputs).map((c) => c[1]);
    assert.ok(changes.some((m) => m.includes("Added group 'VLAN options'")), `missing added group: ${changes}`);
    assert.ok(changes.some((m) => m.includes("Moved field VLAN into group 'VLAN options'")), `missing moved field: ${changes}`);
    assert.ok(!changes.some((m) => m.includes("Removed field VLAN")), `should not flag moved field as removed: ${changes}`);
    assert.ok(!changes.some((m) => m.includes("undefined")), `must never contain undefined: ${changes}`);

    const renamed = [
        { key: "device", label: "Device", type: "object" },
        { type: "group", title: "Network options", when: { device: "sw2" }, inputs: [{ key: "vlan", label: "VLAN", type: "integer" }] },
    ];
    const renameChanges = diffInputs(newInputs, renamed).map((c) => c[1]);
    assert.ok(renameChanges.some((m) => m.includes("Renamed group 'VLAN options' to 'Network options'")));
    assert.ok(renameChanges.some((m) => m.includes("Group 'Network options': visibility condition changed")));
});

test("studio.js delegated input handlers use resolveInputRef instead of flat payload.inputs[Number(...)]", () => {
    const src = readFileSync(new URL("../nautobot_workflow_engine/static/nautobot_workflow_engine/js/builder/studio.js", import.meta.url), "utf8");
    assert.equal(src.includes("const input = payload.inputs[Number(node.dataset.index)]"), false);
    assert.equal(src.includes("payload.inputs[Number(node.dataset.index)]."), false);
});


test("diffInputs recognizes canonical { group, inputs } objects without flagging moved inputs as removed", () => {
    const published = [
        { key: "device", label: "Device", type: "object" },
        { key: "vlan", label: "VLAN", type: "integer" },
    ];
    const draft = [
        { key: "device", label: "Device", type: "object" },
        { group: "VLAN options", when: null, inputs: [{ key: "vlan", label: "VLAN", type: "integer" }] },
    ];
    const msgs = diffInputs(published, draft).map((c) => c[1]);
    assert.ok(msgs.some((m) => m.includes("Added group 'VLAN options'")), `got: ${msgs}`);
    assert.ok(msgs.some((m) => m.includes("Moved field VLAN into group 'VLAN options'")), `got: ${msgs}`);
    assert.ok(!msgs.some((m) => m.includes("Removed field VLAN")), `must not flag moved field as removed: ${msgs}`);
});
