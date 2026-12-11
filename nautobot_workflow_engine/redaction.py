"""Remove secrets from values and log text before they are shown, exported or handed to an agent.

Issues & Feedback applies these rules to everything an issue puts out (the issue page, the
JSON and Markdown bundles and the REST API), and ``run_log.append_log`` runs them on every line
written to a run's Debug Log and User Log, so secrets never reach the database. The rules are
deliberately broad, since a false positive only hides a value.

- Key names: any key containing password, secret, token, key, credential, auth, cookie,
  session or private has its value replaced, at any depth.
- Value patterns: PEM blocks, bearer and basic authorization headers, JWTs, cloud access key
  IDs, the user:password part of a URL, and ``name=value`` / ``name: value`` pairs whose name
  looks secret.
"""

import re

REDACTED = "[REDACTED]"

SECRET_KEY_PARTS = (
    "password",
    "passwd",
    "secret",
    "token",
    "key",
    "credential",
    "auth",
    "cookie",
    "session",
    "private",
)

# A pattern for secret-looking names, not a secret itself.
# Only a name's first character may start a match, and the runs of name characters either side of the
# keyword are bounded. Otherwise the match is quadratic on a long unbroken string, and a person can send
# 10,000 characters of free text.
_SENSITIVE_NAME_RE = (
    r"(?<![A-Za-z0-9_.-])[A-Za-z0-9_.-]{0,100}"
    r"(?:password|passwd|secret|token|api[_-]?key|access[_-]?key|credential|auth|cookie|session|private[_-]?key)"
    r"[A-Za-z0-9_.-]{0,100}"
)

_PATTERNS = (
    # PEM blocks (private keys, certificates).
    re.compile(r"-----BEGIN [A-Z0-9 ]+-----.*?-----END [A-Z0-9 ]+-----", re.DOTALL),
    # Authorization headers.
    re.compile(r"(?i)\b(bearer|basic|token)\s+[A-Za-z0-9._~+/=-]{8,}"),
    # JSON Web Tokens.
    re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\b"),
    # Cloud access key IDs.
    re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"),
)
# user:password@ in URLs. The scheme and host stay readable.
_URL_USERINFO = re.compile(r"(?i)\b([a-z][a-z0-9+.-]{0,31}://)[^\s/@:]+:[^\s/@]+@")
# name=value, name: value and "name": "value" where the name looks secret.
_PAIR = re.compile(
    r"""(?ix)
    (?P<name>["']?"""
    + _SENSITIVE_NAME_RE
    + r"""["']?)
    (?P<sep>\s*[:=](?!=)\s*)
    (?P<value>"[^"]*"|'[^']*'|[^\s,;}&]+)
    """
)


# "name: type = value", the form older runs used for their inputs dump ("api_token: str = abc").
_TYPED_PAIR = re.compile(
    r"(?P<name>" + _SENSITIVE_NAME_RE + r")(?P<sep>\s*:\s*[A-Za-z_][A-Za-z0-9_]*\s*=\s*)(?P<value>[^\s,;}&]+)",
    re.IGNORECASE,
)


def is_secret_key(name):
    """True when a key name looks like it holds a secret."""
    lowered = str(name).lower()
    return any(part in lowered for part in SECRET_KEY_PARTS)


def redact_text(text):
    """Return ``text`` with secret-looking values replaced by ``[REDACTED]``."""
    if not text:
        return text or ""
    result = str(text)
    for pattern in _PATTERNS:
        result = pattern.sub(REDACTED, result)
    result = _URL_USERINFO.sub(lambda match: f"{match.group(1)}{REDACTED}@", result)

    def _pair(match):
        value = match.group("value")
        if value.strip("\"'") == REDACTED:
            return match.group(0)
        quote = value[0] if value[:1] in ("'", '"') else ""
        return f"{match.group('name')}{match.group('sep')}{quote}{REDACTED}{quote}"

    result = _TYPED_PAIR.sub(lambda m: f"{m.group('name')}{m.group('sep')}{REDACTED}", result)
    return _PAIR.sub(_pair, result)


def redact_value(value):
    """Redact a JSON-like value: secret keys at any depth, and secret-looking text in strings."""
    if isinstance(value, dict):
        return {
            key: (REDACTED if is_secret_key(key) and item not in (None, "") else redact_value(item))
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact_value(item) for item in value]
    if isinstance(value, str):
        return redact_text(value)
    return value


# ---------- source code ----------
# Code can't go through ``redact_text``: its name=value rule would turn ``token = get_token()`` or a
# comment such as "basic configuration" into [REDACTED] and make the copy useless for replaying.
# These rules only hide what is almost certainly a secret in code: private keys, JWTs, cloud access
# key IDs, the password in a URL, long bearer values, and a quoted literal assigned to a secret-named
# variable or dictionary key.
_CODE_PATTERNS = (
    _PATTERNS[0],  # PEM blocks
    _PATTERNS[2],  # JSON Web Tokens
    _PATTERNS[3],  # cloud access key IDs
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{20,}"),
)
_CODE_LITERAL = re.compile(
    r"""(?ix)
    (?P<name>(?<![A-Za-z0-9_.-])[A-Za-z0-9_.-]{0,100}(?:password|passwd|secret|token|api[_-]?key|access[_-]?key|credential|private[_-]?key)[A-Za-z0-9_.-]{0,100}
        ["']?\s*[:=](?!=)\s*)
    (?P<quote>["'])(?P<value>[^"'\n]+)(?P=quote)
    """
)


def redact_code(text):
    """Return source code with literal secrets hidden, leaving the rest exactly as written."""
    if not text:
        return text or ""
    result = str(text)
    for pattern in _CODE_PATTERNS:
        result = pattern.sub(REDACTED, result)
    result = _URL_USERINFO.sub(lambda match: f"{match.group(1)}{REDACTED}@", result)
    return _CODE_LITERAL.sub(lambda m: f"{m.group('name')}{m.group('quote')}{REDACTED}{m.group('quote')}", result)
