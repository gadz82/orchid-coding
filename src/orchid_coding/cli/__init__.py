"""The coding CLI entry point package; the Typer app lives in :mod:`app`."""

from __future__ import annotations

from .app import app, build_app
from .render import (
    render_diff,
    render_error,
    render_heading,
    render_markdown,
    render_metadata,
    render_prompt,
    render_repo_map,
    render_risk,
    render_status,
    render_success,
    render_warning,
)
from .theme import TOKENS, ThemeToken, resolve_color_mode

__all__ = [
    "TOKENS",
    "ThemeToken",
    "app",
    "build_app",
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
    "resolve_color_mode",
]
