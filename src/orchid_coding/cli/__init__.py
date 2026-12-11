"""The coding CLI entry point package; the Typer app lives in :mod:`app`."""

from __future__ import annotations

from .app import app, build_app

__all__ = ["app", "build_app"]
