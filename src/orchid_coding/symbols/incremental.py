"""Incremental repository-map refresh with versioned cache snapshot and parity.

The refresher reconciles the current target tree's content hashes with a batch
cache snapshot keyed by ``(repo_root, path, sha256, backend_version, scope_hash)``.
Unchanged entries are reused without reparsing; added/modified/renamed-add
entries are parsed and written back; deleted/renamed-old paths are removed.
Git status is consulted as a best-effort candidate hint (injectable seam, no
shell); correctness always comes from the target-tree content hashes.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import inspect
import json
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..store.base import CodingSymbolCache
from .repo_map import FileEntry, RepoMap, _parse_file, _scan_target_files

__all__ = [
    "GitStatus",
    "IncrementalRepoMapRefresher",
    "compute_scope_hashes",
    "default_backend_version",
]

_BACKEND_SCHEMA = "symbol-map-v1"
_GIT_TIMEOUT_SECONDS = 10.0
_DEFAULT_INCLUDE: tuple[str, ...] = ("**/*",)
_DEFAULT_EXCLUDE: tuple[str, ...] = (
    ".git",
    "**/.git",
    "**/.git/**",
    "**/.venv/**",
    "**/__pycache__/**",
    "**/node_modules/**",
    "**/dist/**",
    "**/build/**",
    "**/vendor/**",
    "**/*.pyc",
)


def _tree_sitter_available() -> bool:
    return importlib.util.find_spec("tree_sitter") is not None


def default_backend_version() -> str:
    """Return the cache-key backend version including tree-sitter availability."""

    return f"{_BACKEND_SCHEMA}:tree-sitter={'1' if _tree_sitter_available() else '0'}"


def _canonical_hash(value: Any) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def compute_scope_hashes(
    include: Sequence[str],
    exclude: Sequence[str],
    max_file_bytes: int,
) -> tuple[str, str, str]:
    """Return canonical ``(scope_hash, include_hash, exclude_hash)``."""

    include_list = sorted(dict.fromkeys(str(item) for item in include))
    exclude_list = sorted(dict.fromkeys(str(item) for item in exclude))
    include_hash = _canonical_hash(include_list)
    exclude_hash = _canonical_hash(exclude_list)
    scope_hash = _canonical_hash(
        {
            "include_hash": include_hash,
            "exclude_hash": exclude_hash,
            "max_file_bytes": int(max_file_bytes),
        }
    )
    return scope_hash, include_hash, exclude_hash


@dataclass(frozen=True, slots=True)
class GitStatus:
    """Best-effort parsed ``git status`` candidate hints."""

    ok: bool
    changed: tuple[str, ...] = ()
    deleted: tuple[str, ...] = ()
    renamed: tuple[tuple[str, str], ...] = ()
    untracked: tuple[str, ...] = ()
    error: str | None = None

    @property
    def candidates(self) -> tuple[str, ...]:
        paths: list[str] = [*self.changed, *self.deleted, *self.untracked]
        for _old, new in self.renamed:
            paths.append(new)
        return tuple(dict.fromkeys(paths))


@dataclass(frozen=True, slots=True)
class _CallResult:
    stdout: str
    returncode: int = 0


def _default_git_runner(argv: Sequence[str], cwd: Path) -> _CallResult:
    completed = subprocess.run(
        list(argv),
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=False,
        timeout=_GIT_TIMEOUT_SECONDS,
    )
    return _CallResult(stdout=completed.stdout or "", returncode=int(completed.returncode))


def _parse_git_status(stdout: str) -> GitStatus:
    changed: list[str] = []
    deleted: list[str] = []
    untracked: list[str] = []
    renamed: list[tuple[str, str]] = []
    tokens = stdout.split("\0")
    index = 0
    while index < len(tokens):
        token = tokens[index]
        index += 1
        if not token:
            continue
        if len(token) < 4:
            continue
        status = token[:2]
        path = token[3:]
        if status == "??":
            untracked.append(path)
            continue
        if status == "!!":
            continue
        if "R" in status or "C" in status:
            old_path = tokens[index] if index < len(tokens) else ""
            index += 1
            if old_path:
                deleted.append(old_path)
            renamed.append((old_path, path))
            changed.append(path)
            continue
        if "D" in status:
            deleted.append(path)
            continue
        changed.append(path)
    return GitStatus(
        ok=True,
        changed=tuple(dict.fromkeys(changed)),
        deleted=tuple(dict.fromkeys(deleted)),
        renamed=tuple(renamed),
        untracked=tuple(dict.fromkeys(untracked)),
    )


def _clock_iso(clock: Any | None) -> str:
    if clock is None:
        moment = datetime.now(UTC)
    else:
        value = clock() if callable(clock) else getattr(clock, "now", None)
        moment = value() if callable(value) else value
    if not isinstance(moment, datetime):
        moment = datetime.now(UTC)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC).isoformat()


def _superseded_row(
    row: CodingSymbolCache,
    *,
    backend_version: str,
    scope_hash: str,
    include_hash: str,
    exclude_hash: str,
) -> bool:
    return (
        row.backend_version == backend_version
        and row.scope_hash == scope_hash
        and row.target_include_hash == include_hash
        and row.target_exclude_hash == exclude_hash
    )


# ORCHID-MEM: 01a28304-e082-7eac-abd3-bbf294df9558 — Incremental repo-map refresher: versioned snapshot reuse, content-hash reconciliation and deletion/reparse bookkeeping.
class IncrementalRepoMapRefresher:
    """Refresh a ``RepoMap`` from a versioned cache snapshot with full parity."""

    def __init__(
        self,
        root: str | Path,
        *,
        include: Sequence[str] = _DEFAULT_INCLUDE,
        exclude: Sequence[str] = _DEFAULT_EXCLUDE,
        max_file_bytes: int = 1_000_000,
        backend_version: str | None = None,
        git_runner: Callable[..., Any] | None = None,
        clock: Any | None = None,
        parsed: list[str] | None = None,
    ) -> None:
        self._root = Path(root).expanduser().resolve()
        if not self._root.is_dir():
            raise ValueError(f"repository root {self._root} is not a directory")
        self._include = tuple(include)
        self._exclude = tuple(exclude)
        self._max_file_bytes = max_int = int(max_file_bytes)
        if max_int <= 0:
            raise ValueError("max_file_bytes must be positive")
        self._backend_version_override = backend_version
        self._git_runner = git_runner
        self._clock = clock
        self.parsed: list[str] = parsed if parsed is not None else []
        self.last_stats: dict[str, int] = {}
        self.last_git_status: GitStatus | None = None
        self.last_reconciliation: dict[str, int] = {}
        self.last_refreshed_at: str | None = None

    @property
    def root(self) -> Path:
        return self._root

    async def _git_status(self) -> GitStatus:
        argv = ["git", "status", "--porcelain=v1", "-z", "--untracked-files=all"]
        try:
            if self._git_runner is None:
                if not (self._root / ".git").exists():
                    return GitStatus(ok=False, error="not_git")
                result = await asyncio.to_thread(_default_git_runner, argv, self._root)
            else:
                result = self._git_runner(argv, self._root)
                if inspect.isawaitable(result):
                    result = await result
            if isinstance(result, str):
                return _parse_git_status(result)
            if isinstance(result, tuple):
                returncode = int(result[0]) if result else 1
                stdout = result[1] if len(result) > 1 else ""
            else:
                returncode = int(getattr(result, "returncode", 0) or 0)
                stdout = getattr(result, "stdout", "")
            if isinstance(stdout, bytes):
                stdout = stdout.decode("utf-8", errors="replace")
            if returncode != 0:
                return GitStatus(ok=False, error=f"git status exited {returncode}")
            return _parse_git_status(str(stdout or ""))
        except Exception as exc:  # noqa: BLE001 - git is a best-effort optimization; fallback scans
            return GitStatus(ok=False, error=f"{type(exc).__name__}: {exc}")

    def _scope_key(self) -> tuple[str, str, str, str]:
        backend = self._backend_version_override or default_backend_version()
        scope_hash, include_hash, exclude_hash = compute_scope_hashes(
            self._include,
            self._exclude,
            self._max_file_bytes,
        )
        return backend, scope_hash, include_hash, exclude_hash

    async def _cleanup_superseded_rows(
        self,
        cache: Any,
        *,
        backend_version: str,
        scope_hash: str,
        include_hash: str,
        exclude_hash: str,
    ) -> int:
        store = getattr(cache, "store", None)
        if store is None:
            return 0
        list_method = getattr(store, "list_symbol_cache", None)
        delete_method = getattr(store, "delete_symbol_cache", None)
        if not callable(list_method) or not callable(delete_method):
            return 0
        repo_root = getattr(cache, "repo_root", str(self._root))
        try:
            rows = await list_method(repo_root)
        except Exception:  # noqa: BLE001 - cleanup is best effort
            return 0
        groups: dict[tuple[str, str], list[str]] = {}
        for row in rows:
            if _superseded_row(
                row,
                backend_version=backend_version,
                scope_hash=scope_hash,
                include_hash=include_hash,
                exclude_hash=exclude_hash,
            ):
                continue
            groups.setdefault((row.scope_hash, row.backend_version), []).append(row.path)
        removed = 0
        for (old_scope, old_backend), paths in groups.items():
            try:
                count = await delete_method(
                    repo_root,
                    paths,
                    scope_hash=old_scope,
                    backend_version=old_backend,
                )
            except Exception:  # noqa: BLE001, S112 - old scope cleanup is best effort
                continue
            removed += max(0, int(count))
        if removed:
            evicted = getattr(cache, "evicted", None)
            if isinstance(evicted, int):
                cache.evicted = evicted + removed
            if hasattr(cache, "_bookkeeping_loaded"):
                cache._bookkeeping_loaded = False
            if hasattr(cache, "_paths"):
                cache._paths = None
        return removed

    async def refresh(
        self,
        cache: Any,
        *,
        max_entries: int | None = None,
    ) -> tuple[RepoMap, dict[str, int]]:
        """Refresh the map from ``cache`` and return ``(RepoMap, stats)``."""

        if cache is None:
            raise ValueError("IncrementalRepoMapRefresher requires a snapshot cache")
        backend_version, scope_hash, include_hash, exclude_hash = self._scope_key()
        configure = getattr(cache, "configure_key", None)
        if callable(configure):
            configure(
                backend_version=backend_version,
                scope_hash=scope_hash,
                target_include_hash=include_hash,
                target_exclude_hash=exclude_hash,
            )
        if max_entries is not None:
            configure_max = getattr(cache, "configure_max_entries", None)
            if callable(configure_max):
                configure_max(max_entries)
        self.last_refreshed_at = _clock_iso(self._clock)
        self.last_git_status = await self._git_status()
        git_status = self.last_git_status
        git_candidates = set(git_status.candidates) if git_status.ok else set()

        cache_stats_before = cache.stats() if callable(getattr(cache, "stats", None)) else {}
        evicted_before = int(cache_stats_before.get("evicted", 0)) if isinstance(cache_stats_before, dict) else 0

        try:
            all_rows = await cache.list_entries()
        except (ValueError, TypeError, KeyError):
            # A corrupt cache payload must be a rebuild fallback, never a map failure.
            all_rows = []
        snapshot: dict[str, CodingSymbolCache] = {}
        for row in all_rows:
            if isinstance(row, CodingSymbolCache) and _superseded_row(
                row,
                backend_version=backend_version,
                scope_hash=scope_hash,
                include_hash=include_hash,
                exclude_hash=exclude_hash,
            ):
                snapshot[row.path] = row
        if not snapshot:
            await self._cleanup_superseded_rows(
                cache,
                backend_version=backend_version,
                scope_hash=scope_hash,
                include_hash=include_hash,
                exclude_hash=exclude_hash,
            )
            refresh_after_cleanup = getattr(cache, "refresh_stats", None)
            if callable(refresh_after_cleanup):
                await refresh_after_cleanup()

        current_files = _scan_target_files(self._root, self._include, self._exclude, self._max_file_bytes)
        current_paths = {path for path, _text, _digest, _head in current_files}

        stats: dict[str, int] = {
            "hits": 0,
            "misses": 0,
            "parsed": 0,
            "deleted": 0,
            "evicted": 0,
            "reused": 0,
            "entries": 0,
        }
        stale_paths = sorted(path for path in snapshot if path not in current_paths)
        if stale_paths:
            delete_method = getattr(cache, "delete", None)
            if callable(delete_method):
                removed = await delete_method(stale_paths)
                stats["deleted"] = max(0, int(removed))
            else:
                stats["deleted"] = len(stale_paths)

        files: list[FileEntry] = []
        parsed_paths: set[str] = set()
        stale_set = set(stale_paths)
        for relative, text, digest, head in current_files:
            row = snapshot.get(relative)
            cached_entry: FileEntry | None = None
            if row is not None and row.sha256 == digest:
                try:
                    parsed_entry = FileEntry.from_payload(row.symbols)
                except (KeyError, TypeError, ValueError):
                    parsed_entry = None
                if parsed_entry is not None and parsed_entry.path == relative and parsed_entry.resolved_by:
                    cached_entry = parsed_entry
            if cached_entry is not None:
                files.append(cached_entry)
                stats["hits"] += 1
                stats["reused"] += 1
                _increment_counter(cache, "hits")
                continue
            stats["misses"] += 1
            _increment_counter(cache, "misses")
            entry = _parse_file(relative, text, head)
            self.parsed.append(relative)
            parsed_paths.add(relative)
            stats["parsed"] += 1
            await cache.put(relative, digest, entry)
            files.append(entry)

        # Consume git status candidates as reconciliation diagnostics; content hashes
        # remain authoritative and the candidate set never replaces the scan.
        self.last_reconciliation = {
            "git_ok": int(git_status.ok),
            "git_candidates": len(git_candidates),
            "snapshot_candidates": len(set(snapshot) & git_candidates),
            "parsed_candidates": len(parsed_paths & git_candidates),
            "deleted_candidates": len(
                stale_set & (set(git_status.deleted) | {old for old, _new in git_status.renamed})
            ),
        }

        refresh_stats = getattr(cache, "refresh_stats", None)
        if callable(refresh_stats):
            await refresh_stats()
        cache_stats_mid = cache.stats() if callable(getattr(cache, "stats", None)) else {}
        bound = max_entries
        if bound is None:
            candidate_bound = getattr(cache, "max_entries", None)
            if isinstance(candidate_bound, int) and not isinstance(candidate_bound, bool):
                bound = candidate_bound
        if isinstance(bound, int) and not isinstance(bound, bool) and bound > 0:
            current_entries = int(cache_stats_mid.get("entries", 0)) if isinstance(cache_stats_mid, dict) else 0
            if current_entries > bound:
                prune_cache = getattr(cache, "prune", None)
                if callable(prune_cache):
                    await prune_cache(bound)
                else:
                    prune_store = getattr(cache, "prune_symbol_cache", None)
                    if callable(prune_store):
                        await prune_store(bound)
                if callable(refresh_stats):
                    await refresh_stats()

        cache_stats_after = cache.stats() if callable(getattr(cache, "stats", None)) else {}
        evicted_after = int(cache_stats_after.get("evicted", 0)) if isinstance(cache_stats_after, dict) else 0
        stats["evicted"] = max(0, evicted_after - evicted_before)
        if isinstance(cache_stats_after, dict):
            stats["entries"] = int(cache_stats_after.get("entries", len(files)))
        else:
            stats["entries"] = len(files)
        self.last_stats = dict(stats)
        repo_map = RepoMap(root=self._root, files=tuple(sorted(files, key=lambda entry: entry.path)))
        return repo_map, stats

    async def build_with_cache(
        self,
        cache: Any,
        *,
        max_entries: int | None = None,
    ) -> tuple[RepoMap, dict[str, int]]:
        return await self.refresh(cache, max_entries=max_entries)


def _increment_counter(cache: Any, name: str) -> None:
    value = getattr(cache, name, None)
    if isinstance(value, int) and not isinstance(value, bool):
        setattr(cache, name, value + 1)
