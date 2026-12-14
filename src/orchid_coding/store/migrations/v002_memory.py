"""Additive v002 metadata for v1 skill activations (memory fields follow).

The migration is intentionally idempotent at the column level: a v0 database
created by :mod:`v001_initial` has the reserved activation table but not the
task/source/outcome columns. Fresh databases and upgraded v0 databases converge
on the same schema. The memory-promotion fields are added by the P-107 prompt to
this same additive migration before the v1 release.
"""

from __future__ import annotations

from typing import Any

VERSION = "002"
DESCRIPTION = "Add skill activation metadata and indexes"

_ACTIVATION_COLUMNS: dict[str, str] = {
    "task_id": "TEXT",
    "source_path": "TEXT",
    "body_sha256": "TEXT",
    "outcome": "TEXT",
    "skipped_commands_json": "TEXT",
}
_INDEXES = (
    "CREATE INDEX IF NOT EXISTS coding_skill_activations_run_idx ON coding_skill_activations (run_id, task_id)",
)


async def up(connection: Any) -> None:
    cursor = await connection.execute("PRAGMA table_info(coding_skill_activations)")
    existing = {row["name"] for row in await cursor.fetchall()}
    for column, kind in _ACTIVATION_COLUMNS.items():
        if column not in existing:
            await connection.execute(f"ALTER TABLE coding_skill_activations ADD COLUMN {column} {kind}")
    for statement in _INDEXES:
        await connection.execute(statement)
    await connection.commit()
