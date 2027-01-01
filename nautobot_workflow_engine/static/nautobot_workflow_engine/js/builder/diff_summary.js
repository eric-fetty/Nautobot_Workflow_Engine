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
