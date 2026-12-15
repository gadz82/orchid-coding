"""Coding-memory persistence: v0 upgrade, lifecycle and redaction."""

from __future__ import annotations

from dataclasses import replace

import aiosqlite
import pytest

from orchid_coding.store import CodingMemory, OrchidSQLiteCodingStore
from orchid_coding.store.migrations import v001_initial
from orchid_coding.store.redacting import RedactingCodingStore

NOW = "2026-12-14T10:00:00+00:00"
SECRET = "sk-" + "a" * 24


def _item(memory_id: str = "memory-1", **overrides: object) -> CodingMemory:
    values: dict[str, object] = {
        "id": memory_id,
        "scope": "tenant",
        "statement": "The repository builds with make -C workspace-py.",
        "created_at": NOW,
        "kind": "convention",
        "source_scope": "run",
        "proposed_scope": "tenant",
        "confidence": 0.9,
        "evidence": ({"kind": "path", "value": "Makefile", "run_id": None},),
        "provenance": ("run-1",),
        "status": "active",
        "expires_at": "2027-03-14T10:00:00+00:00",
        "updated_at": NOW,
    }
    values.update(overrides)
    return CodingMemory(**values)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_recording_and_updating_a_memory_item(tmp_path) -> None:
    store = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    await store.open()
    try:
        await store.record_memory(_item())
        await store.record_memory(
            replace(
                _item(),
                evidence=({"kind": "command", "value": "make test", "run_id": "run-1"},),
            )
        )
        loaded = await store.get_memory("memory-1")
        updated = await store.update_memory(
            "memory-1",
            at="2026-12-15T10:00:00+00:00",
            status="stale",
            statement="The repository builds with make.",
        )
        listed = await store.list_memory(scope="tenant", status="stale")
    finally:
        await store.close()

    assert loaded is not None
    assert loaded.statement.startswith("The repository builds")
    assert loaded.evidence[0]["value"] == "make test"
    assert updated.status == "stale"
    assert updated.statement == "The repository builds with make."
    assert updated.updated_at == "2026-12-15T10:00:00+00:00"
    assert [item.id for item in listed] == ["memory-1"]


@pytest.mark.asyncio
async def test_a_v0_memory_row_loads_unchanged(tmp_path) -> None:
    path = tmp_path / "coding.db"
    async with aiosqlite.connect(path) as connection:
        await v001_initial.up(connection)
        await connection.execute(
            """CREATE TABLE _coding_migrations (
                version TEXT PRIMARY KEY,
                description TEXT NOT NULL DEFAULT '',
                applied_at TEXT NOT NULL
            )"""
        )
        await connection.execute(
            "INSERT INTO _coding_migrations (version, description, applied_at) VALUES (?, ?, ?)",
            ("001", v001_initial.DESCRIPTION, NOW),
        )
        await connection.execute(
            "INSERT INTO coding_memory (id, scope, content, created_at) VALUES (?, ?, ?, ?)",
            ("old-memory", "tenant", "old convention", NOW),
        )
        await connection.commit()

    store = OrchidSQLiteCodingStore(path)
    await store.open()
    try:
        loaded = await store.get_memory("old-memory")
        columns = await _columns(store)
    finally:
        await store.close()

    assert loaded is not None
    assert loaded.statement == "old convention"
    assert loaded.status == "active"
    assert loaded.updated_at == NOW
    assert "evidence_json" in columns
    assert "expires_at" in columns


@pytest.mark.asyncio
async def test_the_redacting_store_redacts_memory_text_before_persistence(tmp_path) -> None:
    raw = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    await raw.open()
    store = RedactingCodingStore(raw)
    try:
        await store.record_memory(
            _item(
                statement=f"remember the token {SECRET}",
                evidence=({"kind": "command", "value": f"deploy --token={SECRET}", "run_id": "run-1"},),
            )
        )
        await store.update_memory(
            "memory-1",
            at=NOW,
            statement=f"updated token {SECRET}",
            evidence=({"kind": "command", "value": f"test --token={SECRET}", "run_id": "run-1"},),
        )
        loaded = await store.get_memory("memory-1")
    finally:
        await raw.close()

    assert loaded is not None
    assert SECRET not in loaded.statement
    assert SECRET not in str(loaded.evidence)
    assert "[REDACTED:" in loaded.statement


async def _columns(store: OrchidSQLiteCodingStore) -> set[str]:
    connection = await aiosqlite.connect(store.path)
    try:
        cursor = await connection.execute("PRAGMA table_info(coding_memory)")
        return {row[1] for row in await cursor.fetchall()}
    finally:
        await connection.close()
