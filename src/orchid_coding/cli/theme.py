"""Accessible semantic theme tokens, ANSI styling and deterministic colour mode.

The palette uses only standard 8-colour ANSI foreground codes (30-37) plus bold
control sequences; it never fixes a white/black foreground, so the terminal's
own default background keeps contrast on both dark and light themes. Every
token also carries a non-colour label or symbol so status, risk and diff
meaning never depends on colour alone. No automatic light/dark probing or UI
dependency is used.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Final, Literal

ColorMode = Literal["color", "plain"]
ColorChoice = Literal["auto", "always", "never"]

RESET: Final[str] = "\x1b[0m"

__all__ = [
    "RESET",
    "TOKENS",
    "ColorChoice",
    "ColorMode",
    "ThemeToken",
    "paint",
    "resolve_color_mode",
    "token_for",
    "token_names",
]


@dataclass(frozen=True)
class ThemeToken:
    """One semantic output token: ANSI style plus a non-colour label/symbol."""

    name: str
    ansi: str
    label: str
    symbol: str

    @property
    def style(self) -> str:
        """Alias for the ANSI style sequence."""

        return self.ansi


def _token(name: str, ansi: str, label: str, symbol: str) -> ThemeToken:
    return ThemeToken(name=name, ansi=ansi, label=label, symbol=symbol)


# Standard 8-colour ANSI + bold only. Cyan/green/yellow/red/magenta are readable
# as foreground colours on both dark and light terminal backgrounds when bold;
# no fixed white/black (30/37/90/97) foreground is ever emitted.
_THEME_TOKENS: dict[str, ThemeToken] = {
    "heading": _token("heading", "\x1b[1;36m", "heading", "#"),
    "status_completed": _token("status_completed", "\x1b[1;32m", "completed", "✓"),
    "status_paused": _token("status_paused", "\x1b[1;33m", "paused", "⏸"),
    "status_failed": _token("status_failed", "\x1b[1;31m", "failed", "✗"),
    "status_aborted": _token("status_aborted", "\x1b[1;35m", "aborted", "■"),
    "warning": _token("warning", "\x1b[1;33m", "warning", "!"),
    "error": _token("error", "\x1b[1;31m", "error", "✗"),
    "risk_low": _token("risk_low", "\x1b[32m", "low", "●"),
    "risk_medium": _token("risk_medium", "\x1b[1;33m", "medium", "▲"),
    "risk_high": _token("risk_high", "\x1b[1;31m", "high", "!!!"),
    "diff_add": _token("diff_add", "\x1b[32m", "add", "+"),
    "diff_remove": _token("diff_remove", "\x1b[31m", "remove", "-"),
    "diff_context": _token("diff_context", "\x1b[36m", "context", "│"),
    "metadata": _token("metadata", "\x1b[36m", "metadata", "•"),
    "prompt": _token("prompt", "\x1b[1;36m", "prompt", ">"),
    "success": _token("success", "\x1b[1;32m", "success", "✓"),
}
TOKENS: Mapping[str, ThemeToken] = MappingProxyType(_THEME_TOKENS)


def token_names() -> tuple[str, ...]:
    """Return the complete token registry in deterministic order."""

    return tuple(TOKENS)


def token_for(name: str) -> ThemeToken:
    """Return one token by name or raise ``KeyError`` for an unknown token."""

    try:
        return TOKENS[name]
    except KeyError as exc:
        raise KeyError(f"unknown theme token {name!r}") from exc


def paint(text: str, token: str | ThemeToken, *, mode: ColorMode = "plain") -> str:
    """Apply a token's ANSI style in colour mode, preserving exact plain text.

    Each line is styled independently so resets never leak across newlines.
    Plain mode returns the input unchanged.
    """

    if mode not in {"plain", "color"}:
        raise ValueError("mode must be 'color' or 'plain'")
    if mode == "plain" or not text:
        return text
    if isinstance(token, str):
        token = token_for(token)
    return "\n".join(f"{token.ansi}{line}{RESET}" if line else "" for line in text.split("\n"))


# ORCHID-MEM: 01a27f99-3a7a-7261-b568-399d7c3093de — Semantic CLI theme: token palette, ANSI styling and deterministic colour-mode resolution.
def resolve_color_mode(explicit: str, *, stream: Any, env: Mapping[str, str]) -> ColorMode:
    """Resolve ``--color`` plus ``NO_COLOR`` and stream TTY state deterministically."""

    choice = (explicit or "").strip().lower()
    if choice not in {"auto", "always", "never"}:
        raise ValueError("--color must be 'auto', 'always' or 'never'")
    if choice == "always":
        return "color"
    if choice == "never":
        return "plain"
    no_color = env.get("NO_COLOR", "")
    if no_color is not None and str(no_color) != "":
        return "plain"
    try:
        isatty = getattr(stream, "isatty", None)
        if callable(isatty) and bool(isatty()):
            return "color"
    except Exception:  # noqa: BLE001 - a broken stream must deterministically fall back to plain
        return "plain"
    return "plain"
