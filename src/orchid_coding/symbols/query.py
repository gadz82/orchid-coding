"""Lexical symbol search over the repository map.

The query is a deterministic substring match over qualified names and
signatures; it never calls a model and never reads a body. Ranking is the
map's file order followed by source position, so a caller can ask for a small
limit without depending on filesystem iteration order.
"""

from __future__ import annotations

from collections.abc import Sequence

from .repo_map import FileEntry, RepoMap, SymbolEntry

__all__ = ["search"]


def search(
    source: RepoMap | Sequence[FileEntry],
    text: str,
    *,
    limit: int | None = None,
) -> tuple[SymbolEntry, ...]:
    """Return symbols whose qualname or signature contains ``text``."""

    if limit is not None and limit < 0:
        raise ValueError("limit must not be negative")
    needle = text.strip().lower()
    files = source.files if isinstance(source, RepoMap) else tuple(source)
    matches: list[SymbolEntry] = []
    for entry in files:
        for symbol in entry.symbols:
            if not needle or needle in symbol.qualname.lower() or needle in symbol.signature.lower():
                matches.append(symbol)
    matches.sort(key=lambda symbol: (symbol.path, symbol.lineno, symbol.qualname))
    if limit is not None:
        return tuple(matches[:limit])
    return tuple(matches)
