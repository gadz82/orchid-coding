"""Sandboxed coding run mode for the Orchid AI framework.

The curated public surface (facade, task/result types, CLI) arrives with the
facade prompt; this module keeps the package importable and versioned while the
config and store layers are built.
"""

from __future__ import annotations

__version__ = "0.1.0"

__all__ = ["__version__"]
