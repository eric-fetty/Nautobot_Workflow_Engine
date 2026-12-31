import test from "node:test";
import assert from "node:assert/strict";
import { evaluateCondition } from "../nautobot_workflow_engine/static/nautobot_workflow_engine/js/shared/conditions.js";

test("evaluateCondition supports all/any and operators on inputs", () => {
    const cond = {
        all: [
            { var: "inputs.configure_vlan", op: "is_true" },
            {
                any: [
                    { var: "inputs.mode", op: "equals", value: "trunk" },
                    { var: "inputs.vlan_id", op: "gte", value: 100 },
                ],
            },
        ],
    };
    assert.equal(evaluateCondition(cond, { configure_vlan: true, mode: "trunk", vlan_id: 10 }), true);
    assert.equal(evaluateCondition(cond, { configure_vlan: true, mode: "access", vlan_id: 200 }), true);
    assert.equal(evaluateCondition(cond, { configure_vlan: true, mode: "access", vlan_id: 10 }), false);
    assert.equal(evaluateCondition(cond, { configure_vlan: false, mode: "trunk", vlan_id: 200 }), false);
});
