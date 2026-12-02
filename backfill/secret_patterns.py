"""Secret-shaped values in text, each replaced by a marker naming its kind, so the sentence around
it still reads and extracts. Deterministic patterns, no model: a secret pasted as bare prose, or in
a format no pattern knows, passes through.

Standard library only: the plugin's history backfill ships a byte copy
(``integrations/claude-code/backfill/secret_patterns.py``) and scrubs before anything leaves the
person's machine; the Claude Code receiver scrubs every hook again before anything is recorded. A
test holds the two copies equal.
"""

from __future__ import annotations

import re
from collections import Counter
from typing import Any

MARK = "[secret:{}]"

_NOT_PLACEHOLDER = r"(?!\$|<|\{|%|\[secret:|os\.environ|process\.env|env\.)"
_VALUE = r"[^\s'\",;}()\]]"
_LITERAL = r"[^\s'\",;}()\[\]\\/]"
_CODE = (
    rf"(?![A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+(?!{_LITERAL}))"
    rf"(?!{_LITERAL}*\.\.\.)"
    r"(?!\d+:)"
)
"""What an assigned value looks like when it is code rather than a secret: a dotted name
(``settings.admin_password``), an ellipsis, a grep line number (``12:``). With ``_LITERAL``, which
holds no bracket, backslash or slash and so ends a value at one, an assignment is a secret only when
its value is a bare or quoted literal that stops at whitespace, a quote or punctuation.

What this misses, knowingly: a password holding a slash, backslash or bracket (base64 with ``/``
included), two words joined by a dot (``correct.horse``), one ending in ``...`` or starting with
digits and a colon, and a default written inside compose interpolation (``${DB_PASSWORD:-x}``)."""

PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (kind, re.compile(rx))
    for kind, rx in (
        (
            "private key block",
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)",
        ),
        ("anthropic key", r"\bsk-ant-[A-Za-z0-9_-]{20,}"),
        ("openai-style key", r"\bsk-(?!ant-)[A-Za-z0-9_-]{20,}"),
        ("github token", r"\b(?:ghp|gho|ghs|ghu|ghr|github_pat)_[A-Za-z0-9_]{20,}"),
        ("aws access key", r"\bAKIA[0-9A-Z]{16}\b"),
        ("google api key", r"\bAIza[0-9A-Za-z_-]{35}\b"),
        ("slack token", r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
        ("jwt", r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
        ("bombos token", r"\bbmb_[A-Za-z0-9_-]{16,}"),
        ("bearer header", r"(?i)\bbearer\s+(?P<v>[A-Za-z0-9._~+/-]{16,}=*)"),
        ("url with credentials", r"\b[a-z][a-z0-9+.-]*://[^\s/:@]+:(?P<v>[^\s/@]{4,})@"),
        (
            "password flag",
            r"(?i)--(?:password|passwd|token|secret|api-key)(?:=|\s+)"
            rf"(?P<v>{_NOT_PLACEHOLDER}{_VALUE}{{4,}})",
        ),
        (
            "password assignment",
            r"(?i)(?<![\[\w-])(?<!\$\{)[\w-]*"
            r"(?:password|passwd|pwd|secret|api_?key|access_?key|token)\b['\"]?"
            rf"\s*[:=]\s*['\"]?{_CODE}"
            rf"(?P<v>{_NOT_PLACEHOLDER}{_LITERAL}{{8,}})(?!{_LITERAL}|[(\[\\/])",
        ),
    )
)
"""Each kind and its pattern; a pattern's group ``v`` is the value replaced, else the whole match.
The key formats come first, so a known key inside an assignment is named by its format."""

_PROSE_KEY = re.compile(r"(?i)(?:password|passwd|pwd|secret|token|api_?key|access_?key):[ \t]+")
_WORDS_BEFORE = re.compile(r"\w[^\S\n]+$")


def _prose(m: re.Match[str]) -> bool:
    """A sentence that names a secret and goes on in words: a bare key word after other words on
    its line, a colon, and a value of letters alone ("create a new fine-grained token: Settings →
    Developer settings", "minted on the tenant's first secret: inserted with ON CONFLICT", two
    lines of Lou's recorded Claude Code sessions). A config line starts with its key, so
    ``  password: hunterhunter`` is still caught, and so is a value holding a digit or a symbol."""
    if not m.group("v").isalpha():
        return False
    if not _PROSE_KEY.fullmatch(m.string, m.start(), m.start("v")):
        return False
    line_start = m.string.rfind("\n", 0, m.start()) + 1
    return bool(_WORDS_BEFORE.search(m.string, line_start, m.start()))


KEPT = frozenset(
    {
        "session_id",
        "prompt_id",
        "tool_use_id",
        "agent_id",
        "agentId",
        "agent_type",
        "hook_event_name",
        "tool_name",
        "source",
        "cwd",
        "transcript_path",
        "file_path",
        "notebook_path",
        "path",
        "bombos",
    }
)
"""Payload keys never scrubbed, at any depth: Claude Code's ids, the event, paths, and the
plugin's own ``bombos`` key, which the receiver keys and references by."""


def scrub(text: str) -> tuple[str, Counter[str]]:
    """``text`` with every secret-shaped value replaced by its marker, and the count per kind. A
    lone surrogate (text cut inside a character, or bytes decoded in the wrong code page) becomes
    U+FFFD, since nothing downstream can encode it (Lou, 12 November 2026: one crashed a landing)."""
    counts: Counter[str] = Counter()
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        text = text.encode("utf-8", "surrogatepass").decode("utf-8", "replace")
    for kind, pattern in PATTERNS:

        def mark(m: re.Match[str], kind: str = kind, pattern: re.Pattern[str] = pattern) -> str:
            if kind == "password assignment" and _prose(m):
                return m.group(0)
            counts[kind] += 1
            if "v" in pattern.groupindex:
                start, end = m.span("v")
                whole = m.group(0)
                offset = m.start()
                return whole[: start - offset] + MARK.format(kind) + whole[end - offset :]
            return MARK.format(kind)

        text = pattern.sub(mark, text)
    return text, counts


def scrub_payload(value: Any) -> tuple[Any, Counter[str]]:
    """A copy of a hook payload with every string scrubbed but those under a ``KEPT`` key."""
    counts: Counter[str] = Counter()

    def walk(v: Any) -> Any:
        if isinstance(v, str):
            out, found = scrub(v)
            counts.update(found)
            return out
        if isinstance(v, dict):
            return {k: (x if k in KEPT else walk(x)) for k, x in v.items()}
        if isinstance(v, list):
            return [walk(x) for x in v]
        if isinstance(v, tuple):
            return tuple(walk(x) for x in v)
        return v

    return walk(value), counts


__all__ = ["KEPT", "MARK", "PATTERNS", "scrub", "scrub_payload"]
