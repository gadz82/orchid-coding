"""Additive v002 metadata for v1 skill activations and memory promotion.

The migration is intentionally idempotent at the column level: a v0 database
created by :mod:`v001_initial` has the reserved activation/memory tables but not
the v1 metadata columns. Fresh databases and upgraded v0 databases converge on
the same schema.
"""

from __future__ import annotations

from typing import Any

VERSION = "002"
DESCRIPTION = "Add skill activation and memory promotion metadata"

_ACTIVATION_COLUMNS: dict[str, str] = {
    "task_id": "TEXT",
    "source_path": "TEXT",
    "body_sha256": "TEXT",
    "outcome": "TEXT",
    "skipped_commands_json": "TEXT",
}
_MEMORY_COLUMNS: dict[str, str] = {
    "kind": "TEXT",
    "statement": "TEXT",
    "source_scope": "TEXT",
    "proposed_scope": "TEXT",
    "confidence": "REAL",
    "evidence_json": "TEXT",
    "provenance_json": "TEXT",
    "status": "TEXT DEFAULT 'active'",
    "expires_at": "TEXT",
    "promoted_at": "TEXT",
    "updated_at": "TEXT",
}
_RUN_COLUMNS: dict[str, str] = {"tenant_key": "TEXT"}
_INDEXES = (
    "CREATE INDEX IF NOT EXISTS coding_skill_activations_run_idx ON coding_skill_activations (run_id, task_id)",
    "CREATE INDEX IF NOT EXISTS coding_memory_scope_status_idx ON coding_memory (scope, status)",
    "CREATE INDEX IF NOT EXISTS coding_memory_expires_idx ON coding_memory (expires_at)",
)


async def up(connection: Any) -> None:
    cursor = await connection.execute("PRAGMA table_info(coding_skill_activations)")
    existing = {row["name"] for row in await cursor.fetchall()}
    for column, kind in _ACTIVATION_COLUMNS.items():
        if column not in existing:
            await connection.execute(f"ALTER TABLE coding_skill_activations ADD COLUMN {column} {kind}")
    cursor = await connection.execute("PRAGMA table_info(coding_memory)")
    existing_memory = {row["name"] for row in await cursor.fetchall()}
    for column, kind in _MEMORY_COLUMNS.items():
        if column not in existing_memory:
            await connection.execute(f"ALTER TABLE coding_memory ADD COLUMN {column} {kind}")
    cursor = await connection.execute("PRAGMA table_info(coding_runs)")
    existing_runs = {row["name"] for row in await cursor.fetchall()}
    for column, kind in _RUN_COLUMNS.items():
        if column not in existing_runs:
            await connection.execute(f"ALTER TABLE coding_runs ADD COLUMN {column} {kind}")
    for statement in _INDEXES:
        await connection.execute(statement)
    await connection.commit()
