/**
 * Step conditions ("Run only if …"): a structured rule tree <-> the Jinja a step's `when` runs.
 *
 * Browser twin of nautobot_workflow_engine/conditions.py. Both are checked against
 * nautobot_workflow_engine/tests/fixtures/condition_vectors.json, so they compile identically.
 *
 *   rule:  { var: "inputs.mode", op: "equals", value: "soft" }
 *   group: { all: [node, …] }  or  { any: [node, …] }
 *
 * compileCondition(tree) writes the Jinja. parseCondition(text) goes back only when that is
 * lossless (the text is exactly what compileCondition writes, ignoring spacing and quote style);
 * anything else returns null and stays in the Jinja editor.
 */

export const TRUTHY = ["true", "1", "yes", "on", "y"];
export const STATUSES = ["success", "failed", "skipped"];

/** op -> what value it takes: "scalar", "list", "number" or "none". */
export const OPERATORS = {
    equals: "scalar",
    not_equals: "scalar",
    in: "list",
    not_in: "list",
    contains: "scalar",
    not_contains: "scalar",
    is_empty: "none",
    is_not_empty: "none",
    gt: "number",
    gte: "number",
    lt: "number",
    lte: "number",
    is_true: "none",
    is_false: "none",
};

/** Labels the builder shows for each op. */
export const OP_LABELS = {
    equals: "is",
    not_equals: "is not",
    in: "is one of",
    not_in: "is not one of",
    contains: "contains",
    not_contains: "doesn’t contain",
    is_empty: "is empty",
    is_not_empty: "is not empty",
    gt: ">",
    gte: "≥",
    lt: "<",
    lte: "≤",
    is_true: "is true",
    is_false: "is false",
};

