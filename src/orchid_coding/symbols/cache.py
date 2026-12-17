"""Store-backed symbol cache: versioned, scope-aware and bounded.

The cache lives in the coding database, never in the worktree, so a rebuild
never dirties ``git status``. A content-hash change is a miss and re-parses only
that file; the adapter drops older hashes for the same path so the table keeps
one current entry per file. v2 adds optional backend-version/scope/target-hash
key metadata, batch helpers for incremental refresh and bounded eviction.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..store.base import CodingSymbolCache, OrchidCodingStore
from .repo_map import FileEntry

__all__ = ["SymbolCache"]

DEFAULT_MAX_ENTRIES = 50_000


def _iso(at: datetime) -> str:
    if at.tzinfo is None:
        at = at.replace(tzinfo=UTC)
    return at.astimezone(UTC).isoformat()


def _clock_now(clock: Any) -> datetime:
    if callable(clock):
        return clock()
    now = getattr(clock, "now", None)
    if callable(now):
        return now()
    raise TypeError("the symbol cache clock must be callable or expose now()")


def _metadata_text(value: Any, name: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")  # noqa: TRY004 - public validation
    return value


# ORCHID-MEM: 01a282ec-3d57-770a-910c-eaf76f0802b5 — Versioned/scope-aware symbol cache facade with bounded eviction and metadata-only stats.
class SymbolCache:
    """Persist and retrieve parsed ``FileEntry`` values through the store."""

    def __init__(
        self,
        store: OrchidCodingStore,
        repo_root: str | Path,
        *,
        backend_version: str = "",
        scope_hash: str = "",
        target_include_hash: str = "",
        target_exclude_hash: str = "",
        max_entries: int = DEFAULT_MAX_ENTRIES,
        clock: Any | None = None,
    ) -> None:
        if isinstance(max_entries, bool) or not isinstance(max_entries, int) or max_entries < 0:
            raise ValueError("max_entries must be a non-negative integer")
        self._store = store
        self._repo_root = str(Path(repo_root).expanduser().resolve())
        self._backend_version = _metadata_text(backend_version, "backend_version")
        self._scope_hash = _metadata_text(scope_hash, "scope_hash")
        self._target_include_hash = _metadata_text(target_include_hash, "target_include_hash")
        self._target_exclude_hash = _metadata_text(target_exclude_hash, "target_exclude_hash")
        self._max_entries = max_entries
        self._clock = clock or (lambda: datetime.now(UTC))
        self.hits = 0
        self.misses = 0
        self.evicted = 0
        self.parsed = 0
        self.entries = 0
        self._paths: set[str] | None = None
        self._bookkeeping_loaded = False

    @property
    def repo_root(self) -> str:
        return self._repo_root

    @property
    def store(self) -> OrchidCodingStore:
        return self._store

    @property
    def backend_version(self) -> str:
        return self._backend_version

    @property
    def scope_hash(self) -> str:
        return self._scope_hash

    @property
    def target_include_hash(self) -> str:
        return self._target_include_hash

    @property
    def target_exclude_hash(self) -> str:
        return self._target_exclude_hash

    @property
    def max_entries(self) -> int:
        return self._max_entries

    def configure_key(
        self,
        *,
        backend_version: str = "",
        scope_hash: str = "",
        target_include_hash: str = "",
        target_exclude_hash: str = "",
    ) -> None:
        """Set canonical builder key metadata; reset bookkeeping only when the key changes."""

        values = (
            _metadata_text(backend_version, "backend_version"),
            _metadata_text(scope_hash, "scope_hash"),
            _metadata_text(target_include_hash, "target_include_hash"),
            _metadata_text(target_exclude_hash, "target_exclude_hash"),
        )
        current = (
            self._backend_version,
            self._scope_hash,
            self._target_include_hash,
            self._target_exclude_hash,
        )
        if values == current:
            return
        (
            self._backend_version,
            self._scope_hash,
            self._target_include_hash,
            self._target_exclude_hash,
        ) = values
        self._paths = None
        self._bookkeeping_loaded = False
        self.entries = 0

    def configure_max_entries(self, max_entries: int) -> None:
        if isinstance(max_entries, bool) or not isinstance(max_entries, int) or max_entries < 0:
            raise ValueError("max_entries must be a non-negative integer")
        self._max_entries = max_entries

    def _has_key_metadata(self) -> bool:
        return bool(self._backend_version or self._scope_hash or self._target_include_hash or self._target_exclude_hash)

    def stats(self) -> dict[str, int]:
        """Return metadata-only counters; never symbol bodies or payloads."""

        return {
            "hits": self.hits,
            "misses": self.misses,
            "entries": self.entries,
            "evicted": self.evicted,
            "parsed": self.parsed,
        }

    async def _repo_stats_entries(self) -> int | None:
        stats_method = getattr(self._store, "symbol_cache_stats", None)
        if not callable(stats_method):
            return None
        try:
            stats = await stats_method(self._repo_root)
        except (AttributeError, NotImplementedError, TypeError):
            return None
        if isinstance(stats, dict):
            value = stats.get("entries")
            if isinstance(value, int):
                return value
        return None

    async def _refresh_entries(self) -> None:
        entries = await self._repo_stats_entries()
        if entries is not None:
            self.entries = entries

    async def refresh_stats(self) -> None:
        """Refresh the repo-wide entry count from the store without altering counters."""

        await self._refresh_entries()

    async def _load_repo_state(self) -> bool:
        """Load repo-wide path keys/count without reading symbol payloads."""

        paths_method = getattr(self._store, "list_symbol_cache_paths", None)
        if callable(paths_method):
            try:
                paths = await paths_method(self._repo_root)
            except (AttributeError, NotImplementedError, TypeError):
                paths = None
            if isinstance(paths, list):
                self._paths = {path for path in paths if isinstance(path, str)}
                self._bookkeeping_loaded = True
                entries = await self._repo_stats_entries()
                self.entries = entries if entries is not None else len(self._paths)
                return True
        # Legacy fake-store fallback: scoped batch list when the lightweight
        # path query is unavailable.
        list_method = getattr(self._store, "list_symbol_cache", None)
        if callable(list_method):
            try:
                rows = await list_method(
                    self._repo_root,
                    scope_hash=self._scope_hash,
                    backend_version=self._backend_version,
                )
            except (AttributeError, NotImplementedError, TypeError):
                rows = None
            if isinstance(rows, list):
                self._paths = {row.path for row in rows if isinstance(getattr(row, "path", None), str)}
                self.entries = len(self._paths)
                self._bookkeeping_loaded = True
                return True
        return False

    async def get(self, path: str, sha256: str) -> FileEntry | None:
        try:
            if self._has_key_metadata():
                row = await self._store.get_symbol_cache(
                    self._repo_root,
                    path,
                    sha256,
                    backend_version=self._backend_version,
                    scope_hash=self._scope_hash,
                    target_include_hash=self._target_include_hash,
                    target_exclude_hash=self._target_exclude_hash,
                )
            else:
                row = await self._store.get_symbol_cache(self._repo_root, path, sha256)
        except (ValueError, TypeError, KeyError):
            # A disposable cache entry must never break a rebuild; a store row
            # with invalid JSON is a miss and the fresh parse replaces it.
            self.misses += 1
            return None
        if row is None:
            self.misses += 1
            return None
        if self._backend_version and row.backend_version != self._backend_version:
            self.misses += 1
            return None
        if self._scope_hash and row.scope_hash != self._scope_hash:
            self.misses += 1
            return None
        if self._target_include_hash and row.target_include_hash != self._target_include_hash:
            self.misses += 1
            return None
        if self._target_exclude_hash and row.target_exclude_hash != self._target_exclude_hash:
            self.misses += 1
            return None
        try:
            entry = FileEntry.from_payload(row.symbols)
        except (KeyError, TypeError, ValueError):
            self.misses += 1
            return None
        if entry.path != path or not entry.resolved_by:
            self.misses += 1
            return None
        self.hits += 1
        return entry

    async def put(self, path: str, sha256: str, entry: FileEntry) -> None:
        now = _iso(_clock_now(self._clock))
        await self._store.put_symbol_cache(
            CodingSymbolCache(
                repo_root=self._repo_root,
                path=path,
                sha256=sha256,
                symbols=entry.to_payload(),
                updated_at=now,
                backend_version=self._backend_version,
                scope_hash=self._scope_hash,
                target_include_hash=self._target_include_hash,
                target_exclude_hash=self._target_exclude_hash,
                last_used_at=now,
            )
        )
        self.parsed += 1
        if not self._bookkeeping_loaded:
            await self._load_repo_state()
        new_path = self._paths is None or path not in self._paths
        if self._paths is not None:
            if new_path:
                self._paths.add(path)
                self.entries += 1
            else:
                self.entries = max(self.entries, len(self._paths))
        else:
            self.entries += 1
        if self._max_entries > 0 and self.entries >= self._max_entries:
            store_entries = await self._repo_stats_entries()
            if store_entries is not None:
                self.entries = store_entries
            if self.entries > self._max_entries:
                prune_method = getattr(self._store, "prune_symbol_cache", None)
                if callable(prune_method):
                    removed = max(0, int(await prune_method(self._repo_root, self._max_entries)))
                    self.evicted += removed
                    if removed:
                        self._paths = None
                        self._bookkeeping_loaded = False
                        if not await self._load_repo_state():
                            await self._refresh_entries()

    async def list_entries(
        self,
        *,
        scope_hash: str | None = None,
        backend_version: str | None = None,
    ) -> list[CodingSymbolCache]:
        """Batch-list cached rows for this repo (optionally narrowed to a scope/version)."""

        list_method = getattr(self._store, "list_symbol_cache", None)
        if not callable(list_method):
            return []
        rows = await list_method(
            self._repo_root,
            scope_hash=self._scope_hash if scope_hash is None else scope_hash,
            backend_version=self._backend_version if backend_version is None else backend_version,
        )
        await self._refresh_entries()
        return rows

    async def delete(self, paths: Sequence[str]) -> int:
        """Delete cached rows for the given paths in this cache's scope/version."""

        delete_method = getattr(self._store, "delete_symbol_cache", None)
        if not callable(delete_method):
            return 0
        removed = await delete_method(
            self._repo_root,
            paths,
            scope_hash=self._scope_hash,
            backend_version=self._backend_version,
        )
        self._paths = None
        self._bookkeeping_loaded = False
        if not await self._load_repo_state():
            await self._refresh_entries()
        return int(removed)

    async def prune(self, max_entries: int | None = None) -> int:
        """Evict oldest rows beyond the configured bound and return the number removed."""

        bound = self._max_entries if max_entries is None else max_entries
        if isinstance(bound, bool) or not isinstance(bound, int) or bound <= 0:
            raise ValueError("max_entries must be a positive integer")
        prune_method = getattr(self._store, "prune_symbol_cache", None)
        if not callable(prune_method):
            return 0
        removed = int(await prune_method(self._repo_root, bound))
        self.evicted += max(0, removed)
        self._paths = None
        self._bookkeeping_loaded = False
        if not await self._load_repo_state():
            await self._refresh_entries()
        return removed
