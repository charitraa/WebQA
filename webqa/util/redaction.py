"""Secret redaction.

Everything that leaves the browser and heads toward a report, the database or
an AI prompt passes through here first. The rule from the WebQA spec is
absolute: passwords, tokens, cookies and API keys are never written to logs,
screenshots metadata, reports, the database or model prompts.

Redaction is deliberately conservative: it prefers over-redacting an innocuous
field to leaking one credential.
"""

from __future__ import annotations

import json
import re
from typing import Any

REDACTED = "[REDACTED]"

#: Header / body / query keys whose *values* are always removed.
SENSITIVE_KEYS: frozenset[str] = frozenset(
    {
        "password",
        "passwd",
        "pwd",
        "new_password",
        "old_password",
        "current_password",
        "password1",
        "password2",
        "password_confirmation",
        "confirm_password",
        "secret",
        "client_secret",
        "api_key",
        "apikey",
        "access_token",
        "refresh_token",
        "id_token",
        "token",
        "auth_token",
        "authorization",
        "proxy-authorization",
        "cookie",
        "set-cookie",
        "session",
        "session_id",
        "sessionid",
        "sessid",
        "csrf_token",
        "csrftoken",
        "x-csrftoken",
        "x-api-key",
        "x-auth-token",
        "private_key",
        "credit_card",
        "card_number",
        "cvv",
        "ssn",
    }
)

#: Substrings that make a key sensitive even when not an exact match above.
SENSITIVE_KEY_FRAGMENTS: tuple[str, ...] = (
    "password",
    "secret",
    "token",
    "apikey",
    "api_key",
    "auth",
    "cookie",
    "credential",
    "private_key",
)

#: Keys that look sensitive by fragment but are safe and useful to keep.
KEY_ALLOWLIST: frozenset[str] = frozenset(
    {
        "authenticated",
        "is_authenticated",
        "authentication_required",
        "token_type",
        "auth_method",
        "has_token",
        "token_expired",
    }
)

_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\b")
_BEARER_RE = re.compile(r"\b(Bearer|Basic|Token)\s+[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE)
_OPENAI_KEY_RE = re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b")
_ANTHROPIC_KEY_RE = re.compile(r"\bsk-ant-[A-Za-z0-9_-]{16,}\b")
_GITHUB_TOKEN_RE = re.compile(r"\bgh[pousr]_[A-Za-z0-9]{16,}\b")
_GOOGLE_KEY_RE = re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b")
_AWS_KEY_RE = re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{12,}\b")
_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----",
    re.DOTALL,
)
#: ``password=secret`` / ``"password": "secret"`` inside opaque strings.
_INLINE_ASSIGN_RE = re.compile(
    r"(?i)\b(" + "|".join(map(re.escape, sorted(SENSITIVE_KEY_FRAGMENTS))) + r")"
    r"([\"']?\s*[:=]\s*)([\"']?)([^\s,;&\"'}\)]{1,})",
)

_PATTERNS: tuple[re.Pattern[str], ...] = (
    _PRIVATE_KEY_RE,
    _JWT_RE,
    _ANTHROPIC_KEY_RE,
    _OPENAI_KEY_RE,
    _GITHUB_TOKEN_RE,
    _GOOGLE_KEY_RE,
    _AWS_KEY_RE,
    _BEARER_RE,
)


def is_sensitive_key(key: str) -> bool:
    """True when a mapping key's value must be redacted."""
    normalised = key.strip().lower().replace("-", "_")
    if normalised in KEY_ALLOWLIST:
        return False
    if normalised in SENSITIVE_KEYS:
        return True
    compact = normalised.replace("_", "")
    return any(fragment.replace("_", "") in compact for fragment in SENSITIVE_KEY_FRAGMENTS)


def redact_text(text: str, extra_values: list[str] | None = None) -> str:
    """Remove credential-shaped substrings from free text.

    *extra_values* lets a caller scrub known literal secrets (for example the
    resolved test-account password) that carry no recognisable shape.
    """
    if not text:
        return text
    for value in extra_values or []:
        if value and len(value) >= 3:
            text = text.replace(value, REDACTED)
    for pattern in _PATTERNS:
        text = pattern.sub(REDACTED, text)
    text = _INLINE_ASSIGN_RE.sub(
        lambda m: f"{m.group(1)}{m.group(2)}{m.group(3)}{REDACTED}", text
    )
    return text


