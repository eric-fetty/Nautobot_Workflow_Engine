/**
 * Pure Review/Publish change summary helpers for inputs (flattening through 1-level groups).
 */

function isGroup(item) {
    return Boolean(item && typeof item === "object" && (("group" in item && !item.key) || ((item.type === "group" || item.type === "section") && Array.isArray(item.inputs))));
}

function groupName(grp) {
    return (grp && (grp.group || grp.title || grp.label || grp.key)) || "Untitled group";
}

function flattenInputs(list) {
    const map = new Map();
    const groups = [];
    (list || []).forEach((item, idx) => {
        if (isGroup(item)) {
            const title = groupName(item);
            const id = item.key || `__grp_${idx}`;
            groups.push({ id, title, key: item.key || "", when: JSON.stringify(item.when ?? item.show_if ?? null), raw: item });
            (item.inputs || []).forEach((child) => {
                if (child && child.key) map.set(child.key, { input: child, groupTitle: title, groupId: id });
            });
        } else if (item && item.key) {
            map.set(item.key, { input: item, groupTitle: null, groupId: null });
        }
    });
    return { map, groups };
}

export function diffInputs(oldList, newList) {
    const out = [];
    const oldFlat = flattenInputs(oldList);
    const newFlat = flattenInputs(newList);

    // Match groups by key first, then by exact title, then by shared child keys
    const matchedOldGroupIdx = new Set();
    const matchedNewGroupIdx = new Set();
    const groupPairs = [];

    newFlat.groups.forEach((ng, ni) => {
        let oi = -1;
        if (ng.key) oi = oldFlat.groups.findIndex((og, idx) => !matchedOldGroupIdx.has(idx) && og.key && og.key === ng.key);
        if (oi === -1) oi = oldFlat.groups.findIndex((og, idx) => !matchedOldGroupIdx.has(idx) && og.title === ng.title);
        if (oi === -1) {
            const newChildKeys = new Set((ng.raw.inputs || []).map((c) => c && c.key).filter(Boolean));
            if (newChildKeys.size) {
                oi = oldFlat.groups.findIndex((og, idx) => !matchedOldGroupIdx.has(idx) && (og.raw.inputs || []).some((c) => c && newChildKeys.has(c.key)));
            }
        }
        if (oi !== -1) {
            matchedOldGroupIdx.add(oi);
            matchedNewGroupIdx.add(ni);
            groupPairs.push([oldFlat.groups[oi], ng]);
        }
    });

    newFlat.groups.forEach((ng, ni) => {
        if (!matchedNewGroupIdx.has(ni)) out.push(["+", `Added group '${ng.title}'`]);
    });
    oldFlat.groups.forEach((og, oi) => {
        if (!matchedOldGroupIdx.has(oi)) out.push(["−", `Removed group '${og.title}'`]);
    });
    groupPairs.forEach(([og, ng]) => {
        if (og.title !== ng.title) out.push(["~", `Renamed group '${og.title}' to '${ng.title}'`]);
        if (og.when !== ng.when) out.push(["~", `Group '${ng.title}': visibility condition changed`]);
    });

    // Inputs flattened through groups, matched by key
    newFlat.map.forEach((entry, key) => {
        const prev = oldFlat.map.get(key);
        const label = entry.input.label || key;
        if (!prev) {
            out.push(["+", `New field ${label}`]);
        } else if (prev.groupTitle !== entry.groupTitle) {
            // Skip move message if the group itself was merely renamed and the input stayed in the same group
            const sameRenamedGroup = groupPairs.some(([og, ng]) => og.id === prev.groupId && ng.id === entry.groupId);
            if (!sameRenamedGroup) {
                if (!prev.groupTitle && entry.groupTitle) {
                    out.push(["~", `Moved field ${label} into group '${entry.groupTitle}'`]);
                } else if (prev.groupTitle && !entry.groupTitle) {
                    out.push(["~", `Moved field ${label} out of group '${prev.groupTitle}'`]);
                } else {
                    out.push(["~", `Moved field ${label} from group '${prev.groupTitle}' to '${entry.groupTitle}'`]);
                }
            }
        }
    });
    oldFlat.map.forEach((entry, key) => {
        if (!newFlat.map.has(key)) {
            out.push(["−", `Removed field ${entry.input.label || key}`]);
        }
    });

    return out;
}

function isBlock(item) {
    return Boolean(item && typeof item === "object" && (("block" in item && !item.type) || (item.type === "block" && Array.isArray(item.steps))));
}

