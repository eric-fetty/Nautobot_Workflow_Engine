"""Structured step conditions: a small rule tree that compiles to the Jinja a step's ``when`` already uses.

A step's ``when`` is either a Jinja template string (unchanged, full power) or a structured condition::

    when:
      all:
        - {var: inputs.mode, op: equals, value: soft}
        - any:
            - {var: results.check.status, op: equals, value: failed}
            - {var: inputs.force, op: is_true}

The tree compiles to one Jinja template, and that template is what runs: the executor, Preview run and
the run page only ever see Jinja, so a structured condition behaves exactly like the template it
compiles to. :func:`parse_condition` goes the other way, and only when it is lossless: the template
must be exactly what :func:`compile_condition` writes for the tree it parsed into (ignoring spacing and
quote style). Anything else stays Jinja.

``static/.../js/shared/conditions.js`` is the browser twin of this module. Both are checked against
``tests/fixtures/condition_vectors.json``. The machine-readable spec is ``schema/condition.schema.json``.
"""

import json
import math
import re

TRUTHY = ("true", "1", "yes", "on", "y")
STATUSES = ("success", "failed", "skipped")
ROOTS = ("inputs", "results")
RESULT_FIELDS = ("status", "return_value", "error")
MAX_DEPTH = 4
MAX_RULES = 50
TEMPLATE_LIMIT = 10 * 1024

# op -> what ``value`` must be: "scalar", "list", "number" or "none" (no value).
OPERATORS = {
    "equals": "scalar",
    "not_equals": "scalar",
    "in": "list",
    "not_in": "list",
    "contains": "scalar",
    "not_contains": "scalar",
    "is_empty": "none",
    "is_not_empty": "none",
    "gt": "number",
    "gte": "number",
    "lt": "number",
    "lte": "number",
    "is_true": "none",
    "is_false": "none",
}
_COMPARE = {"gt": ">", "gte": ">=", "lt": "<", "lte": "<="}
_COMPARE_BACK = {symbol: op for op, symbol in _COMPARE.items()}
_GROUP_KEYS = ("all", "any")
_RULE_KEYS = ("var", "op", "value")
_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SEGMENT = re.compile(r"^[^.\s\[\]\"'{}]+$")
_RESERVED = frozenset({"and", "or", "not", "in", "is", "if", "else", "true", "false", "none", "True", "False", "None"})
_TRUTHY_LIST = "[" + ", ".join(json.dumps(item) for item in TRUTHY) + "]"


class ConditionError(ValueError):
    """A structured condition that can't be compiled. ``errors`` holds the field errors."""

    def __init__(self, errors):
        """Keep the errors; the message is the first one."""
        self.errors = errors
        super().__init__(errors[0]["message"] if errors else "Invalid condition.")


# --------------------------------------------------------------------------- helpers


def is_structured(when):
    """True when ``when`` is a structured condition (a mapping), not a Jinja string."""
    return isinstance(when, dict)


_KEY_ORDER = ("all", "any", "var", "op", "value")


def order_condition(node):
    """Return ``node`` with keys in reading order (``var``, ``op``, ``value``; groups first), recursively.

    Storage such as PostgreSQL ``jsonb`` reorders keys, so YAML exports put them back. Unknown keys stay, last.
    """
    if isinstance(node, list):
        return [order_condition(item) for item in node]
    if not isinstance(node, dict):
        return node
    ordered = {
        key: order_condition(node[key]) if key in ("all", "any") else node[key] for key in _KEY_ORDER if key in node
    }
    for key, value in node.items():
        ordered.setdefault(key, value)
    return ordered


def split_var(var):
    """``"results.check.return_value.facts"`` -> ``["results", "check", "return_value", "facts"]``, or None."""
    if not isinstance(var, str) or not var or var != var.strip():
        return None
    parts = var.split(".")
    if any(not _SEGMENT.match(part) for part in parts):
        return None
    return parts


