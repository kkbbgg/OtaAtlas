"""URL / text redaction helpers used before anything is written to logs or history."""

from __future__ import annotations

import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

SENSITIVE_PARAMS = frozenset(
    {
        "sign",
        "signature",
        "t",
        "s",
        "token",
        "security",
        "uid",
        "userid",
        "cuserid",
        "servicetoken",
        "awsaccesskeyid",
        "authorization",
        "key",
        "protectedkey",
    }
)

_PARAM_RE = re.compile(
    r"(?i)([?&](?:sign|signature|t|s|token|security|uid|userid|cuserid|servicetoken|awsaccesskeyid|authorization|key|protectedkey)=)([^&\s\"'<>]+)"
)
_BEARER_RE = re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+")
_HEADER_LINE_RE = re.compile(r"(?i)\b(userid|user-id|x-otci-cipherinfo)\s*:\s*([^\s,;]+)")


def redact_url(url: str) -> str:
    """Return the URL with sensitive query parameter values replaced by ``***``."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return redact_text(url)
    if not parts.query:
        return url
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    redacted = [(key, "***" if key.lower() in SENSITIVE_PARAMS else value) for key, value in pairs]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(redacted, safe="*"), parts.fragment))


def url_for_log(url: str) -> str:
    """Return only scheme://host/path (no query string), safe for log lines."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return redact_text(url)
    return f"{parts.scheme}://{parts.netloc}{parts.path}"


def redact_text(text: str) -> str:
    """Redact tokens that may appear in free-form log messages."""
    if not text:
        return text
    text = _PARAM_RE.sub(r"\1***", text)
    text = _BEARER_RE.sub(r"\1***", text)
    text = _HEADER_LINE_RE.sub(r"\1: ***", text)
    return text
