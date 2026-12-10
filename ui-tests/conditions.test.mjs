import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

import {
    asTree,
    compileCondition,
    conditionProblems,
    describeCondition,
    earlierSteps,
    literal,
    parseCondition,
    referencedSteps,
    typedValue,
    whenToJinja,
} from "../nautobot_workflow_engine/static/nautobot_workflow_engine/js/shared/conditions.js";

// Shared with nautobot_workflow_engine/tests/test_condition_builder.py, so both compilers agree.
const vectors = JSON.parse(readFileSync(new URL("../nautobot_workflow_engine/tests/fixtures/condition_vectors.json", import.meta.url), "utf8"));

test("every shared vector compiles to the same Jinja as the Python compiler", () => {
    for (const { tree, jinja } of [...vectors.round_trip, ...vectors.compile_only]) {
        assert.equal(compileCondition(tree), jinja, JSON.stringify(tree));
    }
});

test("every shared vector parses back to its tree (lossless round trip)", () => {
    for (const { tree, jinja } of vectors.round_trip) {
        assert.deepEqual(parseCondition(jinja), tree, jinja);
        assert.equal(compileCondition(parseCondition(jinja)), jinja);
    }
    for (const { tree, jinja } of vectors.parse_equivalent) {
        assert.deepEqual(parseCondition(jinja), tree, jinja);
    }
});

test("Jinja the builder can't show losslessly stays Jinja", () => {
    for (const text of vectors.advanced) assert.equal(parseCondition(text), null, text);
    assert.equal(parseCondition('{{ results.a is defined and results.b.status == "success" }}'), null);
    assert.equal(parseCondition("{{ inputs.a and inputs.b }}"), null);
});

test("invalid trees don't compile and say where", () => {
    for (const { tree, pointer } of vectors.invalid) {
        const problems = conditionProblems(tree);
        assert.ok(problems.length, JSON.stringify(tree));
        assert.equal(problems[0].path, pointer, JSON.stringify(tree));
        assert.equal(compileCondition(tree), null);
    }
});

test("conditions the old single-row builder wrote are still understood", () => {
    assert.deepEqual(parseCondition("{{ inputs.wait }}"), { var: "inputs.wait", op: "is_true" });
    assert.deepEqual(parseCondition('{{ inputs.mode != "soft" }}'), { var: "inputs.mode", op: "not_equals", value: "soft" });
    assert.deepEqual(parseCondition('{{ results.check is defined and results.check.status == "skipped" }}'), { var: "results.check.status", op: "equals", value: "skipped" });
    assert.deepEqual(referencedSteps('{{ results["check-device"] is defined and results["check-device"].status == "failed" }}'), ["check-device"]);
});

test("whenToJinja passes strings through and compiles trees", () => {
    assert.equal(whenToJinja("{{ inputs.a | upper }}"), "{{ inputs.a | upper }}");
    assert.equal(whenToJinja({ var: "inputs.a", op: "is_true" }), "{{ inputs.a }}");
    assert.equal(whenToJinja(""), "");
    assert.deepEqual(asTree({ var: "inputs.a", op: "is_true" }), { var: "inputs.a", op: "is_true" });
    assert.equal(asTree("{{ inputs.a | upper }}"), null);
});

test("structured conditions list the steps they read", () => {
    const tree = { any: [{ var: "results.check.status", op: "equals", value: "failed" }, { all: [{ var: "results.ping.return_value.ok", op: "is_true" }] }] };
    assert.deepEqual(referencedSteps(tree), ["check", "ping"]);
});

test("plain words", () => {
    const label = (kind, key) => ({ mode: "Mode", check: "Check device" })[key] || key;
    assert.equal(describeCondition({ var: "inputs.mode", op: "equals", value: "soft" }, label), "“Mode” is soft");
    assert.equal(describeCondition({ var: "results.check.status", op: "equals", value: "failed" }, label), "“Check device” failed");
    assert.equal(
        describeCondition({ all: [{ var: "inputs.mode", op: "in", value: ["a", "b"] }, { var: "inputs.wait", op: "is_true" }] }, label),
        "“Mode” is one of a, b and “wait” is Yes",
    );
    assert.equal(describeCondition({ any: [{ var: "inputs.a", op: "is_true" }, { var: "inputs.b", op: "is_true" }, { var: "inputs.c", op: "is_true" }] }), "any of 3 conditions are met");
});

test("literals and typed values", () => {
    assert.equal(literal(5), "5");
    assert.equal(literal("5"), '"5"');
    assert.equal(literal("say \"hi\""), '"say \\"hi\\""');
    assert.equal(typedValue("5"), 5);
    assert.equal(typedValue("true"), true);
    assert.equal(typedValue("up"), "up");
});

test("only steps that run earlier are offered", () => {
    const actions = {
        pre: [{ name: "check", label: "Check" }],
        main: [{ name: "reboot" }, { name: "wait" }],
        post: [{ name: "note" }],
    };
    assert.deepEqual(earlierSteps(actions, "pre", 0), []);
    assert.deepEqual(earlierSteps(actions, "main", 1).map((row) => row.key), ["check", "reboot"]);
    assert.deepEqual(earlierSteps(actions, "post", 0).map((row) => row.key), ["check", "reboot", "wait"]);
    assert.deepEqual(earlierSteps(actions, "main", 0).map((row) => row.key), ["check"]);
});