def var_expression(parts):
    """The Jinja for a variable path. Keys that aren't plain names use ``["key"]``."""
    text = parts[0]
    for part in parts[1:]:
        if _IDENT.match(part) and part not in _RESERVED:
            text += f".{part}"
        else:
            text += f"[{_quote(part)}]"
    return text


def _quote(text):
    return json.dumps(str(text), ensure_ascii=False)


def literal(value):
    """A JSON value as a Jinja literal."""
    if value is True:
        return "true"
    if value is False:
        return "false"
    if value is None:
        return "none"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value.is_integer() and abs(value) < 1e16:
            return str(int(value))
        return repr(value)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(literal(item) for item in value) + "]"
    return _quote(value)


# --------------------------------------------------------------------------- compile


def compile_condition(node):
    """Compile a structured condition to its Jinja template. Raises :class:`ConditionError` when invalid."""
    if node is None or node == {}:
        return ""
    errors = validate_condition(node)
    if errors:
        raise ConditionError(errors)
    text, _ = _compile_node(node, top=True)
    return "{{ " + text + " }}"


def when_to_jinja(when):
    """The Jinja template a step's ``when`` runs as. Strings pass through; an invalid tree raises."""
    if is_structured(when):
        return compile_condition(when)
    if when is None:
        return ""
    return str(when)


def _compile_node(node, top=False):
    """Return ``(text, compound)``; compound text needs brackets inside a group."""
    if "var" in node:
        return _compile_rule(node, top)
    kind = "all" if "all" in node else "any"
    children = node[kind]
    if len(children) == 1:
        return _compile_node(children[0], top=top)
    parts = []
    for child in children:
        text, compound = _compile_node(child)
        parts.append(f"({text})" if compound else text)
    return (" and " if kind == "all" else " or ").join(parts), True


def _guards(parts):
    if parts[0] != "results" or len(parts) < 2:
        return []
    ref = var_expression(parts[:2])
    guards = [f"{ref} is defined"]
    if len(parts) >= 4 and parts[2] == "return_value":
        guards.append(f"{ref}.return_value is mapping")
    return guards


def _compile_rule(rule, top):
    parts = split_var(rule["var"])
    x = var_expression(parts)
    op = rule["op"]
    value = rule.get("value")
    guards = _guards(parts)
    if op == "equals":
        core = f"{x} == {literal(value)}"
    elif op == "not_equals":
        core = f"{x} != {literal(value)}"
    elif op == "in":
        core = f"{x} in {literal(list(value))}"
    elif op == "not_in":
        core = f"{x} not in {literal(list(value))}"
    elif op == "contains":
        core = f"{x} is iterable and {literal(value)} in {x}"
    elif op == "not_contains":
        core = f"not ({x} is iterable and {literal(value)} in {x})"
    elif op in ("is_empty", "is_not_empty"):
        empty = f"({x} is not defined or {x} is none or ({x} is sequence and {x}|length == 0))"
        core = empty if op == "is_empty" else f"not {empty}"
    elif op in _COMPARE:
        core = f"{x} is number and {x} {_COMPARE[op]} {literal(value)}"
    elif op == "is_true":
        # A whole condition that is one true-test renders the value itself: the step runs when it
        # comes out as true/1/yes/on/y, which is what the long form spells out inside a group.
        core = x if top else f"{x}|string|lower in {_TRUTHY_LIST}"
    else:  # is_false
        core = f"{x}|string|lower not in {_TRUTHY_LIST}"
    compound = bool(guards) or op == "contains" or op in _COMPARE
    return " and ".join([*guards, core]), compound


# --------------------------------------------------------------------------- validate


def _error(pointer, code, message):
    return {"pointer": pointer, "code": code, "message": message}


