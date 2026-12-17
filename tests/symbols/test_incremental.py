"""Incremental repo-map refresh: parity, git fallback, eviction and evidence."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import statistics
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio

from orchid_coding.store import OrchidSQLiteCodingStore
from orchid_coding.store.redacting import RedactingCodingStore
from orchid_coding.symbols import (
    IncrementalRepoMapRefresher,
    RepoMapBuilder,
    SymbolCache,
    compute_scope_hashes,
)
from orchid_coding.symbols.repo_map import RepoMap

EVIDENCE_JSON = Path(__file__).resolve().parent / "evidence" / "incremental_1000_files.json"
EVIDENCE_MD = Path(__file__).resolve().parent / "evidence" / "incremental_1000_files.md"


def _write(root: Path, relative: str, content: str | bytes) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content, encoding="utf-8")
    return path


def _serialized(repo_map: RepoMap) -> list[dict[str, Any]]:
    return [
        {
            "path": entry.path,
            "module_doc": entry.module_doc,
            "imports": entry.imports,
            "symbols": [symbol.to_payload() for symbol in entry.symbols],
            "resolved_by": entry.resolved_by,
        }
        for entry in repo_map.files
    ]


async def _full(root: Path, **kwargs: Any) -> RepoMap:
    return await RepoMapBuilder(root, **kwargs).build()


def _assert_parity(incremental: RepoMap, full: RepoMap) -> None:
    assert _serialized(incremental) == _serialized(full)
    assert incremental.render(token_budget=10_000) == full.render(token_budget=10_000)


@pytest_asyncio.fixture
async def store(tmp_path: Path) -> Any:
    coding_store = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    await coding_store.open()
    yield coding_store
    await coding_store.close()


@pytest.mark.asyncio
async def test_incremental_parity_across_add_modify_delete_rename_ignored_binary_symlink(
    tmp_path: Path, store: OrchidSQLiteCodingStore
) -> None:
    root = tmp_path / "repo"
    _write(root, "src/app.py", "def build() -> int:\n    return 1\n")
    _write(root, "src/other.py", "class Other:\n    pass\n")
    _write(root, "notes.md", "Note: initial\n")
    _write(root, "binary.bin", b"hello\x00world")
    _write(root, ".gitignore", "ignored.py\n")
    _write(root, "ignored.py", "def ignored() -> None:\n    pass\n")
    cache = SymbolCache(store, root)
    builder = RepoMapBuilder(root)
    incremental, stats = await builder.build_with_cache(cache=cache)
    _assert_parity(incremental, await _full(root))
    assert stats["parsed"] == 5
    assert stats["hits"] == 0 and stats["misses"] == 5

    # Add, same-size content change with preserved mtime, delete, rename, untracked, ignored.
    _write(root, "src/added.py", "def added() -> int:\n    return 2\n")
    app = _write(root, "src/app.py", "def build() -> int:\n    return 2\n")
    original_stat = app.stat()
    os.utime(app, (original_stat.st_atime, original_stat.st_mtime))
    (root / "src" / "other.py").unlink()
    old = root / "notes.md"
    (root / "docs").mkdir(exist_ok=True)
    old.rename(root / "docs" / "renamed.md")
    _write(root, "untracked.txt", "fresh untracked\n")
    _write(root, "ignored.py", "def ignored() -> None:\n    return None\n")
    _write(root, "binary.bin", b"new\x00binary")
    target = root / "src" / "link.py"
    os.symlink(app, target)

    incremental2, stats2 = await RepoMapBuilder(root).build_with_cache(cache=cache)
    _assert_parity(incremental2, await _full(root))
    assert stats2["parsed"] == 5  # added, modified app, renamed-add, untracked, modified ignored
    assert stats2["deleted"] == 2  # deleted other.py + renamed-old notes.md
    assert stats2["hits"] == 1  # unchanged .gitignore
    paths = {entry.path for entry in incremental2.files}
    assert "src/link.py" not in paths
    assert "binary.bin" not in paths
    assert "src/other.py" not in paths and "docs/renamed.md" in paths
    assert "untracked.txt" in paths and "ignored.py" in paths


@pytest.mark.asyncio
async def test_incremental_stats_unchanged_entries_not_reparsed_and_deleted_paths_removed(
    tmp_path: Path, store: OrchidSQLiteCodingStore
) -> None:
    root = tmp_path / "repo"
    for index in range(4):
        _write(root, f"src/m{index}.py", f"def f{index}() -> int:\n    return {index}\n")
    cache = SymbolCache(store, root)
    first_builder = RepoMapBuilder(root)
    first, first_stats = await first_builder.build_with_cache(cache=cache)
    assert first_stats["parsed"] == 4 and first_stats["hits"] == 0
    assert len(first.files) == 4

    second_builder = RepoMapBuilder(root)
    second, second_stats = await second_builder.build_with_cache(cache=cache)
    _assert_parity(second, first)
    assert second_stats["parsed"] == 0
    assert second_stats["hits"] == 4 and second_stats["reused"] == 4
    assert second_builder.parsed == [] and second_builder.last_stats == second_stats
    assert cache.hits == 4

    (root / "src" / "m0.py").unlink()
    _write(root, "src/m1.py", "def f1() -> int:\n    return 11\n")
    _write(root, "src/m9.py", "def f9() -> int:\n    return 9\n")
    third_builder = RepoMapBuilder(root)
    third, third_stats = await third_builder.build_with_cache(cache=cache)
    _assert_parity(third, await _full(root))
    assert third_builder.parsed == ["src/m1.py", "src/m9.py"]
    assert third_stats == {
        "hits": 2,
        "misses": 2,
        "parsed": 2,
        "deleted": 1,
        "evicted": 0,
        "reused": 2,
        "entries": 4,
    }
    rows = await store.list_symbol_cache(str(root.resolve()))
    assert {row.path for row in rows} == {"src/m1.py", "src/m2.py", "src/m3.py", "src/m9.py"}


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["include", "exclude", "max_file_bytes", "zero_files"])
async def test_scope_change_rebuilds_full_in_new_scope_and_cleans_old_scope(tmp_path: Path, scenario: str) -> None:
    root = tmp_path / f"repo-{scenario}"
    _write(root, "src/a.py", "def a() -> int:\n    return 1\n")
    _write(root, "docs/b.md", "Documented b.\n")
    _write(root, "big.py", "def big() -> str:\n    return '" + "x" * 120 + "'\n")
    local_store = OrchidSQLiteCodingStore(tmp_path / f"cache-{scenario}.db")
    await local_store.open()
    try:
        cache = SymbolCache(local_store, root)
        await RepoMapBuilder(root).build(cache=cache)
        old_rows = await local_store.list_symbol_cache(str(root.resolve()))
        assert len(old_rows) == 3

        kwargs: dict[str, Any]
        if scenario == "include":
            kwargs = {"include": ("src/**/*.py",)}
            expected_paths = ["src/a.py"]
        elif scenario == "exclude":
            kwargs = {"exclude": ("docs/**",)}
            expected_paths = ["big.py", "src/a.py"]
        elif scenario == "max_file_bytes":
            kwargs = {"max_file_bytes": 60}
            expected_paths = ["docs/b.md", "src/a.py"]
        else:
            kwargs = {"include": ("missing/**/*.py",)}
            expected_paths = []
        scoped_builder = RepoMapBuilder(root, **kwargs)
        scoped, stats = await scoped_builder.build_with_cache(cache=cache)
        full = await RepoMapBuilder(root, **kwargs).build()
        _assert_parity(scoped, full)
        assert [entry.path for entry in scoped.files] == expected_paths
        assert stats["parsed"] == len(expected_paths)
        assert stats["entries"] == len(expected_paths)
        scope_hash, include_hash, exclude_hash = compute_scope_hashes(
            scoped_builder._include,
            scoped_builder._exclude,
            scoped_builder._max_file_bytes,
        )
        rows = await local_store.list_symbol_cache(str(root.resolve()))
        assert [(row.path, row.scope_hash, row.target_include_hash, row.target_exclude_hash) for row in rows] == [
            (path, scope_hash, include_hash, exclude_hash) for path in expected_paths
        ]
        assert cache._scope_hash == scope_hash
    finally:
        await local_store.close()


@pytest.mark.asyncio
async def test_incremental_cache_corrupt_legacy_and_version_mismatch_fallback(
    tmp_path: Path, store: OrchidSQLiteCodingStore
) -> None:
    root = tmp_path / "repo"
    _write(root, "src/a.py", "def a() -> int:\n    return 1\n")
    _write(root, "src/b.py", "def b() -> int:\n    return 2\n")
    cache = SymbolCache(store, root)
    await RepoMapBuilder(root).build(cache=cache)
    path = sqlite3.connect(store.path)
    try:
        path.execute("UPDATE coding_symbol_cache SET symbols = ? WHERE path = ?", ("{not json", "src/a.py"))
        path.commit()
    finally:
        path.close()
    rebuilt, stats = await RepoMapBuilder(root).build_with_cache(cache=cache)
    _assert_parity(rebuilt, await _full(root))
    assert stats["parsed"] == 2  # corrupt list forces clean fallback; both rows validated/replaced

    # Legacy empty metadata rows are misses for versioned/scope lookups.
    path = sqlite3.connect(store.path)
    try:
        path.execute(
            "UPDATE coding_symbol_cache SET backend_version = '', scope_hash = '', target_include_hash = '', target_exclude_hash = ''"
        )
        path.commit()
    finally:
        path.close()
    rebuilt2, stats2 = await RepoMapBuilder(root).build_with_cache(cache=cache)
    _assert_parity(rebuilt2, await _full(root))
    assert stats2["parsed"] == 2
    rows = await store.list_symbol_cache(str(root.resolve()))
    assert rows and all(row.backend_version and row.scope_hash for row in rows)

    # Version mismatch is a miss and reparse.
    path = sqlite3.connect(store.path)
    try:
        path.execute("UPDATE coding_symbol_cache SET backend_version = 'old-backend'")
        path.commit()
    finally:
        path.close()
    rebuilt3, stats3 = await RepoMapBuilder(root).build_with_cache(cache=cache)
    _assert_parity(rebuilt3, await _full(root))
    assert stats3["parsed"] == 2


@pytest.mark.asyncio
async def test_incremental_git_runner_injection_and_failure_fallback(
    tmp_path: Path, store: OrchidSQLiteCodingStore
) -> None:
    root = tmp_path / "repo"
    _write(root, "src/a.py", "def a() -> int:\n    return 1\n")
    cache = SymbolCache(store, root)
    calls: list[tuple[list[str], Path]] = []

    def fake_git(argv: Any, cwd: Path) -> subprocess.CompletedProcess[str]:
        calls.append((list(argv), cwd))
        return subprocess.CompletedProcess(
            list(argv),
            0,
            stdout=" M src/a.py\0?? src/new.py\0R  src/renamed.py\0src/old.py\0D  src/dead.py\0",
            stderr="",
        )

    refresher = IncrementalRepoMapRefresher(root, git_runner=fake_git)
    refreshed, stats = await refresher.refresh(cache)
    _assert_parity(refreshed, await _full(root))
    assert calls and calls[0][0][:4] == ["git", "status", "--porcelain=v1", "-z"]
    assert calls[0][0][-1] == "--untracked-files=all"
    assert calls[0][1] == root.resolve()
    status = refresher.last_git_status
    assert status is not None and status.ok
    assert refresher.last_reconciliation["git_ok"] == 1
    assert refresher.last_reconciliation["git_candidates"] == 5
    assert refresher.last_refreshed_at is not None
    assert "src/a.py" in status.changed and "src/new.py" in status.untracked
    assert "src/dead.py" in status.deleted
    assert ("src/old.py", "src/renamed.py") in status.renamed
    assert stats["parsed"] == 1

    # A missing/failing git binary must fall back cleanly to content hashes.
    failing = IncrementalRepoMapRefresher(
        root,
        git_runner=lambda argv, cwd: (_ for _ in ()).throw(FileNotFoundError("git missing")),
    )
    fallback_map, fallback_stats = await failing.refresh(cache)
    _assert_parity(fallback_map, await _full(root))
    assert failing.last_git_status is not None and not failing.last_git_status.ok
    assert fallback_stats["hits"] == 1

    # Non-git default path (tmp dir without .git) also falls back without raising.
    non_git = IncrementalRepoMapRefresher(root)
    non_git_map, _stats = await non_git.refresh(cache)
    _assert_parity(non_git_map, await _full(root))


@pytest.mark.asyncio
async def test_hit_only_refresh_enforces_lowered_max_entries_and_reports_entries(
    tmp_path: Path, store: OrchidSQLiteCodingStore
) -> None:
    root = tmp_path / "repo"
    for index in range(6):
        _write(root, f"src/m{index}.py", f"def f{index}() -> int:\n    return {index}\n")
    cache = SymbolCache(store, root, max_entries=10)
    await RepoMapBuilder(root).build(cache=cache)
    assert len(await store.list_symbol_cache(str(root.resolve()))) == 6

    tightened, stats = await RepoMapBuilder(root).build_with_cache(cache=cache, max_entries=2)
    full = await _full(root)
    assert _serialized(tightened) == _serialized(full)
    assert stats["parsed"] == 0
    assert stats["misses"] == 0
    assert stats["hits"] == 6
    assert stats["entries"] == 2
    assert stats["evicted"] >= 4
    assert len(await store.list_symbol_cache(str(root.resolve()))) == 2

    warm_cache = SymbolCache(store, root, max_entries=2)
    _map, warm_stats = await RepoMapBuilder(root).build_with_cache(cache=warm_cache)
    assert warm_stats["entries"] == 2
    assert warm_cache.stats()["entries"] == 2


@pytest.mark.asyncio
async def test_incremental_bounded_eviction_stats_and_repo_isolation(
    tmp_path: Path, store: OrchidSQLiteCodingStore
) -> None:
    root_a = tmp_path / "repo-a"
    root_b = tmp_path / "repo-b"
    for index in range(6):
        _write(root_a, f"src/a{index}.py", f"def a{index}() -> int:\n    return {index}\n")
    _write(root_b, "src/b.py", "def b() -> int:\n    return 1\n")
    cache_a = SymbolCache(store, root_a, max_entries=2)
    cache_b = SymbolCache(store, root_b, max_entries=5)
    first, stats = await RepoMapBuilder(root_a).build_with_cache(cache=cache_a)
    _assert_parity(first, await _full(root_a))
    assert len(first.files) == 6
    assert stats["parsed"] == 6
    assert cache_a.stats()["entries"] <= 2
    assert cache_a.stats()["evicted"] >= 4
    rows_a = await store.list_symbol_cache(str(root_a.resolve()))
    assert len(rows_a) <= 2

    second_builder = RepoMapBuilder(root_a)
    second, second_stats = await second_builder.build_with_cache(cache=cache_a)
    _assert_parity(second, await _full(root_a))
    assert second_stats["hits"] <= 2
    assert second_stats["misses"] >= 4
    assert second_stats["parsed"] >= 4
    assert cache_a.stats()["entries"] <= 2

    map_b, _stats_b = await RepoMapBuilder(root_b).build_with_cache(cache=cache_b)
    _assert_parity(map_b, await _full(root_b))
    assert {entry.path for entry in map_b.files} == {"src/b.py"}
    assert len(await store.list_symbol_cache(str(root_b.resolve()))) == 1


@pytest.mark.asyncio
async def test_incremental_concurrent_repeated_builds_and_no_source_bodies_or_secrets(
    tmp_path: Path, store: OrchidSQLiteCodingStore
) -> None:
    root_a = tmp_path / "repo-a"
    root_b = tmp_path / "repo-b"
    body_secret = "BODY_SECRET_MARKER_12345"
    _write(
        root_a,
        "src/a.py",
        f'"""Doc api_key=sk-secret1234567890abcdef."""\n\ndef a() -> int:\n    x = "{body_secret}"\n    return 1\n',
    )
    _write(root_b, "src/b.py", "def b() -> int:\n    return 2\n")
    wrapped = RedactingCodingStore(store)
    cache_a = SymbolCache(wrapped, root_a)
    cache_b = SymbolCache(wrapped, root_b)
    map_a, stats_a = await RepoMapBuilder(root_a).build_with_cache(cache=cache_a)
    map_b, stats_b = await RepoMapBuilder(root_b).build_with_cache(cache=cache_b)
    _assert_parity(map_a, await _full(root_a))
    _assert_parity(map_b, await _full(root_b))
    assert stats_a["parsed"] == 1 and stats_b["parsed"] == 1

    rows = await store.list_symbol_cache(str(root_a.resolve()))
    serialized = json.dumps([row.symbols for row in rows], sort_keys=True)
    assert body_secret not in serialized
    assert "sk-secret" not in serialized

    # Repeated/concurrent builds on the same cache remain deterministic and isolated.
    results = await asyncio.gather(
        RepoMapBuilder(root_a).build(cache=cache_a),
        RepoMapBuilder(root_b).build(cache=cache_b),
        RepoMapBuilder(root_a).build(cache=cache_a),
    )
    assert _serialized(results[0]) == _serialized(results[2])
    assert [entry.path for entry in results[1].files] == ["src/b.py"]
    assert len(await store.list_symbol_cache(str(root_a.resolve()))) == 1
    assert len(await store.list_symbol_cache(str(root_b.resolve()))) == 1


def _perf_content(index: int, revision: int = 0) -> str:
    lines = [f'"""Module {index} revision {revision}."""']
    for item in range(12):
        lines.extend(
            [
                f'def fn_{item}(value: int, label: str = "item-{item}") -> dict[str, int]:',
                f'    """Compute value {item} for module {index} revision {revision}."""',
                f"    total = value + {item} + {index}",
                '    return {"total": total, "label_len": len(label)}',
            ]
        )
    return "\n".join(lines) + "\n"


def _generate_perf_fixture(root: Path, files: int = 1_000) -> None:
    for index in range(files):
        _write(root, f"pkg/mod_{index:04d}.py", _perf_content(index))


@pytest.mark.asyncio
async def test_incremental_1000_file_parity_parse_count_and_speedup_evidence(tmp_path: Path) -> None:
    root = tmp_path / "perf-repo"
    _generate_perf_fixture(root)
    cold_times: list[float] = []
    for run in range(2):
        cache_store = OrchidSQLiteCodingStore(tmp_path / f"cold-{run}.db")
        await cache_store.open()
        try:
            cache = SymbolCache(cache_store, root)
            started = time.perf_counter()
            cold_map, cold_stats = await RepoMapBuilder(root).build_with_cache(cache=cache)
            cold_times.append(time.perf_counter() - started)
            assert len(cold_map.files) == 1_000
            assert cold_stats["parsed"] == 1_000
        finally:
            await cache_store.close()

    warm_store = OrchidSQLiteCodingStore(tmp_path / "warm.db")
    await warm_store.open()
    try:
        warm_cache = SymbolCache(warm_store, root)
        await RepoMapBuilder(root).build(cache=warm_cache)
        incremental_times: list[float] = []
        for revision in range(1, 3):
            for index in (1, 2):
                _write(root, f"pkg/mod_{index:04d}.py", _perf_content(index, revision))
            builder = RepoMapBuilder(root)
            started = time.perf_counter()
            incremental_map, stats = await builder.build_with_cache(cache=warm_cache)
            incremental_times.append(time.perf_counter() - started)
            assert stats["hits"] == 998 and stats["misses"] == 2 and stats["parsed"] == 2
            assert builder.parsed == ["pkg/mod_0001.py", "pkg/mod_0002.py"]
            assert len(incremental_map.files) == 1_000
            full = await _full(root)
            _assert_parity(incremental_map, full)
    finally:
        await warm_store.close()

    cold_median = statistics.median(cold_times)
    incremental_median = statistics.median(incremental_times)
    speedup = cold_median / incremental_median
    assert speedup >= 5.0, f"incremental speedup {speedup:.2f}x below 5x target"

    evidence = json.loads(EVIDENCE_JSON.read_text(encoding="utf-8"))
    assert evidence["schema"] == "orchid-coding-symbol-map-evidence-v1"
    for key in ("method", "commit", "generated_at", "environment", "notes", "fixture"):
        assert evidence.get(key)
    assert isinstance(evidence["environment"], dict) and evidence["environment"]["python"]
    assert evidence["fixture"] == {"files": 1_000, "modified_files": 2, "functions_per_file": 12}
    assert evidence["parsed_modified"] == 2
    repeats = evidence["repeats"]
    assert repeats == 3
    for key in (
        "cold_full_seconds",
        "incremental_seconds",
        "cold_full_parsed_counts",
        "incremental_parsed_counts",
        "incremental_hit_counts",
    ):
        assert isinstance(evidence[key], list) and len(evidence[key]) == repeats
    assert evidence["cold_full_parsed_counts"] == [1_000] * repeats
    assert evidence["incremental_parsed_counts"] == [2] * repeats
    assert evidence["incremental_hit_counts"] == [998] * repeats
    assert evidence["unchanged_not_reparsed"] == all(
        parsed == 2 and hits == 998
        for parsed, hits in zip(
            evidence["incremental_parsed_counts"],
            evidence["incremental_hit_counts"],
            strict=True,
        )
    )
    assert evidence["unchanged_not_reparsed"] is True
    assert evidence["cold_full_median_seconds"] == pytest.approx(statistics.median(evidence["cold_full_seconds"]))
    assert evidence["incremental_median_seconds"] == pytest.approx(statistics.median(evidence["incremental_seconds"]))
    assert evidence["speedup"] == pytest.approx(
        evidence["cold_full_median_seconds"] / evidence["incremental_median_seconds"]
    )
    assert evidence["speedup"] >= 5.0
    assert EVIDENCE_MD.exists() and "1000" in EVIDENCE_MD.read_text(encoding="utf-8")
