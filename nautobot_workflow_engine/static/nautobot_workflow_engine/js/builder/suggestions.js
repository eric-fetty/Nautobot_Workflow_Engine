/**
 * Smart dependent-choice suggestions for object-lookup inputs.
 *
 * Inspects earlier object inputs and the current model's filterable foreign keys
 * (from filter_fields_for_model) to offer at most one subtle inline suggestion.
 */

function normModel(model) {
    return String(model || "").trim().toLowerCase();
}

export function suggestionId(input, index, fieldKey, parentKey) {
    return `${input && input.key ? input.key : index}:${fieldKey}:${parentKey}`;
}

/**
 * Return at most one suggestion linking `inputs[index]` to a preceding object input,
 * or null when no real relationship exists, a filter is already present, or dismissed.
 */
export function findInputSuggestion(inputs, index, modelFields, dismissed = new Set()) {
    const list = Array.isArray(inputs) ? inputs : [];
    const input = list[index];
    if (!input || (input.type !== "object" && input.type !== "multiobject")) return null;
    if (!input.model || input.filter_mode === "jinja") return null;

    const fields = (modelFields && modelFields[input.model]) || [];
    const relFields = fields.filter((field) => field && field.kind === "object" && field.related_model);
    if (!relFields.length) return null;

    const rows = Array.isArray(input.filter_rows) ? input.filter_rows : [];
    const usedInputs = new Set(rows.filter((row) => row && row.source === "input" && row.input).map((row) => row.input));
    const usedFields = new Set(rows.filter((row) => row && row.field).map((row) => row.field));

    for (let i = index - 1; i >= 0; i -= 1) {
        const earlier = list[i];
        if (!earlier || !earlier.key || !earlier.model) continue;
        if (earlier.type !== "object" && earlier.type !== "multiobject") continue;
        if (usedInputs.has(earlier.key)) continue;

        const targetModel = normModel(earlier.model);
        const match = relFields.find((field) => !usedFields.has(field.key) && normModel(field.related_model) === targetModel);
        if (!match) continue;

        const id = suggestionId(input, index, match.key, earlier.key);
        if (dismissed && typeof dismissed.has === "function" && dismissed.has(id)) continue;

        return {
            id,
            fieldKey: match.key,
            fieldLabel: match.label || match.key,
            parentKey: earlier.key,
            parentLabel: earlier.label || earlier.key,
            op: earlier.type === "multiobject" ? "is one of" : "is",
        };
    }
    return null;
}

/**
 * Apply an accepted suggestion using the exact same filter_rows and depends_on shape
 * that the visual filter builder writes.
 */
export function applyInputSuggestion(input, suggestion) {
    if (!input || !suggestion) return false;
    input.filter_rows = Array.isArray(input.filter_rows) ? input.filter_rows : [];
    input.filter_rows.push({
        field: suggestion.fieldKey,
        op: suggestion.op || "is",
        source: "input",
        input: suggestion.parentKey,
        value: "",
    });
    input.depends_on = Array.isArray(input.depends_on) ? input.depends_on : [];
    if (!input.depends_on.includes(suggestion.parentKey)) {
        input.depends_on.push(suggestion.parentKey);
    }
    return true;
}