def validate_condition(node, pointer="", *, inputs=None, steps=None):
    """Return a list of ``{"pointer", "code", "message"}`` errors. Empty means it compiles.

    ``inputs`` (input keys) and ``steps`` (names of steps that run earlier) turn on reference
    checks when given. Each message names the problem and how to fix it.
    """
    errors = []
    counter = [0]
    _validate_node(node, pointer, 1, errors, counter, inputs, steps)
    if not errors and counter[0] > MAX_RULES:
        errors.append(
            _error(pointer, "condition_shape", f"Use at most {MAX_RULES} rules, or write the condition in Jinja.")
        )
    if not errors:
        text, _ = _compile_node(node, top=True)
        if len(("{{ " + text + " }}").encode("utf-8")) > TEMPLATE_LIMIT:
            errors.append(_error(pointer, "condition_shape", "The condition compiles to more than 10 kB. Simplify it."))
    return errors


def _validate_node(node, pointer, depth, errors, counter, inputs, steps):  # noqa: PLR0911, PLR0912
    if not isinstance(node, dict):
        errors.append(
            _error(
                pointer,
                "condition_shape",
                'A condition must be an object: a rule like {"var": "inputs.confirm", "op": "is_true"} '
                'or a group like {"all": [...]}.',
            )
        )
        return
    groups = [key for key in _GROUP_KEYS if key in node]
    if groups:
        extra = sorted(str(key) for key in node if key != groups[0])
        if len(groups) > 1 or extra:
            errors.append(
                _error(
                    pointer,
                    "condition_shape",
                    f"A group has exactly one key, all or any. Move {', '.join(extra)} into a separate rule or group.",
                )
            )
            return
        kind = groups[0]
        children = node[kind]
        here = f"{pointer}/{kind}"
        if not isinstance(children, list) or not children:
            errors.append(_error(here, "condition_shape", f"{kind} needs a list with at least one rule or group."))
            return
        if depth >= MAX_DEPTH and any(isinstance(child, dict) and set(child) & set(_GROUP_KEYS) for child in children):
            errors.append(
                _error(here, "condition_shape", f"Groups can nest {MAX_DEPTH} levels deep. Flatten it or use Jinja.")
            )
            return
        for index, child in enumerate(children):
            _validate_node(child, f"{here}/{index}", depth + 1, errors, counter, inputs, steps)
        return
    if "var" not in node:
        errors.append(
            _error(
                pointer,
                "condition_shape",
                'Add "var" (for a rule) or "all"/"any" (for a group). Unknown keys: '
                + (", ".join(sorted(str(key) for key in node)) or "none")
                + ".",
            )
        )
        return
    counter[0] += 1
    _validate_rule(node, pointer, errors, inputs, steps)


def _validate_rule(rule, pointer, errors, inputs, steps):  # noqa: PLR0912
    extra = sorted(str(key) for key in rule if key not in _RULE_KEYS)
    if extra:
        errors.append(
            _error(
                f"{pointer}/{extra[0]}",
                "condition_shape",
                f"A rule only has var, op and value. Remove {', '.join(extra)}.",
            )
        )
    var = rule.get("var")
    parts = split_var(var)
    var_ok = False
    if parts is None:
        errors.append(
            _error(
                f"{pointer}/var",
                "condition_var",
                "var must be a dotted path such as inputs.confirm or results.check.status, with no spaces, "
                "brackets or quotes.",
            )
        )
    elif parts[0] not in ROOTS:
        errors.append(
            _error(
                f"{pointer}/var",
                "condition_var",
                f"var must start with inputs. or results., not {parts[0]}. Use Jinja for other variables.",
            )
        )
    elif len(parts) < 2:
        example = "inputs.confirm" if parts[0] == "inputs" else "results.check.status"
        errors.append(
            _error(
                f"{pointer}/var",
                "condition_var",
                f"Name the {'input' if parts[0] == 'inputs' else 'step'}, for example {example}.",
            )
        )
    elif parts[0] == "results" and (len(parts) < 3 or parts[2] not in RESULT_FIELDS):
        errors.append(
            _error(
                f"{pointer}/var",
                "condition_var",
                f"After results.{parts[1]} use .status, .return_value (optionally .field) or .error, "
                f"for example results.{parts[1]}.status.",
            )
        )
    elif parts[0] == "results" and parts[2] != "return_value" and len(parts) > 3:
        errors.append(
            _error(
                f"{pointer}/var", "condition_var", f"Only return_value has fields. Use results.{parts[1]}.{parts[2]}."
            )
        )
    else:
        var_ok = True
        if inputs is not None and parts[0] == "inputs" and parts[1] not in inputs:
            known = ", ".join(sorted(inputs)) or "none"
            errors.append(
                _error(f"{pointer}/var", "unknown_reference", f"There's no input {parts[1]}. Inputs: {known}.")
            )
        if steps is not None and parts[0] == "results" and parts[1] not in steps:
            known = ", ".join(steps) or "none"
            errors.append(
                _error(
                    f"{pointer}/var",
                    "step_order",
                    f"results.{parts[1]} isn't a step that runs before this one. Earlier steps: {known}.",
                )
            )
    op = rule.get("op")
    if op not in OPERATORS:
        hint = {"==": "equals", "!=": "not_equals", ">": "gt", ">=": "gte", "<": "lt", "<=": "lte"}.get(str(op))
        errors.append(
            _error(
                f"{pointer}/op",
                "condition_op",
                (f"Unknown op {_shown(op)}." if op is not None else "Add an op.")
                + (f" Did you mean {hint}?" if hint else "")
                + f" Use one of: {', '.join(OPERATORS)}.",
            )
        )
        return
    _validate_value(rule, pointer, op, errors, parts if var_ok else None)


