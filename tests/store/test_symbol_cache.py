"""Symbol cache store operations and per-file invalidation."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio

from orchid_coding.store import CodingSymbolCache, OrchidSQLiteCodingStore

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


def _entry_with(
    *,
    repo_root: str = "/repo",
    path: str = "src/app.py",
    sha256: str = "a" * 64,
    updated_at: str = NOW,
    backend_version: str = "",
    scope_hash: str = "",
    target_include_hash: str = "",
    target_exclude_hash: str = "",
    last_used_at: str | None = None,
    symbols: dict[str, Any] | None = None,
) -> CodingSymbolCache:
    return CodingSymbolCache(
        repo_root=repo_root,
        path=path,
        sha256=sha256,
        symbols=symbols
        or {
            "path": path,
            "module_doc": "",
            "imports": [],
            "symbols": [{"qualname": "main", "kind": "function"}],
            "resolved_by": "python",
        },
        updated_at=updated_at,
        backend_version=backend_version,
        scope_hash=scope_hash,
        target_include_hash=target_include_hash,
        target_exclude_hash=target_exclude_hash,
        last_used_at=last_used_at,
    )


async def test_extended_metadata_round_trip_and_key_filtering(store: OrchidSQLiteCodingStore) -> None:
    entry = _entry_with(
        backend_version="backend-v2",
        scope_hash="scope-a",
        target_include_hash="inc-a",
        target_exclude_hash="exc-a",
        last_used_at=LATER,
    )
    await store.put_symbol_cache(entry)

    found = await store.get_symbol_cache(
        "/repo",
        "src/app.py",
        "a" * 64,
        backend_version="backend-v2",
        scope_hash="scope-a",
        target_include_hash="inc-a",
        target_exclude_hash="exc-a",
    )
    assert found == entry
    assert found is not None
    assert found.last_used_at == LATER
    assert found.backend_version == "backend-v2"
    assert found.scope_hash == "scope-a"
    assert found.target_include_hash == "inc-a"
    assert found.target_exclude_hash == "exc-a"

    # Non-matching version/scope/target metadata is a miss.
    assert await store.get_symbol_cache("/repo", "src/app.py", "a" * 64, backend_version="backend-v1") is None
    assert await store.get_symbol_cache("/repo", "src/app.py", "a" * 64, scope_hash="other") is None
    assert await store.get_symbol_cache("/repo", "src/app.py", "a" * 64, target_include_hash="other") is None
    assert await store.get_symbol_cache("/repo", "src/app.py", "a" * 64, target_exclude_hash="other") is None
    # Empty metadata remains the legacy lookup and matches the row.
    assert await store.get_symbol_cache("/repo", "src/app.py", "a" * 64) == entry


async def test_legacy_rows_with_empty_metadata_are_misses_for_versioned_lookups(
    store: OrchidSQLiteCodingStore,
) -> None:
    legacy = _entry()
    await store.put_symbol_cache(legacy)

    assert await store.get_symbol_cache("/repo", "src/app.py", "a" * 64, backend_version="v1") is None
    assert await store.get_symbol_cache("/repo", "src/app.py", "a" * 64, scope_hash="scope-a") is None
    assert await store.get_symbol_cache("/repo", "src/app.py", "a" * 64) == legacy


async def test_list_symbol_cache_filters_repo_scope_and_backend(store: OrchidSQLiteCodingStore) -> None:
    await store.put_symbol_cache(
        _entry_with(path="src/a.py", sha256="a" * 64, backend_version="v1", scope_hash="scope-a")
    )
    await store.put_symbol_cache(
        _entry_with(path="src/b.py", sha256="b" * 64, backend_version="v1", scope_hash="scope-a")
    )
    await store.put_symbol_cache(
        _entry_with(path="src/c.py", sha256="c" * 64, backend_version="v2", scope_hash="scope-a")
    )
    await store.put_symbol_cache(
        _entry_with(repo_root="/other", path="src/d.py", sha256="d" * 64, backend_version="v1", scope_hash="scope-a")
    )

    assert [row.path for row in await store.list_symbol_cache("/repo")] == [
        "src/a.py",
        "src/b.py",
        "src/c.py",
    ]
    assert [row.path for row in await store.list_symbol_cache("/repo", scope_hash="scope-a")] == [
        "src/a.py",
        "src/b.py",
        "src/c.py",
    ]
    assert [row.path for row in await store.list_symbol_cache("/repo", backend_version="v1")] == [
        "src/a.py",
        "src/b.py",
    ]
    assert [row.path for row in await store.list_symbol_cache("/repo", scope_hash="scope-a", backend_version="v2")] == [
        "src/c.py"
    ]
    assert await store.list_symbol_cache("/repo", scope_hash="missing") == []


async def test_delete_symbol_cache_batches_paths_and_filters_keys(store: OrchidSQLiteCodingStore) -> None:
    await store.put_symbol_cache(_entry_with(path="src/a.py", sha256="a" * 64, backend_version="v1", scope_hash="s1"))
    await store.put_symbol_cache(_entry_with(path="src/b.py", sha256="b" * 64, backend_version="v1", scope_hash="s1"))
    await store.put_symbol_cache(_entry_with(path="src/c.py", sha256="c" * 64, backend_version="v2", scope_hash="s1"))
    await store.put_symbol_cache(_entry_with(path="src/d.py", sha256="d" * 64, backend_version="v1", scope_hash="s2"))

    assert await store.delete_symbol_cache("/repo", [], scope_hash="s1") == 0
    removed = await store.delete_symbol_cache("/repo", ["src/a.py", "src/b.py", "src/missing.py"], backend_version="v1")
    assert removed == 2
    assert [row.path for row in await store.list_symbol_cache("/repo")] == ["src/c.py", "src/d.py"]
    assert await store.delete_symbol_cache("/repo", ["src/c.py"], scope_hash="s2") == 0
    assert await store.delete_symbol_cache("/repo", ["src/c.py"], scope_hash="s1", backend_version="v2") == 1
    assert [row.path for row in await store.list_symbol_cache("/repo")] == ["src/d.py"]


async def test_prune_symbol_cache_evicts_oldest_with_deterministic_tie_breaker(
    store: OrchidSQLiteCodingStore,
) -> None:
    await store.put_symbol_cache(_entry_with(path="src/c.py", sha256="c" * 64, updated_at=NOW, last_used_at=NOW))
    await store.put_symbol_cache(_entry_with(path="src/a.py", sha256="a" * 64, updated_at=NOW, last_used_at=LATER))
    await store.put_symbol_cache(_entry_with(path="src/b.py", sha256="b" * 64, updated_at=NOW, last_used_at=NOW))
    await store.put_symbol_cache(
        _entry_with(
            path="src/d.py",
            sha256="d" * 64,
            updated_at="2026-12-11T11:00:00+00:00",
            last_used_at="2026-12-11T11:00:00+00:00",
        )
    )

    assert await store.prune_symbol_cache("/repo", 2) == 2
    remaining = [row.path for row in await store.list_symbol_cache("/repo")]
    # a.py has the newest last_used_at; d.py has the newest updated_at; b/c tie on both and path breaks it.
    assert remaining == ["src/a.py", "src/d.py"]
    assert await store.prune_symbol_cache("/repo", 2) == 0

    for bad in (0, -1, True, "2"):
        with pytest.raises(ValueError):
            await store.prune_symbol_cache("/repo", bad)  # type: ignore[arg-type]


async def test_symbol_cache_stats_report_counts_without_symbol_content(store: OrchidSQLiteCodingStore) -> None:
    secret = "symbol-secret-body"
    await store.put_symbol_cache(
        _entry_with(
            path="src/a.py",
            sha256="a" * 64,
            backend_version="v1",
            scope_hash="s1",
            symbols={"path": "src/a.py", "resolved_by": "text", "secret": secret},
        )
    )
    await store.put_symbol_cache(_entry_with(path="src/b.py", sha256="b" * 64, backend_version="v1", scope_hash="s1"))
    await store.put_symbol_cache(_entry_with(path="src/c.py", sha256="c" * 64, backend_version="v2", scope_hash="s2"))
    await store.put_symbol_cache(_entry_with(repo_root="/other", path="src/d.py", sha256="d" * 64))

    stats = await store.symbol_cache_stats("/repo")
    assert stats == {"entries": 3, "scopes": 2}
    assert secret not in repr(stats)
    assert await store.symbol_cache_stats() == {"entries": 4, "scopes": 3}


async def test_put_symbol_cache_redaction_and_redacting_wrapper_forwarding(tmp_path: Path) -> None:
    from orchid_coding.store.redacting import RedactingCodingStore

    inner = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    await inner.open()
    try:
        wrapped = RedactingCodingStore(inner)
        secret_root = "/work/ghp_secret1234567890abcdef/repo"
        secret_path = "src/sk-secret1234567890abcdef.py"
        entry = _entry_with(
            repo_root=secret_root,
            path=secret_path,
            updated_at=NOW,
            backend_version="v1",
            scope_hash="s1",
            symbols={
                "path": secret_path,
                "resolved_by": "text",
                "doc": "api_key=sk-secret1234567890abcdef",
            },
        )
        await wrapped.put_symbol_cache(entry)
        found = await wrapped.get_symbol_cache(
            secret_root, secret_path, "a" * 64, backend_version="v1", scope_hash="s1"
        )
        assert found is not None
        assert found.repo_root == secret_root and found.path == secret_path
        assert "sk-secret" not in repr(found.symbols)
        assert [row.path for row in await wrapped.list_symbol_cache(secret_root, scope_hash="s1")] == [secret_path]
        assert await wrapped.prune_symbol_cache(secret_root, 5) == 0
        assert (await wrapped.symbol_cache_stats(secret_root))["entries"] == 1
        assert await wrapped.delete_symbol_cache(secret_root, [secret_path], scope_hash="s1") == 1
    finally:
        await inner.close()


async def test_migration_v006_upgrades_v005_rows_idempotently_and_keeps_defaults(tmp_path: Path) -> None:
    import aiosqlite

    from orchid_coding.store.migrations import MIGRATIONS, v006_symbol_cache_metadata

    path = tmp_path / "legacy.db"
    async with aiosqlite.connect(path) as connection:
        connection.row_factory = aiosqlite.Row
        for migration in MIGRATIONS[:-1]:
            await migration.up(connection)
        await connection.execute(
            "CREATE TABLE _coding_migrations (version TEXT PRIMARY KEY, description TEXT NOT NULL DEFAULT '', applied_at TEXT NOT NULL)"
        )
        await connection.executemany(
            "INSERT INTO _coding_migrations (version, description, applied_at) VALUES (?, ?, ?)",
            [(migration.VERSION, migration.DESCRIPTION, NOW) for migration in MIGRATIONS[:-1]],
        )
        await connection.execute(
            "INSERT INTO coding_symbol_cache (repo_root, path, sha256, symbols, updated_at) VALUES (?, ?, ?, ?, ?)",
            (
                "/repo",
                "src/legacy.py",
                "e" * 64,
                '{"path":"src/legacy.py","resolved_by":"text","symbols":[]}',
                NOW,
            ),
        )
        await connection.commit()

    store = OrchidSQLiteCodingStore(path)
    await store.open()
    try:
        legacy = await store.get_symbol_cache("/repo", "src/legacy.py", "e" * 64)
        assert legacy is not None
        assert (legacy.backend_version, legacy.scope_hash) == ("", "")
        assert legacy.target_include_hash == "" and legacy.target_exclude_hash == ""
        assert legacy.last_used_at is None
        connection = sqlite3.connect(path)
        try:
            columns = {row[1] for row in connection.execute("PRAGMA table_info(coding_symbol_cache)")}
            indexes = {row[1] for row in connection.execute("PRAGMA index_list(coding_symbol_cache)")}
        finally:
            connection.close()
        assert {
            "backend_version",
            "scope_hash",
            "target_include_hash",
            "target_exclude_hash",
            "last_used_at",
        } <= columns
        assert "coding_symbol_cache_repo_scope_idx" in indexes
        # Running up again is idempotent and keeps rows readable.
        async with aiosqlite.connect(path) as connection:
            await v006_symbol_cache_metadata.up(connection)
    finally:
        await store.close()


async def test_migration_v006_register_is_last_and_versions_include_006(tmp_path: Path) -> None:
    from orchid_coding.store.migrations import MIGRATIONS

    assert [migration.VERSION for migration in MIGRATIONS] == ["001", "002", "003", "004", "005", "006"]


async def test_symbol_cache_metadata_and_helpers_round_trip(tmp_path: Path) -> None:
    from orchid_coding.symbols.cache import SymbolCache
    from orchid_coding.symbols.repo_map import FileEntry

    inner = OrchidSQLiteCodingStore(tmp_path / "cache.db")
    await inner.open()
    try:
        root = tmp_path / "repo"
        root.mkdir()
        clock = lambda: datetime(2026, 12, 11, 9, 0, tzinfo=UTC)
        cache = SymbolCache(
            inner,
            root,
            backend_version="backend-v2",
            scope_hash="scope-a",
            target_include_hash="inc",
            target_exclude_hash="exc",
            max_entries=2,
            clock=clock,
        )
        entry = FileEntry(
            path="src/app.py",
            module_doc="",
            imports=(),
            symbols=(),
            resolved_by="python",
        )
        assert await cache.get("src/app.py", "a" * 64) is None
        assert cache.misses == 1
        await cache.put("src/app.py", "a" * 64, entry)
        assert cache.parsed == 1
        assert cache.entries == 1
        assert await cache.get("src/app.py", "a" * 64) == entry
        assert cache.hits == 1
        row = (await inner.list_symbol_cache(str(root.resolve())))[0]
        assert (row.backend_version, row.scope_hash) == ("backend-v2", "scope-a")
        assert (row.target_include_hash, row.target_exclude_hash) == ("inc", "exc")
        assert row.last_used_at is not None and row.updated_at == row.last_used_at

        wrong_scope = SymbolCache(inner, root, backend_version="backend-v2", scope_hash="scope-b", max_entries=2)
        assert await wrong_scope.get("src/app.py", "a" * 64) is None
        assert wrong_scope.misses == 1

        for index, path in enumerate(("src/one.py", "src/two.py"), start=1):
            await cache.put(
                path,
                str(index) * 64,
                FileEntry(path=path, module_doc="", imports=(), symbols=(), resolved_by="python"),
            )
        stats = cache.stats()
        assert stats["entries"] == 2
        assert stats["evicted"] >= 1
        assert stats["parsed"] == 3
        assert stats["hits"] == 1
        assert stats["misses"] == 1
        assert set(stats) == {"hits", "misses", "entries", "evicted", "parsed"}
        listed = await cache.list_entries()
        assert len(listed) == 2
        assert all(row.scope_hash == "scope-a" for row in listed)
        assert await cache.delete(["src/one.py"]) == 1
        assert cache.entries == 1
        assert await cache.prune() == 0
        with pytest.raises(ValueError):
            await cache.prune(0)
        with pytest.raises(ValueError):
            SymbolCache(inner, root, max_entries=-1)
        with pytest.raises(ValueError):
            SymbolCache(inner, root, max_entries=True)  # type: ignore[arg-type]
    finally:
        await inner.close()


async def test_concurrent_prune_is_atomic_and_reports_actual_deletions(store: OrchidSQLiteCodingStore) -> None:
    for index in range(5):
        await store.put_symbol_cache(
            _entry_with(
                path=f"src/f{index}.py",
                sha256=str(index) * 64,
                updated_at=f"2026-12-11T0{index}:00:00+00:00",
                last_used_at=f"2026-12-11T0{index}:00:00+00:00",
            )
        )

    results = await asyncio.gather(
        store.prune_symbol_cache("/repo", 2),
        store.prune_symbol_cache("/repo", 2),
        store.prune_symbol_cache("/repo", 2),
    )

    assert sum(results) == 3
    assert len(await store.list_symbol_cache("/repo")) == 2
    assert (await store.symbol_cache_stats("/repo"))["entries"] == 2


async def test_put_symbol_cache_validates_metadata_types(store: OrchidSQLiteCodingStore) -> None:
    for field_name in ("backend_version", "scope_hash", "target_include_hash", "target_exclude_hash"):
        entry = _entry_with()
        object.__setattr__(entry, field_name, 123)
        with pytest.raises(ValueError, match=field_name):
            await store.put_symbol_cache(entry)


async def test_symbol_cache_bounded_eviction_is_repo_wide_across_scopes_and_instances(tmp_path: Path) -> None:
    from orchid_coding.symbols.cache import SymbolCache
    from orchid_coding.symbols.repo_map import FileEntry

    inner = OrchidSQLiteCodingStore(tmp_path / "bounded.db")
    await inner.open()
    try:
        root = tmp_path / "repo"
        root.mkdir()
        repo = str(root.resolve())

        def entry(path: str) -> FileEntry:
            return FileEntry(path=path, module_doc="", imports=(), symbols=(), resolved_by="python")

        scope_b = SymbolCache(inner, root, scope_hash="scope-b", max_entries=2)
        await scope_b.put("src/b1.py", "1" * 64, entry("src/b1.py"))
        await scope_b.put("src/b2.py", "2" * 64, entry("src/b2.py"))
        assert len(await inner.list_symbol_cache(repo)) == 2

        scope_a = SymbolCache(inner, root, scope_hash="scope-a", max_entries=2)
        await scope_a.put("src/a.py", "3" * 64, entry("src/a.py"))
        rows = await inner.list_symbol_cache(repo)
        assert len(rows) == 2
        assert scope_a.entries == 2
        assert {row.path for row in rows} == {"src/b2.py", "src/a.py"}

        # Two independent cache instances sharing the store and bound.
        other = tmp_path / "repo2"
        other.mkdir()
        other_repo = str(other.resolve())
        first = SymbolCache(inner, other, max_entries=1)
        second = SymbolCache(inner, other, max_entries=1)
        await first.put("src/x.py", "4" * 64, entry("src/x.py"))
        await second.put("src/y.py", "5" * 64, entry("src/y.py"))
        rows2 = await inner.list_symbol_cache(other_repo)
        assert len(rows2) == 1
        assert rows2[0].path == "src/y.py"
        assert second.entries == 1

        # Stale instances both load {a,b} before writes; one adds c (prune to 2),
        # then the stale one overwrites a at the bound and must still prune.
        stale_root = tmp_path / "repo3"
        stale_root.mkdir()
        stale_repo = str(stale_root.resolve())
        loader_one = SymbolCache(inner, stale_root, max_entries=2)
        await loader_one.put("src/a.py", "6" * 64, entry("src/a.py"))
        await loader_one.put("src/b.py", "7" * 64, entry("src/b.py"))
        stale_one = SymbolCache(inner, stale_root, max_entries=2)
        stale_two = SymbolCache(inner, stale_root, max_entries=2)
        assert await stale_one._load_repo_state()
        assert await stale_two._load_repo_state()
        await stale_two.put("src/c.py", "9" * 64, entry("src/c.py"))
        assert len(await inner.list_symbol_cache(stale_repo)) == 2
        await stale_one.put("src/a.py", "8" * 64, entry("src/a.py"))
        assert len(await inner.list_symbol_cache(stale_repo)) == 2
    finally:
        await inner.close()


async def test_symbol_cache_first_put_uses_lightweight_path_query_without_symbol_payloads(tmp_path: Path) -> None:
    from orchid_coding.symbols.cache import SymbolCache
    from orchid_coding.symbols.repo_map import FileEntry

    class NoSymbolPayloadListStore:
        def __init__(self, inner: OrchidSQLiteCodingStore) -> None:
            self._inner = inner

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

        async def list_symbol_cache(self, *args: Any, **kwargs: Any) -> Any:
            raise AssertionError("first put must not read symbol payload rows")

    inner = OrchidSQLiteCodingStore(tmp_path / "light.db")
    await inner.open()
    try:
        root = tmp_path / "repo"
        root.mkdir()
        await inner.put_symbol_cache(
            _entry_with(
                repo_root=str(root.resolve()),
                path="src/existing.py",
                sha256="1" * 64,
            )
        )
        proxy = NoSymbolPayloadListStore(inner)
        cache = SymbolCache(proxy, root, max_entries=10)  # type: ignore[arg-type]
        entry = FileEntry(path="src/new.py", module_doc="", imports=(), symbols=(), resolved_by="python")
        await cache.put("src/new.py", "2" * 64, entry)

        assert cache.parsed == 1
        assert cache.entries == 2
        assert len(await inner.list_symbol_cache(str(root.resolve()))) == 2
    finally:
        await inner.close()
