"""Additive tenant ownership for HTTP/Bloom coding runs."""

from __future__ import annotations

from typing import Any

VERSION = "003"
DESCRIPTION = "Add tenant ownership to coding runs"


async def up(connection: Any) -> None:
    cursor = await connection.execute("PRAGMA table_info(coding_runs)")
    existing = {row["name"] for row in await cursor.fetchall()}
    if "tenant_key" not in existing:
        await connection.execute("ALTER TABLE coding_runs ADD COLUMN tenant_key TEXT")
    await connection.commit()
