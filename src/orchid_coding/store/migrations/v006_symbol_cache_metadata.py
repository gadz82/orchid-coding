"""Additive symbol-cache version/scope metadata and eviction index."""

from __future__ import annotations

from typing import Any

VERSION = "006"
DESCRIPTION = "Add symbol cache backend version, scope metadata and pruning index"

_COLUMNS: tuple[tuple[str, str], ...] = (
    ("backend_version", "TEXT NOT NULL DEFAULT ''"),
    ("scope_hash", "TEXT NOT NULL DEFAULT ''"),
    ("target_include_hash", "TEXT NOT NULL DEFAULT ''"),
    ("target_exclude_hash", "TEXT NOT NULL DEFAULT ''"),
    ("last_used_at", "TEXT"),
)


async def up(connection: Any) -> None:
    cursor = await connection.execute("PRAGMA table_info(coding_symbol_cache)")
    existing = {row[1] for row in await cursor.fetchall()}
    for name, definition in _COLUMNS:
        if name not in existing:
            await connection.execute(f"ALTER TABLE coding_symbol_cache ADD COLUMN {name} {definition}")
    await connection.execute(
        """
        CREATE INDEX IF NOT EXISTS coding_symbol_cache_repo_scope_idx
            ON coding_symbol_cache (repo_root, scope_hash, backend_version)
        """
    )
    await connection.commit()
