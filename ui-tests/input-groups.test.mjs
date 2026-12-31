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
