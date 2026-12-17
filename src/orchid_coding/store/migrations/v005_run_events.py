"""Additive durable run events for progress streams and replay."""

from __future__ import annotations

from typing import Any

VERSION = "005"
DESCRIPTION = "Add durable coding run events"


async def up(connection: Any) -> None:
    await connection.execute(
        """
        CREATE TABLE IF NOT EXISTS coding_run_events (
            run_id      TEXT NOT NULL,
            seq         INTEGER NOT NULL,
            event_type  TEXT NOT NULL,
            payload     TEXT NOT NULL,
            created_at  TEXT NOT NULL,
            PRIMARY KEY (run_id, seq)
        )
        """
    )
    await connection.execute(
        """
        CREATE INDEX IF NOT EXISTS coding_run_events_run_seq_idx
            ON coding_run_events (run_id, seq)
        """
    )
    await connection.commit()