def redact_value(
    value: Any,
    extra_values: list[str] | None = None,
    _depth: int = 0,
    _force: bool = False,
) -> Any:
    """Recursively redact a JSON-like structure.

    Mapping keys are preserved -- *which* field was sent is useful evidence --
    and only their values are replaced. When a sensitive key holds a container
    (``{"tokens": [...]}``), the container's shape is kept and every scalar
    inside it is redacted, so the evidence stays readable without leaking a
    value whose own key would not have flagged it.
    """
    if _depth > 12:
        return "[TRUNCATED: max depth]"

    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            key_str = str(key)
            sensitive = _force or is_sensitive_key(key_str)
            if sensitive and not isinstance(item, (dict, list, tuple)):
                out[key_str] = REDACTED
            else:
                out[key_str] = redact_value(item, extra_values, _depth + 1, sensitive)
        return out

    if isinstance(value, (list, tuple)):
        return [redact_value(item, extra_values, _depth + 1, _force) for item in value]

    if _force:
        return REDACTED
    if isinstance(value, str):
        return redact_text(value, extra_values)
    return value


def redact_headers(
    headers: dict[str, str], extra_values: list[str] | None = None
) -> dict[str, str]:
    """Redact an HTTP header mapping (case-insensitive keys)."""
    return {
        key: (REDACTED if is_sensitive_key(key) else redact_text(str(value), extra_values))
        for key, value in headers.items()
    }


def redact_url(url: str, extra_values: list[str] | None = None) -> str:
    """Redact credential-bearing query parameters and userinfo in a URL."""
    if not url:
        return url
    from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

    try:
        parts = urlsplit(url)
    except ValueError:
        return redact_text(url, extra_values)

    netloc = parts.netloc
    if "@" in netloc:
        netloc = f"{REDACTED}@{netloc.rsplit('@', 1)[1]}"

    query = parts.query
    if query:
        pairs = parse_qsl(query, keep_blank_values=True)
        if pairs:
            query = urlencode(
                [
                    (k, REDACTED if is_sensitive_key(k) else redact_text(v, extra_values))
                    for k, v in pairs
                ]
            )
        else:
            query = redact_text(query, extra_values)

    fragment = redact_text(parts.fragment, extra_values)
    return urlunsplit((parts.scheme, netloc, parts.path, query, fragment))


def redact_body(body: str | bytes | None, extra_values: list[str] | None = None) -> str | None:
    """Redact a request/response body, parsing JSON and form encodings."""
    if body is None:
        return None
    if isinstance(body, bytes):
        try:
            body = body.decode("utf-8")
        except UnicodeDecodeError:
            return f"[binary: {len(body)} bytes]"
    stripped = body.strip()
    if stripped.startswith(("{", "[")):
        try:
            parsed = json.loads(stripped)
        except (json.JSONDecodeError, ValueError):
            pass
        else:
            return json.dumps(redact_value(parsed, extra_values), ensure_ascii=False)
    if "=" in stripped and "\n" not in stripped and " " not in stripped:
        from urllib.parse import parse_qsl, urlencode

        pairs = parse_qsl(stripped, keep_blank_values=True)
        if pairs:
            return urlencode(
                [
                    (k, REDACTED if is_sensitive_key(k) else redact_text(v, extra_values))
                    for k, v in pairs
                ]
            )
    return redact_text(body, extra_values)


def secret_values_from_env(config: Any) -> list[str]:
    """Collect resolved credential literals so they can be scrubbed by value.

    Accepts a :class:`~webqa.config.models.WebQAConfig`; returns an empty list
    when auth is not configured.
    """
    values: list[str] = []
    auth = getattr(config, "auth", None)
    if auth is None:
        return values
    for account in (getattr(auth, "test_user", None), getattr(auth, "admin_user", None)):
        if account is None:
            continue
        for key, value in account.resolve().items():
            # Emails are identifiers, not secrets, and are useful in reports.
            if key != "email" and value:
                values.append(value)
    return values