def _shown(value):
    """A value as JSON, the way it's written in YAML or the API."""
    try:
        return json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(value)


def _scalar(value):
    if isinstance(value, bool) or value is None or isinstance(value, str):
        return True
    return isinstance(value, (int, float)) and math.isfinite(value)


def _validate_value(rule, pointer, op, errors, parts):  # noqa: PLR0912
    kind = OPERATORS[op]
    here = f"{pointer}/value"
    has = "value" in rule
    value = rule.get("value")
    if kind == "none":
        if has and value is not None:
            errors.append(_error(here, "condition_value", f"{op} takes no value. Remove value."))
        return
    if not has:
        errors.append(_error(here, "condition_value", f"{op} needs a value."))
        return
    if kind == "list":
        if not isinstance(value, list) or not value:
            errors.append(_error(here, "condition_value", f'{op} needs a non-empty list, for example ["a", "b"].'))
            return
        for index, item in enumerate(value):
            if not _scalar(item) or item is None:
                errors.append(
                    _error(f"{here}/{index}", "condition_value", "List items must be text, numbers or true/false.")
                )
                return
    elif kind == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            errors.append(
                _error(here, "condition_value", f"{op} compares numbers. Use a number such as 5, not {_shown(value)}.")
            )
            return
    elif not _scalar(value) or (value is None and op in ("contains", "not_contains")):
        errors.append(
            _error(
                here,
                "condition_value",
                "value must be text, a number, true or false. For several values use op in with a list.",
            )
        )
        return
    if parts and parts[0] == "results" and parts[2] == "status":
        values = value if isinstance(value, list) else [value]
        wrong = [item for item in values if item not in STATUSES]
        if wrong:
            errors.append(
                _error(
                    here,
                    "condition_value",
                    f"A step status is success, failed or skipped, not {_shown(wrong[0])}.",
                )
            )


# --------------------------------------------------------------------------- parse (Jinja -> tree)

_TOKEN = re.compile(
    r"""\s*(?:
        (?P<open>\{\{)|(?P<close>\}\})
      | (?P<str>"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')
      | (?P<num>\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)
      | (?P<name>[A-Za-z_][A-Za-z0-9_]*)
      | (?P<op>==|!=|>=|<=|[<>()\[\],.|-])
    )""",
    re.VERBOSE | re.DOTALL,
)
_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f", "\\": "\\", '"': '"', "'": "'", "/": "/"}