function blockName(blk) {
    return (blk && (blk.block || blk.title || blk.label || blk.name)) || "Untitled block";
}

function flattenPhaseSteps(list, phase) {
    const map = new Map();
    const blocks = [];
    (list || []).forEach((item, idx) => {
        if (isBlock(item)) {
            const title = blockName(item);
            const id = item.name || `__blk_${phase}_${idx}`;
            blocks.push({ id, title, name: item.name || "", when: JSON.stringify(item.when ?? null), raw: item });
            (item.steps || []).forEach((step) => {
                if (step && step.name) map.set(step.name, { step, phase, blockTitle: title, blockId: id });
            });
        } else if (item && item.name) {
            map.set(item.name, { step: item, phase, blockTitle: null, blockId: null });
        }
    });
    return { map, blocks };
}

export function diffSteps(oldActions, newActions, phases = ["pre", "main", "post"]) {
    const out = [];
    const oldAll = new Map();
    const newAll = new Map();
    const renamedBlockPairs = [];

    phases.forEach((phase) => {
        const oldFlat = flattenPhaseSteps((oldActions || {})[phase] || [], phase);
        const newFlat = flattenPhaseSteps((newActions || {})[phase] || [], phase);
        oldFlat.map.forEach((v, k) => oldAll.set(k, v));
        newFlat.map.forEach((v, k) => newAll.set(k, v));

        const matchedOld = new Set();
        const matchedNew = new Set();
        const pairs = [];
        newFlat.blocks.forEach((nb, ni) => {
            let oi = -1;
            if (nb.name) oi = oldFlat.blocks.findIndex((ob, idx) => !matchedOld.has(idx) && ob.name && ob.name === nb.name);
            if (oi === -1) oi = oldFlat.blocks.findIndex((ob, idx) => !matchedOld.has(idx) && ob.title === nb.title);
            if (oi === -1) {
                const newNames = new Set((nb.raw.steps || []).map((s) => s && s.name).filter(Boolean));
                if (newNames.size) {
                    oi = oldFlat.blocks.findIndex((ob, idx) => !matchedOld.has(idx) && (ob.raw.steps || []).some((s) => s && newNames.has(s.name)));
                }
            }
            if (oi !== -1) {
                matchedOld.add(oi);
                matchedNew.add(ni);
                pairs.push([oldFlat.blocks[oi], nb]);
                renamedBlockPairs.push([oldFlat.blocks[oi], nb]);
            }
        });
        newFlat.blocks.forEach((nb, ni) => {
            if (!matchedNew.has(ni)) out.push(["+", `Added block '${nb.title}'`]);
        });
        oldFlat.blocks.forEach((ob, oi) => {
            if (!matchedOld.has(oi)) out.push(["−", `Removed block '${ob.title}'`]);
        });
        pairs.forEach(([ob, nb]) => {
            if (ob.title !== nb.title) out.push(["~", `Renamed block '${ob.title}' to '${nb.title}'`]);
            if (ob.when !== nb.when) out.push(["~", `Block '${nb.title}': condition changed`]);
        });
    });

    newAll.forEach((entry, name) => {
        const prev = oldAll.get(name);
        const label = entry.step.label || name;
        if (!prev) {
            out.push(["+", `New step ${label}`]);
            return;
        }
        if (prev.blockTitle !== entry.blockTitle) {
            const sameRenamed = renamedBlockPairs.some(([ob, nb]) => ob.id === prev.blockId && nb.id === entry.blockId);
            if (!sameRenamed) {
                if (!prev.blockTitle && entry.blockTitle) {
                    out.push(["~", `Moved step ${label} into block '${entry.blockTitle}'`]);
                } else if (prev.blockTitle && !entry.blockTitle) {
                    out.push(["~", `Moved step ${label} out of block '${prev.blockTitle}'`]);
                } else {
                    out.push(["~", `Moved step ${label} from block '${prev.blockTitle}' to '${entry.blockTitle}'`]);
                }
            }
        }
        if ((prev.step.script || "") !== (entry.step.script || "")) {
            out.push(["~", `${label}: the script changed`]);
        }
        if ((prev.step.template_id || "") !== (entry.step.template_id || "") && entry.step.type === "awx") {
            out.push(["~", `${label}: the AWX template changed`]);
        }
    });
    oldAll.forEach((entry, name) => {
        if (!newAll.has(name)) {
            out.push(["−", `Removed step ${entry.step.label || name}`]);
        }
    });

    return out;
}
