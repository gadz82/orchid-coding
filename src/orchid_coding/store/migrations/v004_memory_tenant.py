"""Additive tenant ownership for coding memory rows."""

from __future__ import annotations

from typing import Any

VERSION = "004"
DESCRIPTION = "Add tenant ownership to coding memory"


async def up(connection: Any) -> None:
    cursor = await connection.execute("PRAGMA table_info(coding_memory)")
    existing = {row["name"] for row in await cursor.fetchall()}
    if "tenant_key" not in existing:
        await connection.execute("ALTER TABLE coding_memory ADD COLUMN tenant_key TEXT")
    await connection.execute("CREATE INDEX IF NOT EXISTS coding_memory_tenant_idx ON coding_memory (tenant_key)")
    await connection.commit()
