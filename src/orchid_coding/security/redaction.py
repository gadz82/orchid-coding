"""Detect and redact credential-shaped text before it reaches a durable store.

The patterns are deliberately narrow: a marker is replaced only when it matches a
well-known token prefix or a key/value assignment. The same function is used by
the store decorator and the report builder, so a value cannot be redacted in the
report but persist raw in the database.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any

__all__ = [
    "RedactionPattern",
    "redact_secrets",
    "redact_value",
    "redaction_markers",
]

_REDACTED = "[REDACTED:{kind}]"
RedactionPattern = tuple[str, re.Pattern[str], str | Callable[[re.Match[str]], str]]


def _redacted(kind: str) -> str:
    return _REDACTED.format(kind=kind)


def _redact_credential(match: re.Match[str]) -> str:
    return f"{match.group(1)}=[REDACTED:credential]"


_CREDENTIAL_ASSIGNMENT = re.compile(
    r"(?i)(password|passwd|secret|token|api[_-]?key)['\"]?\s*[:=]\s*['\"]?(?!\[REDACTED:)([^\s'\"]{8,})"
)
_SECRET_PATTERNS: tuple[RedactionPattern, ...] = (
    (
        "private-key",
        re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.DOTALL),
        _redacted("private-key"),
    ),
    ("openai-key", re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"), _redacted("openai-key")),
    ("github-token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"), _redacted("github-token")),
    ("github-pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"), _redacted("github-pat")),
    ("aws-key", re.compile(r"\bAKIA[0-9A-Z]{16}\b"), _redacted("aws-key")),
    ("slack-token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"), _redacted("slack-token")),
    ("bearer", re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{16,}"), _redacted("bearer")),
    ("credential", _CREDENTIAL_ASSIGNMENT, _redact_credential),
)


# ORCHID-MEM: 01a26996-032e-7948-bd1d-b47dc55e8911 — Shared secret detector; one policy for the store boundary and the report.
def redact_secrets(
    text: str,
    *,
    extra_patterns: Sequence[RedactionPattern] = (),
) -> tuple[str, int]:
    """Return ``text`` with detected secrets replaced and the replacement count."""

    if not isinstance(text, str):
        text = str(text)
    total = 0
    for _kind, pattern, replacement in (*_SECRET_PATTERNS, *extra_patterns):
        text, count = pattern.subn(replacement, text)
        total += count
    return text, total


def redact_value(
    value: Any,
    *,
    extra_patterns: Sequence[RedactionPattern] = (),
) -> Any:
    """Recursively redact every string in a mapping/list/tuple value.

    Mapping keys are redacted too: a caller can put a credential in a key as
    easily as in a value, and the store serialises both.
    """

    if isinstance(value, str):
        return redact_secrets(value, extra_patterns=extra_patterns)[0]
    if isinstance(value, Mapping):
        return {
            redact_secrets(str(key), extra_patterns=extra_patterns)[0]: redact_value(
                item, extra_patterns=extra_patterns
            )
            for key, item in value.items()
        }
    if isinstance(value, tuple):
        return tuple(redact_value(item, extra_patterns=extra_patterns) for item in value)
    if isinstance(value, list):
        return [redact_value(item, extra_patterns=extra_patterns) for item in value]
    return value


def redaction_markers(text: str) -> int:
    """Count the markers a previous redaction left in ``text``."""

    return text.count("[REDACTED:")