def _unescape(body):
    out = []
    index = 0
    while index < len(body):
        char = body[index]
        if char != "\\":
            out.append(char)
            index += 1
            continue
        nxt = body[index + 1 : index + 2]
        if nxt in _ESCAPES:
            out.append(_ESCAPES[nxt])
            index += 2
        elif nxt == "u" and re.fullmatch(r"[0-9a-fA-F]{4}", body[index + 2 : index + 6]):
            out.append(chr(int(body[index + 2 : index + 6], 16)))
            index += 6
        else:
            return None
    return "".join(out)


def tokenize(text):
    """Tokens as ``(kind, value)`` pairs, or None when the text has anything the builder can't show."""
    tokens = []
    position = 0
    text = str(text)
    while position < len(text):
        if not text[position:].strip():
            break
        match = _TOKEN.match(text, position)
        if not match:
            return None
        position = match.end()
        kind = match.lastgroup
        raw = match.group(kind)
        if kind == "str":
            value = _unescape(raw[1:-1])
            if value is None:
                return None
            tokens.append(("str", value))
        elif kind == "num":
            tokens.append(("num", float(raw) if any(c in raw for c in ".eE") else int(raw)))
        elif kind == "name":
            tokens.append(("name", {"True": "true", "False": "false", "None": "none"}.get(raw, raw)))
        else:
            tokens.append(("op", raw))
    return tokens


def _same_tokens(left, right):
    if len(left) != len(right):
        return False
    for (kind_a, value_a), (kind_b, value_b) in zip(left, right):
        if kind_a != kind_b:
            return False
        if kind_a == "num":
            if float(value_a) != float(value_b):
                return False
        elif value_a != value_b:
            return False
    return True


class _Parser:
    """A tiny parser for the slice of Jinja expressions the builder writes."""

    def __init__(self, tokens):
        self.tokens = tokens
        self.at = 0

    def peek(self, offset=0):
        index = self.at + offset
        return self.tokens[index] if index < len(self.tokens) else (None, None)

    def take(self, kind=None, value=None):
        token = self.peek()
        if (kind and token[0] != kind) or (value is not None and token[1] != value):
            raise ValueError("unexpected token")
        self.at += 1
        return token

    def is_(self, kind, value=None):
        token = self.peek()
        return token[0] == kind and (value is None or token[1] == value)

    def parse_or(self):
        items = [self.parse_and()]
        while self.is_("name", "or"):
            self.take()
            items.append(self.parse_and())
        return items[0] if len(items) == 1 else ("or", items)

    def parse_and(self):
        items = [self.parse_not()]
        while self.is_("name", "and"):
            self.take()
            items.append(self.parse_not())
        return items[0] if len(items) == 1 else ("and", items)

    def parse_not(self):
        if self.is_("name", "not") and not (self.peek(1) == ("name", "in")):
            self.take()
            return ("not", self.parse_not())
        return self.parse_compare()

    def parse_compare(self):
        left = self.parse_unary()
        token = self.peek()
        if token[0] == "op" and token[1] in ("==", "!=", ">", ">=", "<", "<="):
            self.take()
            return ("cmp", token[1], left, self.parse_unary())
        if token == ("name", "in"):
            self.take()
            return ("cmp", "in", left, self.parse_unary())
        if token == ("name", "not") and self.peek(1) == ("name", "in"):
            self.take()
            self.take()
            return ("cmp", "not in", left, self.parse_unary())
        if token == ("name", "is"):
            self.take()
            negated = False
            if self.is_("name", "not"):
                self.take()
                negated = True
            name = self.take("name")[1]
            return ("test", left, name, negated)
        return left

    def parse_unary(self):
        token = self.peek()
        if token == ("op", "("):
            self.take()
            inner = self.parse_or()
            self.take("op", ")")
            return inner
        if token == ("op", "["):
            self.take()
            items = []
            while not self.is_("op", "]"):
                items.append(self.parse_literal())
                if not self.is_("op", "]"):
                    self.take("op", ",")
            self.take("op", "]")
            return ("list", items)
        if (
            token[0] in ("str", "num")
            or token == ("op", "-")
            or token
            in (
                ("name", "true"),
                ("name", "false"),
                ("name", "none"),
            )
        ):
            return ("lit", self.parse_literal())
        if token[0] == "name" and token[1] not in ("and", "or", "not", "in", "is"):
            node = ("var", self.parse_path())
            names = []
            while self.is_("op", "|"):
                self.take()
                names.append(self.take("name")[1])
            return ("filter", node, names) if names else node
        raise ValueError("unexpected token")

    def parse_literal(self):
        kind, value = self.peek()
        if (kind, value) == ("op", "-"):
            self.take()
            number = self.take("num")[1]
            return -number
        if kind in ("str", "num"):
            self.take()
            return value
        if kind == "name" and value in ("true", "false", "none"):
            self.take()
            return {"true": True, "false": False, "none": None}[value]
        raise ValueError("expected a value")

    def parse_path(self):
        parts = [self.take("name")[1]]
        while True:
            if self.is_("op", "."):
                self.take()
                parts.append(self.take("name")[1])
            elif self.is_("op", "[") and self.peek(1)[0] == "str":
                self.take()
                parts.append(self.take("str")[1])
                self.take("op", "]")
            else:
                return parts