const COMPARE = { gt: ">", gte: ">=", lt: "<", lte: "<=" };
const COMPARE_BACK = Object.fromEntries(Object.entries(COMPARE).map(([op, symbol]) => [symbol, op]));
const IDENT = /^[A-Za-z_][A-Za-z0-9_]*$/;
const SEGMENT = /^[^.\s[\]"'{}]+$/;
const RESERVED = new Set(["and", "or", "not", "in", "is", "if", "else", "true", "false", "none", "True", "False", "None"]);
const TRUTHY_LIST = `[${TRUTHY.map((item) => JSON.stringify(item)).join(", ")}]`;
const MAX_DEPTH = 4;

export function isStructured(when) {
    return Boolean(when) && typeof when === "object" && !Array.isArray(when);
}

export function splitVar(variable) {
    if (typeof variable !== "string" || !variable || variable !== variable.trim()) return null;
    const parts = variable.split(".");
    return parts.every((part) => SEGMENT.test(part)) ? parts : null;
}

export function varExpression(parts) {
    let text = parts[0];
    for (const part of parts.slice(1)) {
        text += IDENT.test(part) && !RESERVED.has(part) ? `.${part}` : `[${JSON.stringify(String(part))}]`;
    }
    return text;
}

export function stepRef(key) {
    return varExpression(["results", key]);
}

/** A JSON value as a Jinja literal. */
export function literal(value) {
    if (value === true) return "true";
    if (value === false) return "false";
    if (value === null || value === undefined) return "none";
    if (typeof value === "number" && Number.isFinite(value)) return String(value);
    if (Array.isArray(value)) return `[${value.map(literal).join(", ")}]`;
    return JSON.stringify(String(value));
}

/** What a typed value box means: true/false, a number, or text. */
export function typedValue(text) {
    if (text === true || text === false || typeof text === "number") return text;
    const raw = String(text ?? "").trim();
    if (raw === "true") return true;
    if (raw === "false") return false;
    if (/^-?\d+(\.\d+)?$/.test(raw)) return Number(raw);
    return String(text ?? "");
}

/* ------------------------------------------------------------------ compile */

/** Compile a structured condition to Jinja ("" for none). Returns null when it is incomplete. */
export function compileCondition(node) {
    if (!node || (isStructured(node) && !Object.keys(node).length)) return "";
    if (conditionProblems(node).length) return null;
    return `{{ ${compileNode(node, true)[0]} }}`;
}

/** The Jinja a step's `when` runs as: strings pass through, a structured condition compiles. */
export function whenToJinja(when) {
    if (isStructured(when)) return compileCondition(when) ?? "";
    return when ? String(when) : "";
}

function compileNode(node, top = false) {
    if ("var" in node) return compileRule(node, top);
    const kind = "all" in node ? "all" : "any";
    const children = node[kind];
    if (children.length === 1) return compileNode(children[0], top);
    const parts = children.map((child) => {
        const [text, compound] = compileNode(child);
        return compound ? `(${text})` : text;
    });
    return [parts.join(kind === "all" ? " and " : " or "), true];
}

function guards(parts) {
    if (parts[0] !== "results" || parts.length < 2) return [];
    const ref = varExpression(parts.slice(0, 2));
    const out = [`${ref} is defined`];
    if (parts.length >= 4 && parts[2] === "return_value") out.push(`${ref}.return_value is mapping`);
    return out;
}

function compileRule(rule, top) {
    const parts = splitVar(rule.var);
    const x = varExpression(parts);
    const { op, value } = rule;
    let core;
    if (op === "equals") core = `${x} == ${literal(value)}`;
    else if (op === "not_equals") core = `${x} != ${literal(value)}`;
    else if (op === "in") core = `${x} in ${literal(value)}`;
    else if (op === "not_in") core = `${x} not in ${literal(value)}`;
    else if (op === "contains") core = `${x} is iterable and ${literal(value)} in ${x}`;
    else if (op === "not_contains") core = `not (${x} is iterable and ${literal(value)} in ${x})`;
    else if (op === "is_empty" || op === "is_not_empty") {
        const empty = `(${x} is not defined or ${x} is none or (${x} is sequence and ${x}|length == 0))`;
        core = op === "is_empty" ? empty : `not ${empty}`;
    } else if (COMPARE[op]) core = `${x} is number and ${x} ${COMPARE[op]} ${literal(value)}`;
    else if (op === "is_true") core = top ? x : `${x}|string|lower in ${TRUTHY_LIST}`;
    else core = `${x}|string|lower not in ${TRUTHY_LIST}`;
    const guard = guards(parts);
    const compound = guard.length > 0 || op === "contains" || Boolean(COMPARE[op]);
    return [[...guard, core].join(" and "), compound];
}

/* ------------------------------------------------------------------ problems */

function scalar(value) {
    return value === null || typeof value === "string" || typeof value === "boolean" || (typeof value === "number" && Number.isFinite(value));
}

/**
 * What still needs fixing before a tree compiles, as [{ path, message }]. The server checks
 * the same things (plus references) and is the authority; this keeps the builder honest.
 */
export function conditionProblems(node, path = "", depth = 1) {
    if (!isStructured(node)) return [{ path, message: "A condition must be a rule or a group." }];
    const group = ["all", "any"].filter((key) => key in node);
    if (group.length) {
        const kind = group[0];
        if (group.length > 1 || Object.keys(node).length > 1) return [{ path, message: "A group has exactly one key, all or any." }];
        const children = node[kind];
        if (!Array.isArray(children) || !children.length) return [{ path: `${path}/${kind}`, message: "Add at least one rule." }];
        if (depth >= MAX_DEPTH && children.some((child) => isStructured(child) && ("all" in child || "any" in child))) {
            return [{ path: `${path}/${kind}`, message: `Groups can nest ${MAX_DEPTH} levels deep.` }];
        }
        return children.flatMap((child, index) => conditionProblems(child, `${path}/${kind}/${index}`, depth + 1));
    }
    if (!("var" in node)) return [{ path, message: "Add var (a rule) or all/any (a group)." }];
    const problems = [];
    const extra = Object.keys(node).filter((key) => !["var", "op", "value"].includes(key));
    if (extra.length) problems.push({ path: `${path}/${extra[0]}`, message: `A rule only has var, op and value. Remove ${extra.join(", ")}.` });
    const parts = splitVar(node.var);
    if (!parts || !["inputs", "results"].includes(parts[0]) || parts.length < 2) {
        problems.push({ path: `${path}/var`, message: "Choose what to check." });
    } else if (parts[0] === "results" && (parts.length < 3 || !["status", "return_value", "error"].includes(parts[2]) || (parts[2] !== "return_value" && parts.length > 3))) {
        problems.push({ path: `${path}/var`, message: "Check a step’s status, error or output." });
    }
    const kind = OPERATORS[node.op];
    if (!kind) return [...problems, { path: `${path}/op`, message: "Choose a comparison." }];
    const value = node.value;
    const has = "value" in node;
    if (kind === "none" && has && value !== null && value !== undefined) problems.push({ path: `${path}/value`, message: "This comparison takes no value." });
    if (kind === "scalar" && (!has || !scalar(value) || (value === null && node.op.includes("contains")))) problems.push({ path: `${path}/value`, message: "Enter a value." });
    if (kind === "number" && (typeof value !== "number" || !Number.isFinite(value))) problems.push({ path: `${path}/value`, message: "Enter a number." });
    if (kind === "list") {
        if (!Array.isArray(value) || !value.length) problems.push({ path: `${path}/value`, message: "Enter one or more values." });
        else {
            const bad = value.findIndex((item) => item === null || !scalar(item));
            if (bad >= 0) problems.push({ path: `${path}/value/${bad}`, message: "List items must be text, numbers or true/false." });
        }
    }
    if (!problems.length && parts && parts[0] === "results" && parts[2] === "status") {
        const values = Array.isArray(value) ? value : [value];
        if (values.some((item) => !STATUSES.includes(item))) problems.push({ path: `${path}/value`, message: "A step status is success, failed or skipped." });
    }
    return problems;
}

/* ------------------------------------------------------------------ parse */

const TOKEN = /\s*(?:(\{\{)|(\}\})|("(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')|(\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)|([A-Za-z_][A-Za-z0-9_]*)|(==|!=|>=|<=|[<>()[\],.|-]))/y;
const ESCAPES = { n: "\n", t: "\t", r: "\r", b: "\b", f: "\f", "\\": "\\", '"': '"', "'": "'", "/": "/" };
const NAME_ALIASES = { True: "true", False: "false", None: "none" };

function unescape(body) {
    let out = "";
    for (let index = 0; index < body.length; index += 1) {
        const char = body[index];
        if (char !== "\\") {
            out += char;
            continue;
        }
        const next = body[index + 1];
        if (next in ESCAPES) {
            out += ESCAPES[next];
            index += 1;
        } else if (next === "u" && /^[0-9a-fA-F]{4}$/.test(body.slice(index + 2, index + 6))) {
            out += String.fromCharCode(parseInt(body.slice(index + 2, index + 6), 16));
            index += 5;
        } else {
            return null;
        }
    }
    return out;
}

export function tokenize(text) {
    const source = String(text);
    const tokens = [];
    let position = 0;
    while (position < source.length) {
        if (!source.slice(position).trim()) break;
        TOKEN.lastIndex = position;
        const match = TOKEN.exec(source);
        if (!match) return null;
        position = TOKEN.lastIndex;
        if (match[1] || match[2]) tokens.push(["op", match[1] || match[2]]);
        else if (match[3]) {
            const value = unescape(match[3].slice(1, -1));
            if (value === null) return null;
            tokens.push(["str", value]);
        } else if (match[4]) tokens.push(["num", Number(match[4])]);
        else if (match[5]) tokens.push(["name", NAME_ALIASES[match[5]] || match[5]]);
        else tokens.push(["op", match[6]]);
    }
    return tokens;
}

function sameTokens(left, right) {
    return left.length === right.length && left.every(([kind, value], index) => kind === right[index][0] && value === right[index][1]);
}

class Parser {
    constructor(tokens) {
        this.tokens = tokens;
        this.at = 0;
    }

    peek(offset = 0) {
        return this.tokens[this.at + offset] || [null, null];
    }

    is(kind, value) {
        const [k, v] = this.peek();
        return k === kind && (value === undefined || v === value);
    }

    isAt(offset, kind, value) {
        const [k, v] = this.peek(offset);
        return k === kind && v === value;
    }

    take(kind, value) {
        const [k, v] = this.peek();
        if ((kind && k !== kind) || (value !== undefined && v !== value)) throw new Error("unexpected token");
        this.at += 1;
        return [k, v];
    }

    parseOr() {
        const items = [this.parseAnd()];
        while (this.is("name", "or")) {
            this.take();
            items.push(this.parseAnd());
        }
        return items.length === 1 ? items[0] : ["or", items];
    }

    parseAnd() {
        const items = [this.parseNot()];
        while (this.is("name", "and")) {
            this.take();
            items.push(this.parseNot());
        }
        return items.length === 1 ? items[0] : ["and", items];
    }

    parseNot() {
        if (this.is("name", "not") && !this.isAt(1, "name", "in")) {
            this.take();
            return ["not", this.parseNot()];
        }
        return this.parseCompare();
    }

    parseCompare() {
        const left = this.parseUnary();
        const [kind, value] = this.peek();
        if (kind === "op" && ["==", "!=", ">", ">=", "<", "<="].includes(value)) {
            this.take();
            return ["cmp", value, left, this.parseUnary()];
        }
        if (kind === "name" && value === "in") {
            this.take();
            return ["cmp", "in", left, this.parseUnary()];
        }
        if (kind === "name" && value === "not" && this.isAt(1, "name", "in")) {
            this.take();
            this.take();
            return ["cmp", "not in", left, this.parseUnary()];
        }
        if (kind === "name" && value === "is") {
            this.take();
            let negated = false;
            if (this.is("name", "not")) {
                this.take();
                negated = true;
            }
            return ["test", left, this.take("name")[1], negated];
        }
        return left;
    }

    parseUnary() {
        const [kind, value] = this.peek();
        if (kind === "op" && value === "(") {
            this.take();
            const inner = this.parseOr();
            this.take("op", ")");
            return inner;
        }
        if (kind === "op" && value === "[") {
            this.take();
            const items = [];
            while (!this.is("op", "]")) {
                items.push(this.parseLiteral());
                if (!this.is("op", "]")) this.take("op", ",");
            }
            this.take("op", "]");
            return ["list", items];
        }
        if (kind === "str" || kind === "num" || (kind === "op" && value === "-") || (kind === "name" && ["true", "false", "none"].includes(value))) {
            return ["lit", this.parseLiteral()];
        }
        if (kind === "name" && !["and", "or", "not", "in", "is"].includes(value)) {
            const node = ["var", this.parsePath()];
            const names = [];
            while (this.is("op", "|")) {
                this.take();
                names.push(this.take("name")[1]);
            }
            return names.length ? ["filter", node, names] : node;
        }
        throw new Error("unexpected token");
    }

    parseLiteral() {
        const [kind, value] = this.peek();
        if (kind === "op" && value === "-") {
            this.take();
            return -this.take("num")[1];
        }
        if (kind === "str" || kind === "num") {
            this.take();
            return value;
        }
        if (kind === "name" && ["true", "false", "none"].includes(value)) {
            this.take();
            return { true: true, false: false, none: null }[value];
        }
        throw new Error("expected a value");
    }

    parsePath() {
        const parts = [this.take("name")[1]];
        for (;;) {
            if (this.is("op", ".")) {
                this.take();
                parts.push(this.take("name")[1]);
            } else if (this.is("op", "[") && this.peek(1)[0] === "str") {
                this.take();
                parts.push(this.take("str")[1]);
                this.take("op", "]");
            } else {
                return parts;
            }
        }
    }
}

const same = (a, b) => Array.isArray(a) && Array.isArray(b) && a.length === b.length && a.every((item, index) => item === b[index]);
const varOf = (node) => (node && node[0] === "var" ? node[1] : null);
const testOf = (node, name, negated = false) => (node && node[0] === "test" && node[2] === name && node[3] === negated ? varOf(node[1]) : null);

function matchCore(node, top) {
    const kind = node[0];
    if (kind === "var" && top) return { var: node[1].join("."), op: "is_true" };
    if (kind === "cmp") {
        const [, symbol, left, right] = node;
        if (left[0] === "filter" && same(left[2], ["string", "lower"]) && (symbol === "in" || symbol === "not in")) {
            if (right[0] === "list" && same(right[1], TRUTHY) && varOf(left[1])) return { var: varOf(left[1]).join("."), op: symbol === "in" ? "is_true" : "is_false" };
            return null;
        }
        const parts = varOf(left);
        if (!parts) return null;
        if ((symbol === "==" || symbol === "!=") && right[0] === "lit") return { var: parts.join("."), op: symbol === "==" ? "equals" : "not_equals", value: right[1] };
        if ((symbol === "in" || symbol === "not in") && right[0] === "list") return { var: parts.join("."), op: symbol === "in" ? "in" : "not_in", value: [...right[1]] };
        return null;
    }
    if (kind === "and" && node[1].length === 2) {
        const [first, second] = node[1];
        let parts = testOf(first, "number");
        if (parts && second[0] === "cmp" && COMPARE_BACK[second[1]] && same(varOf(second[2]), parts) && second[3][0] === "lit") {
            return { var: parts.join("."), op: COMPARE_BACK[second[1]], value: second[3][1] };
        }
        parts = testOf(first, "iterable");
        if (parts && second[0] === "cmp" && second[1] === "in" && second[2][0] === "lit" && same(varOf(second[3]), parts)) {
            return { var: parts.join("."), op: "contains", value: second[2][1] };
        }
        return null;
    }
    if (kind === "or" && node[1].length === 3) {
        const parts = testOf(node[1][0], "defined", true);
        if (parts && same(testOf(node[1][1], "none"), parts)) return { var: parts.join("."), op: "is_empty" };
        return null;
    }
    if (kind === "not") {
        const inner = matchCore(node[1], false);
        if (inner && inner.op === "contains") return { ...inner, op: "not_contains" };
        if (inner && inner.op === "is_empty") return { ...inner, op: "is_not_empty" };
    }
    return null;
}

function matchRule(node, top) {
    const ref = node[0] === "and" ? testOf(node[1][0], "defined") : null;
    if (ref && ref.length === 2) {
        if (ref[0] !== "results") return null;
        let rest = node[1].slice(1);
        if (rest.length && same(testOf(rest[0], "mapping"), [...ref, "return_value"])) rest = rest.slice(1);
        if (!rest.length) return null;
        const rule = matchCore(rest.length === 1 ? rest[0] : ["and", rest], top);
        const parts = rule && splitVar(rule.var);
        return parts && same(parts.slice(0, 2), ref) ? rule : null;
    }
    return matchCore(node, top);
}

function match(node, top) {
    const rule = matchRule(node, top);
    if (rule) return rule;
    if (node[0] === "and" || node[0] === "or") {
        const children = node[1].map((child) => match(child, false));
        if (children.some((child) => !child)) return null;
        return { [node[0] === "and" ? "all" : "any"]: children };
    }
    return null;
}

/** Turn Jinja into a structured condition, or null when that can't be done losslessly. */
export function parseCondition(text) {
    if (typeof text !== "string" || !text.trim()) return null;
    const tokens = tokenize(text);
    if (!tokens || tokens.length < 3) return null;
    const first = tokens[0];
    const last = tokens[tokens.length - 1];
    if (first[0] !== "op" || first[1] !== "{{" || last[0] !== "op" || last[1] !== "}}") return null;
    const body = tokens.slice(1, -1);
    if (body.some(([kind, value]) => kind === "op" && (value === "{{" || value === "}}"))) return null;
    const parser = new Parser(body);
    let tree;
    try {
        tree = parser.parseOr();
    } catch {
        return null;
    }
    if (parser.at !== body.length) return null;
    const node = match(tree, true);
    if (!node || conditionProblems(node).length) return null;
    const compiled = tokenize(compileCondition(node));
    return compiled && sameTokens(compiled, tokens) ? node : null;
}

/** The structured form of any `when` (object as is, parseable Jinja parsed), or null. */
export function asTree(when) {
    if (isStructured(when)) return when;
    return parseCondition(when);
}

/* ------------------------------------------------------------------ words */

const SAY = {
    equals: "is",
    not_equals: "is not",
    in: "is one of",
    not_in: "is not one of",
    contains: "contains",
    not_contains: "doesn’t contain",
    is_empty: "is empty",
    is_not_empty: "isn’t empty",
    gt: "is more than",
    gte: "is at least",
    lt: "is less than",
    lte: "is at most",
    is_true: "is Yes",
    is_false: "is No",
};
const STATUS_SAY = { success: "succeeded", failed: "failed", skipped: "was skipped" };

/** A plain sentence. `label(kind, key)` names an input or step; `shown(key, value)` formats a value. */
export function describeCondition(node, label = (kind, key) => key, shown = (key, value) => (value === true ? "Yes" : value === false ? "No" : String(value))) {
    if (!isStructured(node)) return "";
    if (!("var" in node)) {
        const kind = "all" in node ? "all" : "any";
        const children = node[kind] || [];
        if (children.length === 1) return describeCondition(children[0], label, shown);
        const joined = children.map((child) => describeCondition(child, label, shown));
        if (joined.length === 2 && joined.every((part) => !part.endsWith("conditions are met"))) return joined.join(kind === "all" ? " and " : " or ");
        return `${kind} of ${children.length} conditions are met`;
    }
    const parts = splitVar(node.var) || [String(node.var)];
    const { op, value } = node;
    let subject;
    if (parts[0] === "results" && parts.length >= 3) {
        const name = `“${label("step", parts[1])}”`;
        if (parts[2] === "status" && op === "equals" && STATUS_SAY[value]) return `${name} ${STATUS_SAY[value]}`;
        subject = `${name} ${parts[2] === "return_value" ? "output" : parts[2]}${parts.length > 3 ? ` ${parts.slice(3).join(".")}` : ""}`;
    } else {
        subject = `“${parts.length > 1 ? label("input", parts[1]) : parts[0]}”`;
    }
    const key = parts[1] || "";
    if (OPERATORS[op] === "none") return `${subject} ${SAY[op]}`;
    if (OPERATORS[op] === "list") return `${subject} ${SAY[op]} ${(value || []).map((item) => shown(key, item)).join(", ")}`;
    return `${subject} ${SAY[op] || op} ${shown(key, value)}`;
}

/* ------------------------------------------------------------------ steps */

/** Steps that run before position (phase, index): earlier phases, then earlier rows of the same phase. */
export function earlierSteps(actions, phase, index) {
    const order = ["pre", "main", "post"];
    const out = [];
    for (const name of order) {
        const rows = (actions && actions[name]) || [];
        rows.forEach((row, at) => {
            if (name === phase && at >= index) return;
            if (order.indexOf(name) > order.indexOf(phase)) return;
            if (row && row.name) out.push({ phase: name, index: at, key: row.name, label: row.label || row.name });
        });
        if (name === phase) break;
    }
    return out;
}

const REF = String.raw`results(?:\.([A-Za-z_][A-Za-z0-9_]*)|\[\s*"([^"]+)"\s*\])`;

/** The step keys a condition refers to (Jinja text or a structured condition). */
export function referencedSteps(when) {
    const found = new Set();
    if (isStructured(when)) {
        const walk = (node) => {
            if (!isStructured(node)) return;
            if ("var" in node) {
                const parts = splitVar(node.var);
                if (parts && parts[0] === "results" && parts[1]) found.add(parts[1]);
                return;
            }
            (node.all || node.any || []).forEach(walk);
        };
        walk(when);
        return [...found];
    }
    const pattern = new RegExp(REF, "g");
    let match;
    while ((match = pattern.exec(String(when || "")))) found.add(match[1] || match[2]);
    return [...found];
}

/** Evaluate a structured condition tree client-side against an inputs map (for input section visibility). */
export function evaluateCondition(tree, inputs = {}) {
    if (!tree || typeof tree !== "object") return true;
    if (Array.isArray(tree.all)) return tree.all.every((child) => evaluateCondition(child, inputs));
    if (Array.isArray(tree.any)) return tree.any.some((child) => evaluateCondition(child, inputs));
    if (!tree.var || !tree.op) return true;
    const parts = String(tree.var).split(".");
    if (parts[0] !== "inputs" || parts.length < 2) return true;
    let cur = inputs[parts[1]];
    for (let i = 2; i < parts.length && cur != null; i += 1) {
        cur = typeof cur === "object" ? cur[parts[i]] : undefined;
    }
    const op = tree.op;
    const val = tree.value;
    const str = (x) => (typeof x === "boolean" ? (x ? "true" : "false") : x == null ? "" : String(x));
    const truthy = (x) => {
        if (typeof x === "boolean") return x;
        if (Array.isArray(x)) return x.length > 0;
        const t = str(x).trim().toLowerCase();
        return t !== "" && !["false", "none", "0", "no"].includes(t);
    };
    const empty = (x) => x == null || x === "" || (Array.isArray(x) && x.length === 0);
    if (op === "is_true") return truthy(cur);
    if (op === "is_false") return !truthy(cur);
    if (op === "is_empty") return empty(cur);
    if (op === "is_not_empty") return !empty(cur);
    if (op === "equals") return str(cur) === str(val);
    if (op === "not_equals") return str(cur) !== str(val);
    if (op === "in") return Array.isArray(val) && val.map(str).includes(str(cur));
    if (op === "not_in") return !Array.isArray(val) || !val.map(str).includes(str(cur));
    if (op === "contains") return Array.isArray(cur) ? cur.map(str).includes(str(val)) : str(cur).includes(str(val));
    if (op === "not_contains") return Array.isArray(cur) ? !cur.map(str).includes(str(val)) : !str(cur).includes(str(val));
    if (["gt", "gte", "lt", "lte"].includes(op)) {
        const a = Number(cur);
        const b = Number(val);
        if (Number.isNaN(a) || Number.isNaN(b)) return false;
        if (op === "gt") return a > b;
        if (op === "gte") return a >= b;
        if (op === "lt") return a < b;
        return a <= b;
    }
    return true;
}
