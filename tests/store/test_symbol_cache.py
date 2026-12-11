"""Symbol cache store operations and per-file invalidation."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest_asyncio

from orchid_coding.store import OrchidSQLiteCodingStore
from orchid_coding.store.base import CodingSymbolCache

NOW = "2026-12-11T09:00:00+00:00"
LATER = "2026-12-11T10:00:00+00:00"


@pytest_asyncio.fixture
async def store(tmp_path: Path) -> Any:
    coding_store = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    await coding_store.open()
    yield coding_store
    await coding_store.close()


def _entry(
    *,
    repo_root: str = "/repo",
    path: str = "src/app.py",
    sha256: str = "a" * 64,
    payload: dict[str, Any] | None = None,
    updated_at: str = NOW,
) -> CodingSymbolCache:
    return CodingSymbolCache(
        repo_root=repo_root,
        path=path,
        sha256=sha256,
        symbols=payload
        or {
            "path": path,
            "module_doc": "",
            "imports": [],
            "symbols": [{"qualname": "main", "kind": "function"}],
            "resolved_by": "python",
        },
        updated_at=updated_at,
    )


async def test_put_and_get_round_trip_the_exact_key_and_payload(
    store: OrchidSQLiteCodingStore,
) -> None:
    entry = _entry()
    await store.put_symbol_cache(entry)

    found = await store.get_symbol_cache("/repo", "src/app.py", "a" * 64)

    assert found == entry
    assert found is not None
    assert found.symbols["symbols"][0]["qualname"] == "main"
    assert found.updated_at == NOW


async def test_a_different_hash_is_a_miss(store: OrchidSQLiteCodingStore) -> None:
    await store.put_symbol_cache(_entry())

    assert await store.get_symbol_cache("/repo", "src/app.py", "b" * 64) is None


async def test_a_different_path_or_root_is_a_miss(store: OrchidSQLiteCodingStore) -> None:
    await store.put_symbol_cache(_entry())

    assert await store.get_symbol_cache("/repo", "src/other.py", "a" * 64) is None
    assert await store.get_symbol_cache("/other", "src/app.py", "a" * 64) is None


async def test_putting_a_new_hash_drops_the_older_one_for_the_path(
    store: OrchidSQLiteCodingStore,
) -> None:
    await store.put_symbol_cache(_entry(sha256="a" * 64))
    await store.put_symbol_cache(_entry(sha256="b" * 64, updated_at=LATER))

    assert await store.get_symbol_cache("/repo", "src/app.py", "a" * 64) is None
    found = await store.get_symbol_cache("/repo", "src/app.py", "b" * 64)
    assert found is not None
    assert found.updated_at == LATER
    connection = sqlite3.connect(store.path)
    try:
        count = connection.execute(
            "SELECT COUNT(*) FROM coding_symbol_cache WHERE repo_root = ? AND path = ?",
            ("/repo", "src/app.py"),
        ).fetchone()[0]
    finally:
        connection.close()
    assert count == 1


async def test_putting_the_same_hash_twice_is_idempotent(store: OrchidSQLiteCodingStore) -> None:
    first = await store.put_symbol_cache(_entry())
    second = await store.put_symbol_cache(_entry(updated_at=LATER))

    assert first.sha256 == second.sha256
    found = await store.get_symbol_cache("/repo", "src/app.py", "a" * 64)
    assert found is not None
    connection = sqlite3.connect(store.path)
    try:
        count = connection.execute("SELECT COUNT(*) FROM coding_symbol_cache").fetchone()[0]
    finally:
        connection.close()
    assert count == 1


async def test_a_missing_row_returns_none(store: OrchidSQLiteCodingStore) -> None:
    assert await store.get_symbol_cache("/repo", "src/app.py", "a" * 64) is None


async def test_the_payload_is_json_serialisable(store: OrchidSQLiteCodingStore) -> None:
    entry = _entry(
        payload={
            "path": "src/app.py",
            "module_doc": "Doc.",
            "imports": ["src.models"],
            "symbols": [{"qualname": "main", "kind": "function", "lineno": 1}],
            "resolved_by": "python",
        }
    )

    await store.put_symbol_cache(entry)
    found = await store.get_symbol_cache(entry.repo_root, entry.path, entry.sha256)

    assert found is not None
    assert isinstance(found.symbols, dict)
    assert found.symbols["imports"] == ["src.models"]