def _var(node):
    return node[1] if node and node[0] == "var" else None


def _test(node, name, negated=False):
    """The var a ``<var> is [not] <name>`` test checks, or None."""
    if node and node[0] == "test" and node[2] == name and node[3] == negated:
        return _var(node[1])
    return None


def _match_core(node, top):  # noqa: PLR0911, PLR0912
    kind = node[0]
    if kind == "var" and top:
        return {"var": ".".join(node[1]), "op": "is_true"}
    if kind == "cmp":
        _, symbol, left, right = node
        if left[0] == "filter" and left[2] == ["string", "lower"] and symbol in ("in", "not in"):
            if right == ("list", list(TRUTHY)) and _var(left[1]):
                return {"var": ".".join(_var(left[1])), "op": "is_true" if symbol == "in" else "is_false"}
            return None
        parts = _var(left)
        if not parts:
            return None
        if symbol in ("==", "!=") and right[0] == "lit":
            return {"var": ".".join(parts), "op": "equals" if symbol == "==" else "not_equals", "value": right[1]}
        if symbol in ("in", "not in") and right[0] == "list":
            return {"var": ".".join(parts), "op": "in" if symbol == "in" else "not_in", "value": list(right[1])}
        return None
    if kind == "and" and len(node[1]) == 2:
        first, second = node[1]
        parts = _test(first, "number")
        if parts and second[0] == "cmp" and second[1] in _COMPARE_BACK and _var(second[2]) == parts:
            if second[3][0] == "lit":
                return {"var": ".".join(parts), "op": _COMPARE_BACK[second[1]], "value": second[3][1]}
        parts = _test(first, "iterable")
        if parts and second[0] == "cmp" and second[1] == "in" and second[2][0] == "lit" and _var(second[3]) == parts:
            return {"var": ".".join(parts), "op": "contains", "value": second[2][1]}
        return None
    if kind == "or" and len(node[1]) == 3:
        parts = _test(node[1][0], "defined", negated=True)
        if parts and _test(node[1][1], "none") == parts:
            return {"var": ".".join(parts), "op": "is_empty"}
        return None
    if kind == "not":
        inner = _match_core(node[1], False)
        if inner and inner["op"] == "contains":
            return {**inner, "op": "not_contains"}
        if inner and inner["op"] == "is_empty":
            return {**inner, "op": "is_not_empty"}
    return None


