"""Normalize pasted link text (hard line wraps, surrounding quotes, pasted prose).

Only formatting is cleaned here; domain allowlisting stays enforced by
``AdapterRegistry.find_link`` and each brand adapter's ``parse_link``.
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

_SCHEME_RE = re.compile(r"^https?://", re.IGNORECASE)
_FIRST_SCHEME_RE = re.compile(r"https?://", re.IGNORECASE)
_URL_CHARSET_RE = re.compile(r"[A-Za-z0-9\-._~:/?#@!$&'()*+,;=%\[\]]+")
_HOST_RE = re.compile(r"[A-Za-z0-9.-]+")
_WHITESPACE_RE = re.compile(r"\s+")
_LEADING_BORDER_RE = re.compile(r"^[│║]+")
_TRAILING_BORDER_RE = re.compile(r"[│║]+$")
_CMD_PREFIX_RE = re.compile(
    r"^(?:python(?:\d+(?:\.\d+)*)?(?:\.exe)?\s+-m\s+ota_atlas\s+)?ota(?:\.exe)?\s+(?:resolve|download)\s+",
    re.IGNORECASE,
)

_WRAPPER_PAIRS = (
    ('"', '"'),
    ("'", "'"),
    ("`", "`"),
    ("“", "”"),
    ("‘", "’"),
    ("<", ">"),
    ("（", "）"),
    ("【", "】"),
)


def _strip_wrappers(text: str) -> str:
    s = text.lstrip("\ufeff").strip()
    for _ in range(3):
        before = s
        for left, right in _WRAPPER_PAIRS:
            if len(s) >= 2 and s.startswith(left) and s.endswith(right):
                s = s[len(left) : len(s) - len(right)].strip()
                break
        s = _CMD_PREFIX_RE.sub("", s, count=1).strip()
        if s == before:
            break
    return s


def _is_clean_single_url(candidate: str) -> bool:
    if not _SCHEME_RE.match(candidate) or not _URL_CHARSET_RE.fullmatch(candidate):
        return False
    lowered = candidate.lower()
    if lowered.count("http://") + lowered.count("https://") != 1:
        return False
    try:
        parts = urlsplit(candidate)
    except ValueError:
        return False
    host = parts.hostname or ""
    return bool(host and _HOST_RE.fullmatch(host) and "." in host)


def _strip_cell_borders(seg: str) -> str:
    s = seg.strip()
    s = _LEADING_BORDER_RE.sub("", s).strip()
    s = _TRAILING_BORDER_RE.sub("", s).strip()
    return s


def _collect_wrapped_url(sub: str) -> str:
    """Collect a URL starting at ``sub`` (which begins with http/https), rejoining wrapped lines."""
    parts: list[str] = []
    for i, line in enumerate(sub.splitlines()):
        seg = _strip_cell_borders(line)
        if not seg:
            break
        tok = _URL_CHARSET_RE.match(seg)
        if tok is None:
            break
        first_chunk = tok.group(0)
        rest = seg[tok.end() :].strip("│║ \t")
        if i == 0:
            parts.append(first_chunk)
            # Same-line trailing non-URL tokens (e.g. CLI flags after a space) end the URL.
            if rest:
                break
            continue
        # Continuation lines must be pure URL fragments, not another URL or extra prose/flags.
        if rest or not _URL_CHARSET_RE.fullmatch(seg):
            break
        low = first_chunk.lower()
        if "http://" in low or "https://" in low:
            break
        parts.append(first_chunk)
    return "".join(parts)


def normalize_link_input(raw: str | None) -> tuple[str, bool]:
    """Return ``(cleaned_text, meaningful_change)`` for pasted link-like input.

    ``meaningful_change`` is ``True`` only when internal formatting was fixed
    (hard-wrapped lines rejoined, or a URL extracted out of surrounding prose),
    so ordinary surrounding whitespace or shell quotes stay quiet.
    """
    orig = raw or ""
    s = _strip_wrappers(orig)
    trimmed_orig = orig.lstrip("\ufeff").strip()

    # Fast path: already a clean single-line URL (outer quotes/spaces silently trimmed).
    if _is_clean_single_url(s) and not _WHITESPACE_RE.search(s):
        return s, False

    scheme_m = _FIRST_SCHEME_RE.search(s)
    if scheme_m is not None:
        cand = _collect_wrapped_url(s[scheme_m.start() :])
        cand = cand.rstrip(".,;，。；、")
        if cand and _is_clean_single_url(cand):
            return cand, True

    return trimmed_orig, False
