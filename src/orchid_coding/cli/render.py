"""Human-output rendering helpers shared by the CLI, REPL and approvals.

Every helper keeps the exact information in plain mode (the text visible with
ANSI removed is preserved) and only adds colour and non-colour cues through the
semantic tokens in :mod:`orchid_coding.cli.theme`. Machine output (``--json``)
never passes through these helpers.
"""

from __future__ import annotations

from typing import Final

from .theme import ColorMode, paint, token_for

__all__ = [
    "ColorMode",
    "render_diff",
    "render_error",
    "render_heading",
    "render_markdown",
    "render_metadata",
    "render_prompt",
    "render_repo_map",
    "render_risk",
    "render_status",
    "render_success",
    "render_warning",
    "status_symbol",
    "status_token",
]

_STATUS_TOKENS: Final[dict[str, str]] = {
    "completed": "status_completed",
    "success": "status_completed",
    "submitted": "status_completed",
    "feedback_sent": "status_completed",
    "active": "status_completed",
    "paused": "status_paused",
    "failed": "status_failed",
    "partial": "status_failed",
    "rejected": "error",
    "aborted": "status_aborted",
    "cancelled": "status_aborted",
    "stale": "warning",
    "conflicted": "warning",
    "proposed": "warning",
}
_RISK_TOKENS: Final[dict[str, str]] = {
    "low": "risk_low",
    "medium": "risk_medium",
    "high": "risk_high",
}


def status_token(status: str) -> str:
    """Return the semantic token name for a run/status value."""

    return _STATUS_TOKENS.get(str(status).strip().lower(), "metadata")


def status_symbol(status: str) -> str:
    """Return the non-colour symbol for a status value."""

    return token_for(status_token(status)).symbol


def _paint(text: str, token: str, mode: ColorMode) -> str:
    return paint(text, token, mode=mode)


# ORCHID-MEM: 01a27f99-3aaf-7b4a-b7f3-c006ca20961f — Semantic CLI render helpers: status/risk/diff/approval/output formatting with plain preservation.
def render_heading(text: str, *, mode: ColorMode = "plain") -> str:
    """Render a section/heading line."""

    return _paint(text, "heading", mode)


def render_status(
    status: str,
    *,
    mode: ColorMode = "plain",
    prefix: str | None = "status",
) -> str:
    """Render a status value with its token colour and non-colour symbol."""

    symbol = status_symbol(status)
    value = f"{status} {symbol}".strip()
    text = f"{prefix}: {value}" if prefix else value
    return _paint(text, status_token(status), mode)


def render_warning(message: str, *, mode: ColorMode = "plain", prefix: str = "warning") -> str:
    """Render a warning with the warning token and label."""

    text = f"{prefix}: {message}" if prefix else message
    return _paint(text, "warning", mode)


def render_error(code: str, message: str | None = None, *, mode: ColorMode = "plain") -> str:
    """Render a stable error code plus concise detail without a traceback."""

    text = f"{code}: {message}" if message else code
    return _paint(text, "error", mode)


def render_risk(risk: str, *, mode: ColorMode = "plain", prefix: str = "risk") -> str:
    """Render a risk level with a label and non-colour symbol."""

    key = str(risk).strip().lower()
    token_name = _RISK_TOKENS.get(key, "warning")
    symbol = token_for(token_name).symbol
    value = f"{risk} {symbol}".strip()
    text = f"{prefix}: {value}" if prefix else value
    return _paint(text, token_name, mode)


def _diff_token(line: str, in_hunk: bool) -> tuple[str, bool]:
    """Classify one diff line; file headers only count before a hunk starts."""

    if line.startswith("diff --git "):
        return "metadata", False
    if line.startswith("index "):
        return "metadata", in_hunk
    if not in_hunk and line.startswith(("--- ", "+++ ")):
        return "metadata", False
    if line.startswith("@@"):
        return "diff_context", True
    if line.startswith("+"):
        return "diff_add", in_hunk
    if line.startswith("-"):
        return "diff_remove", in_hunk
    return "diff_context", in_hunk


def render_diff(diff: str, *, mode: ColorMode = "plain") -> str:
    """Render a unified diff; line prefixes and text stay intact in every mode."""

    if mode == "plain":
        return diff
    lines: list[str] = []
    in_hunk = False
    for line in diff.split("\n"):
        if not line:
            lines.append("")
            continue
        token, in_hunk = _diff_token(line, in_hunk)
        lines.append(paint(line, token, mode=mode))
    return "\n".join(lines)


def render_metadata(text: str, *, mode: ColorMode = "plain") -> str:
    """Render metadata/key-value lines."""

    return _paint(text, "metadata", mode)


def render_prompt(text: str, *, mode: ColorMode = "plain") -> str:
    """Render an interactive prompt prefix or prompt line."""

    return _paint(text, "prompt", mode)


def render_success(text: str, *, mode: ColorMode = "plain") -> str:
    """Render a success confirmation line."""

    return _paint(text, "success", mode)


def render_repo_map(text: str, *, mode: ColorMode = "plain") -> str:
    """Render the repository map, preserving its exact plain text."""

    if mode == "plain":
        return text
    lines = []
    for line in text.split("\n"):
        token = "heading" if line.startswith("#") else "metadata"
        lines.append(paint(line, token, mode=mode) if line else "")
    return "\n".join(lines)


def render_markdown(markdown: str, *, mode: ColorMode = "plain") -> str:
    """Render report Markdown with semantic headings and diff lines."""

    if mode == "plain":
        return markdown
    lines: list[str] = []
    in_diff = False
    diff_in_hunk = False
    for line in markdown.split("\n"):
        if line.strip().startswith("```"):
            if line.strip().lower().startswith("```diff"):
                in_diff = True
                diff_in_hunk = False
                lines.append(paint(line, "metadata", mode=mode))
            elif in_diff:
                in_diff = False
                diff_in_hunk = False
                lines.append(paint(line, "metadata", mode=mode))
            else:
                lines.append(line)
            continue
        if in_diff:
            if not line:
                lines.append("")
                continue
            token, diff_in_hunk = _diff_token(line, diff_in_hunk)
            lines.append(paint(line, token, mode=mode))
        elif line.startswith("#"):
            lines.append(paint(line, "heading", mode=mode))
        else:
            lines.append(line)
    return "\n".join(lines)
