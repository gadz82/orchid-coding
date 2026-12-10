"""POSIX-style glob matching for repository-relative paths.

``**`` is recursive only when it is a complete path segment; ``*`` and ``?``
never cross a separator, and character classes follow fnmatch syntax. The
matcher is shared by configuration validation and the edit applier so both
enforce the same target scope.
"""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import PurePath

__all__ = [
    "GlobPatternError",
    "compile_pattern",
    "has_glob_magic",
    "matches",
]


class GlobPatternError(ValueError):
    """A pattern cannot be translated into a matcher."""


def has_glob_magic(pattern: str) -> bool:
    """Return whether a pattern contains a glob metacharacter."""

    return any(char in pattern for char in "*?[")


@lru_cache(maxsize=512)
def compile_pattern(pattern: str) -> re.Pattern[str]:
    """Compile a repository-relative glob into an anchored regular expression."""

    if not pattern:
        raise GlobPatternError("pattern must not be empty")
    if pattern.startswith(("/", "\\")):
        raise GlobPatternError("pattern must be repository-relative")

    segments = pattern.split("/")
    parts = ["^"]
    for index, segment in enumerate(segments):
        if segment == "**":
            if index == len(segments) - 1:
                parts.append(".*")
            else:
                parts.append("(?:[^/]+/)*")
            continue
        parts.append(_translate_segment(segment))
        if index != len(segments) - 1:
            parts.append("/")
    parts.append("$")
    try:
        return re.compile("".join(parts))
    except re.error as exc:
        raise GlobPatternError(str(exc)) from exc


def matches(path: str | PurePath, pattern: str) -> bool:
    """Return whether a POSIX path matches a repository-relative glob."""

    candidate = path.as_posix() if isinstance(path, PurePath) else str(path)
    return compile_pattern(pattern).match(candidate) is not None


def _translate_segment(segment: str) -> str:
    parts: list[str] = []
    index = 0
    while index < len(segment):
        char = segment[index]
        if char == "*":
            parts.append("[^/]*")
        elif char == "?":
            parts.append("[^/]")
        elif char == "[":
            translated, index = _translate_class(segment, index)
            parts.append(translated)
        else:
            parts.append(re.escape(char))
        index += 1
    return "".join(parts)


def _translate_class(segment: str, start: int) -> tuple[str, int]:
    index = start + 1
    negated = False
    if index < len(segment) and segment[index] in "!^":
        negated = True
        index += 1
    body_start = index
    if index < len(segment) and segment[index] == "]":
        index += 1
    while index < len(segment) and segment[index] != "]":
        index += 1
    if index >= len(segment):
        raise GlobPatternError(f"unterminated character class in {segment!r}")

    body = segment[body_start:index]
    if "/" in body:
        raise GlobPatternError("character classes must not contain '/'")
    escaped = _escape_class_body(body)
    if negated:
        return f"[^/{escaped}]", index
    return f"[{escaped}]", index


def _escape_class_body(body: str) -> str:
    escaped: list[str] = []
    for char in body:
        if char in "\\^[]":
            escaped.append("\\" + char)
        else:
            escaped.append(char)
    return "".join(escaped)
