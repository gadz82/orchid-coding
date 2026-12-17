"""Durable run-event store contract: ordering, retention, bounds and migration."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path

import aiosqlite
import pytest

from orchid_coding.store import CodingRun, OrchidSQLiteCodingStore
from orchid_coding.store.migrations import MIGRATIONS

NOW = "2026-01-01T00:00:00+00:00"
LATER = "2026-01-01T00:05:00+00:00"


def _run(run_id: str = "run-1") -> CodingRun:
    return CodingRun(
        id=run_id,
        goal="Add progress events",
        status="running",
        workspace_path="/fake/worktrees/run-1",
        created_at=NOW,
        updated_at=NOW,
    )


@pytest.mark.asyncio
async def test_append_assigns_monotonic_sequences_without_a_run_row(tmp_path: Path) -> None:
    store = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    await store.open()
    try:
        first = await store.append_run_event(
            "queued-run",
            "run.queued",
            {"status": "queued", "detail": "waiting"},
            at=NOW,
            retention_limit=10,
        )
        await store.append_run_event(
            "queued-run",
            "run.started",
            {"status": "running"},
            at=LATER,
            retention_limit=10,
        )
        listed = await store.list_run_events("queued-run")
        filtered = await store.list_run_events("queued-run", after_seq=1)
        limited = await store.list_run_events("queued-run", after_seq=0, limit=1)
        bounds = await store.run_event_bounds("queued-run")
        empty_bounds = await store.run_event_bounds("other-run")
    finally:
        await store.close()

    assert (first.run_id, first.seq, first.event_type) == ("queued-run", 1, "run.queued")
    assert first.payload == {"status": "queued", "detail": "waiting"}
    assert first.created_at == NOW
    assert first.type == "run.queued"
    assert first.timestamp == NOW
    assert [(item.seq, item.event_type) for item in listed] == [(1, "run.queued"), (2, "run.started")]
    assert [item.seq for item in filtered] == [2]
    assert [item.seq for item in limited] == [1]
    assert bounds == (1, 2, 2)
    assert empty_bounds == (0, 0, 0)

    connection = sqlite3.connect(store.path)
    try:
        payload_text = connection.execute(
            "SELECT payload FROM coding_run_events WHERE run_id = ? AND seq = 2",
            ("queued-run",),
        ).fetchone()[0]
    finally:
        connection.close()
    assert payload_text == '{"status":"running"}'
    assert json.loads(payload_text) == {"status": "running"}


@pytest.mark.asyncio
async def test_retention_prunes_oldest_rows_atomically_and_keeps_monotonic_ids(tmp_path: Path) -> None:
    store = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    await store.open()
    try:
        for index in range(5):
            await store.append_run_event(
                "run-1",
                "run.started",
                {"index": index},
                at=NOW,
                retention_limit=3,
            )
        retained = await store.list_run_events("run-1")
        bounds = await store.run_event_bounds("run-1")
        next_event = await store.append_run_event(
            "run-1",
            "run.completed",
            {"status": "completed"},
            at=LATER,
            retention_limit=3,
        )
        after = await store.list_run_events("run-1")
        after_bounds = await store.run_event_bounds("run-1")
    finally:
        await store.close()

    assert [item.seq for item in retained] == [3, 4, 5]
    assert bounds == (3, 5, 3)
    assert next_event.seq == 6
    assert [item.seq for item in after] == [4, 5, 6]
    assert after_bounds == (4, 6, 3)


@pytest.mark.asyncio
async def test_concurrent_appends_keep_unique_ordered_sequences(tmp_path: Path) -> None:
    store = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    await store.open()
    try:
        events = await asyncio.gather(
            *(
                store.append_run_event(
                    "run-1",
                    "task.started",
                    {"index": index},
                    at=NOW,
                    retention_limit=100,
                )
                for index in range(20)
            )
        )
        listed = await store.list_run_events("run-1")
    finally:
        await store.close()

    assert sorted(event.seq for event in events) == list(range(1, 21))
    assert [item.seq for item in listed] == list(range(1, 21))


@pytest.mark.asyncio
async def test_event_store_rejects_invalid_inputs(tmp_path: Path) -> None:
    store = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    await store.open()
    try:
        with pytest.raises(ValueError):
            await store.append_run_event("", "run.started", {}, at=NOW, retention_limit=1)
        with pytest.raises(ValueError):
            await store.append_run_event("run-1", "", {}, at=NOW, retention_limit=1)
        with pytest.raises(TypeError):
            await store.append_run_event("run-1", "run.started", [], at=NOW, retention_limit=1)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            await store.append_run_event("run-1", "run.started", {}, at=NOW, retention_limit=0)
        with pytest.raises(ValueError):
            await store.list_run_events("run-1", after_seq=-1)
        with pytest.raises(ValueError):
            await store.list_run_events("run-1", limit=0)
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_v004_database_upgrades_to_v005_idempotently(tmp_path: Path) -> None:
    path = tmp_path / "coding.db"
    async with aiosqlite.connect(path) as connection:
        connection.row_factory = aiosqlite.Row
        for migration in MIGRATIONS[:-1]:
            await migration.up(connection)
        await connection.execute(
            """
            CREATE TABLE _coding_migrations (
                version TEXT PRIMARY KEY,
                description TEXT NOT NULL DEFAULT '',
                applied_at TEXT NOT NULL
            )
            """
        )
        await connection.executemany(
            "INSERT INTO _coding_migrations (version, description, applied_at) VALUES (?, ?, ?)",
            [(migration.VERSION, migration.DESCRIPTION, NOW) for migration in MIGRATIONS[:-1]],
        )
        await connection.execute(
            """
            INSERT INTO coding_runs (
                id, goal, status, workspace_path, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            ("legacy-run", "legacy goal", "completed", "/tmp/old", NOW, NOW),
        )
        await connection.commit()

    store = OrchidSQLiteCodingStore(path)
    await store.open()
    try:
        legacy = await store.get_run("legacy-run")
        event = await store.append_run_event(
            "legacy-run", "run.started", {"status": "running"}, at=LATER, retention_limit=5
        )
        await store.close()
        await store.open()
        listed = await store.list_run_events("legacy-run")
    finally:
        await store.close()

    assert legacy is not None and legacy.goal == "legacy goal"
    assert event.seq == 1
    assert [item.seq for item in listed] == [1]

    connection = sqlite3.connect(path)
    try:
        versions = connection.execute("SELECT version FROM _coding_migrations ORDER BY version").fetchall()
        columns = {row[1] for row in connection.execute("PRAGMA table_info(coding_run_events)")}
        fks = list(connection.execute("PRAGMA foreign_key_list(coding_run_events)"))
        indexes = {row[1] for row in connection.execute("PRAGMA index_list(coding_run_events)")}
    finally:
        connection.close()
    assert [version for (version,) in versions] == ["001", "002", "003", "004", "005", "006"]
    assert columns == {"run_id", "seq", "event_type", "payload", "created_at"}
    assert fks == []
    assert "coding_run_events_run_seq_idx" in indexes
