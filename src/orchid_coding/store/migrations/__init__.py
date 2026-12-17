"""Ordered coding store migrations.

The runner lives in :mod:`orchid_coding.store.sqlite`; it applies each module's
``up(conn)`` once and records the version in ``_coding_migrations``. The
storage plugin's runner is deliberately not imported.
"""

from __future__ import annotations

from types import ModuleType

from . import (
    v001_initial,
    v002_memory,
    v003_tenant,
    v004_memory_tenant,
    v005_run_events,
    v006_symbol_cache_metadata,
)

__all__ = [
    "MIGRATIONS",
    "v001_initial",
    "v002_memory",
    "v003_tenant",
    "v004_memory_tenant",
    "v005_run_events",
    "v006_symbol_cache_metadata",
]

MIGRATIONS: tuple[ModuleType, ...] = (
    v001_initial,
    v002_memory,
    v003_tenant,
    v004_memory_tenant,
    v005_run_events,
    v006_symbol_cache_metadata,
)
