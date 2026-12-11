"""Store-backed symbol cache: one parsed file per repository, path and hash.

The cache lives in the coding database, never in the worktree, so a rebuild
never dirties ``git status``. A content-hash change is a miss and re-parses only
that file; the adapter drops older hashes for the same path so the table keeps
one current entry per file.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..store.base import CodingSymbolCache, OrchidCodingStore
from .repo_map import FileEntry

__all__ = ["SymbolCache"]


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


class SymbolCache:
    """Persist and retrieve parsed ``FileEntry`` values through the store."""

    def __init__(
        self,
        store: OrchidCodingStore,
        repo_root: str | Path,
        *,
        clock: Any | None = None,
    ) -> None:
        self._store = store
        self._repo_root = str(Path(repo_root).expanduser().resolve())
        self._clock = clock or (lambda: datetime.now(UTC))
        self.hits = 0
        self.misses = 0

    @property
    def repo_root(self) -> str:
        return self._repo_root

    async def get(self, path: str, sha256: str) -> FileEntry | None:
        try:
            row = await self._store.get_symbol_cache(self._repo_root, path, sha256)
        except (ValueError, TypeError, KeyError):
            # A disposable cache entry must never break a rebuild; a store row
            # with invalid JSON is a miss and the fresh parse replaces it.
            self.misses += 1
            return None
        if row is None:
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
        await self._store.put_symbol_cache(
            CodingSymbolCache(
                repo_root=self._repo_root,
                path=path,
                sha256=sha256,
                symbols=entry.to_payload(),
                updated_at=_iso(_clock_now(self._clock)),
            )
        )