def _match_rule(node, top):
    if node[0] == "and" and _test(node[1][0], "defined") and len(_test(node[1][0], "defined")) == 2:
        ref = _test(node[1][0], "defined")
        if ref[0] != "results":
            return None
        rest = node[1][1:]
        if rest and _test(rest[0], "mapping") == [*ref, "return_value"]:
            rest = rest[1:]
        if not rest:
            return None
        core = rest[0] if len(rest) == 1 else ("and", rest)
        rule = _match_core(core, top)
        if rule and split_var(rule["var"]) and split_var(rule["var"])[:2] == ref:
            return rule
        return None
    return _match_core(node, top)


def _match(node, top):
    rule = _match_rule(node, top)
    if rule:
        return rule
    if node[0] in ("and", "or"):
        children = [_match(child, False) for child in node[1]]
        if any(child is None for child in children):
            return None
        return {"all" if node[0] == "and" else "any": children}
    return None


def parse_condition(text):
    """Turn a Jinja ``when`` into a structured condition, or None when that can't be done losslessly."""
    if not isinstance(text, str) or not text.strip():
        return None
    tokens = tokenize(text)
    if not tokens or len(tokens) < 3 or tokens[0] != ("op", "{{") or tokens[-1] != ("op", "}}"):
        return None
    body = tokens[1:-1]
    if any(token in (("op", "{{"), ("op", "}}")) for token in body):
        return None
    parser = _Parser(body)
    try:
        tree = parser.parse_or()
    except (ValueError, TypeError):
        return None
    if parser.at != len(body):
        return None
    node = _match(tree, True)
    if node is None or validate_condition(node):
        return None
    compiled = tokenize(compile_condition(node))
    return node if compiled and _same_tokens(compiled, tokens) else None


# --------------------------------------------------------------------------- plain words

_SAY = {
    "equals": "is",
    "not_equals": "isn’t",
    "in": "is one of",
    "not_in": "isn’t one of",
    "contains": "contains",
    "not_contains": "doesn’t contain",
    "is_empty": "is empty",
    "is_not_empty": "isn’t empty",
    "gt": "is more than",
    "gte": "is at least",
    "lt": "is less than",
    "lte": "is at most",
    "is_true": "is Yes",
    "is_false": "is No",
}
_STATUS_SAY = {"success": "succeeded", "failed": "failed", "skipped": "was skipped"}


def describe_condition(node, labels=None, choice_labels=None):
    """One plain sentence for a structured condition, such as ``“Mode” is Soft``."""
    labels = labels or {}
    choice_labels = choice_labels or {}
    if "var" not in node:
        kind = "all" if "all" in node else "any"
        children = node[kind]
        if len(children) == 1:
            return describe_condition(children[0], labels, choice_labels)
        joined = [describe_condition(child, labels, choice_labels) for child in children]
        if len(joined) == 2 and all(not part.endswith("conditions are met") for part in joined):
            return f" {'and' if kind == 'all' else 'or'} ".join(joined)
        return f"{'all' if kind == 'all' else 'any'} of {len(children)} conditions are met"
    parts = split_var(node["var"]) or [node["var"]]
    op = node["op"]
    value = node.get("value")
    if parts[0] == "results" and len(parts) >= 3:
        name = f"step “{labels.get(parts[1], parts[1])}”"
        if parts[2] == "status" and op == "equals" and value in _STATUS_SAY:
            return f"{name} {_STATUS_SAY[value]}"
        subject = f"{name} {'output' if parts[2] == 'return_value' else parts[2]}" + (
            f" {'.'.join(parts[3:])}" if len(parts) > 3 else ""
        )
    else:
        subject = f"“{labels.get(parts[1], parts[1]) if len(parts) > 1 else parts[0]}”"

    def shown(item):
        if item is True:
            return "Yes"
        if item is False:
            return "No"
        key = parts[1] if len(parts) > 1 else ""
        return str(choice_labels.get(key, {}).get(str(item), item))

    if OPERATORS.get(op) == "none":
        return f"{subject} {_SAY[op]}"
    if OPERATORS.get(op) == "list":
        return f"{subject} {_SAY[op]} {', '.join(shown(item) for item in value or [])}"
    return f"{subject} {_SAY.get(op, op)} {shown(value)}"
