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
