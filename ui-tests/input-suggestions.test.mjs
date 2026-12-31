import test from "node:test";
import assert from "node:assert/strict";
import { applyInputSuggestion, findInputSuggestion } from "../nautobot_workflow_engine/static/nautobot_workflow_engine/js/builder/suggestions.js";

const MODEL_FIELDS = {
    "dcim.interface": [
        { key: "device", label: "Device", kind: "object", related_model: "dcim.Device" },
        { key: "status", label: "Status", kind: "choice", related_model: "" },
    ],
    "ipam.vlan": [
        { key: "location", label: "Location", kind: "object", related_model: "dcim.Location" },
        { key: "tenant", label: "Tenant", kind: "object", related_model: "tenancy.Tenant" },
    ],
    "dcim.device": [
        { key: "location", label: "Location", kind: "object", related_model: "dcim.Location" },
    ],
};

test("suggests linking Interface to preceding Device", () => {
    const inputs = [
        { key: "device", label: "Device", type: "object", model: "dcim.device", filter_rows: [] },
        { key: "interface", label: "Interface", type: "object", model: "dcim.interface", filter_rows: [] },
    ];
    const s = findInputSuggestion(inputs, 1, MODEL_FIELDS);
    assert.ok(s);
    assert.equal(s.fieldKey, "device");
    assert.equal(s.parentKey, "device");
    assert.equal(s.op, "is");
});

test("uses 'is one of' when parent input is multiobject", () => {
    const inputs = [
        { key: "devices", label: "Devices", type: "multiobject", model: "dcim.device", filter_rows: [] },
        { key: "interface", label: "Interface", type: "object", model: "dcim.interface", filter_rows: [] },
    ];
    const s = findInputSuggestion(inputs, 1, MODEL_FIELDS);
    assert.ok(s);
    assert.equal(s.op, "is one of");
});

test("prefers the closest preceding matching object input", () => {
    const inputs = [
        { key: "site_a", label: "Primary Location", type: "object", model: "dcim.location", filter_rows: [] },
        { key: "site_b", label: "Target Location", type: "object", model: "dcim.location", filter_rows: [] },
        { key: "vlan", label: "VLAN", type: "object", model: "ipam.vlan", filter_rows: [] },
    ];
    const s = findInputSuggestion(inputs, 2, MODEL_FIELDS);
    assert.equal(s.parentKey, "site_b");
});

test("returns null when already filtered or in jinja mode, and re-evaluates live after delete and re-add", () => {
    const inputs = [
        { key: "device", label: "Device", type: "object", model: "dcim.device", filter_rows: [] },
        { key: "interface", label: "Interface", type: "object", model: "dcim.interface", filter_rows: [] },
    ];
    const s = findInputSuggestion(inputs, 1, MODEL_FIELDS);
    assert.ok(s);

    inputs[1].filter_mode = "jinja";
    assert.equal(findInputSuggestion(inputs, 1, MODEL_FIELDS), null);

    inputs[1].filter_mode = "visual";
    applyInputSuggestion(inputs[1], s);
    assert.deepEqual(inputs[1].depends_on, ["device"]);
    assert.equal(inputs[1].filter_rows.length, 1);
    assert.equal(findInputSuggestion(inputs, 1, MODEL_FIELDS), null);

    // Deleting and re-adding the input immediately restores the live suggestion
    inputs.pop();
    inputs.push({ key: "interface", label: "Interface", type: "object", model: "dcim.interface", filter_rows: [] });
    const readded = findInputSuggestion(inputs, 1, MODEL_FIELDS);
    assert.ok(readded);
    assert.equal(readded.parentKey, "device");
});
