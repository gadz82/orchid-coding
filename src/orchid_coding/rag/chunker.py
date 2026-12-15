"""Symbol-level code chunks and an opt-in vector adapter.

The repo map already provides deterministic symbol positions; this module turns
each symbol into one source document with ``path``, ``qualname``, ``kind`` and
``lineno`` metadata. Indexing and retrieval go exclusively through the public
``OrchidVectorWriter``/``OrchidVectorReader`` contract, in a dedicated namespace
and with the caller's ``OrchidRAGScope``; no vector backend or plugin changes.

The feature is off by default. A disabled index makes no writer or reader call,
so the symbol map remains the baseline orientation. Every indexed document
carries the source file hash; retrieval re-hashes the worktree file and excludes
a document whose source changed, so stale code is never presented as current.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from orchid_ai import (
    OrchidDocument,
    OrchidSearchResult,
    OrchidVectorReader,
    OrchidVectorWriter,
)
from orchid_ai.rag.scopes import OrchidRAGScope, resolve_scope_level, scope_key

from ..config.schema import CodingConfig
from ..symbols.repo_map import RepoMap, SymbolEntry

__all__ = [
    "DEFAULT_CODE_RAG_NAMESPACE",
    "CodeChunk",
    "CodeRagIndex",
    "build_code_rag",
    "chunk_symbols",
]

DEFAULT_CODE_RAG_NAMESPACE = "coding-code"


@dataclass(frozen=True, slots=True)
class CodeChunk:
    """One symbol's source slice and metadata; never a whole-file chunk."""

    path: str
    qualname: str
    kind: str
    lineno: int
    text: str
    end_lineno: int | None = None
    source_hash: str = ""

    @property
    def resolved_end_lineno(self) -> int:
        return self.end_lineno if self.end_lineno is not None and self.end_lineno >= self.lineno else self.lineno

    def metadata(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "qualname": self.qualname,
            "kind": self.kind,
            "lineno": self.lineno,
            "end_lineno": self.resolved_end_lineno,
            "source_hash": self.source_hash,
        }

    def document_id(self) -> str:
        identity = f"{self.path}|{self.qualname}|{self.kind}|{self.lineno}"
        return "code-" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:32]


def chunk_symbols(path: Path, symbols: Sequence[SymbolEntry]) -> tuple[CodeChunk, ...]:
    """Emit one ``CodeChunk`` per symbol, using the file's current text and hash."""

    source = Path(path)
    try:
        raw = source.read_bytes()
        text = raw.decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return ()
    lines = text.splitlines()
    source_hash = hashlib.sha256(raw).hexdigest()
    chunks: list[CodeChunk] = []
    for symbol in symbols:
        lineno = max(1, min(int(symbol.lineno), len(lines) if lines else 1))
        end_lineno = int(symbol.end_lineno) if symbol.end_lineno and symbol.end_lineno >= lineno else lineno
        if lines:
            end_lineno = min(end_lineno, len(lines))
            body = "\n".join(lines[lineno - 1 : end_lineno])
        else:
            end_lineno = lineno
            body = ""
        relative = (symbol.path or source.name).replace("\\", "/")
        chunks.append(
            CodeChunk(
                path=relative,
                qualname=symbol.qualname,
                kind=str(symbol.kind),
                lineno=lineno,
                text=body,
                end_lineno=end_lineno,
                source_hash=source_hash,
            )
        )
    return tuple(chunks)


# ORCHID-MEM: 01a27596-4570-7f01-b5f7-ce9952f8a5b9 — Code RAG: symbol chunks, opt-in tenant-scoped vector adapter, source-hash revalidation and stale exclusion.
class CodeRagIndex:
    """Tenant-scoped write/read adapter over the existing vector abstractions."""

    def __init__(
        self,
        *,
        root: str | Path,
        reader: OrchidVectorReader | None = None,
        writer: OrchidVectorWriter | None = None,
        enabled: bool = False,
        namespace: str = DEFAULT_CODE_RAG_NAMESPACE,
        top_k: int = 5,
    ) -> None:
        if not isinstance(namespace, str) or not namespace.strip():
            raise ValueError("code RAG namespace must be a non-empty string")
        if isinstance(top_k, bool) or not isinstance(top_k, int) or top_k < 1:
            raise ValueError("code RAG top_k must be a positive integer")
        self._root = Path(root).expanduser().resolve()
        self._reader = reader
        self._writer = writer
        self._enabled = bool(enabled)
        self.namespace = namespace.strip()
        self.top_k = top_k

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def has_reader(self) -> bool:
        return self._reader is not None

    @property
    def has_writer(self) -> bool:
        return self._writer is not None

    @classmethod
    def from_config(
        cls,
        config: CodingConfig,
        *,
        root: str | Path,
        reader: OrchidVectorReader | None = None,
        writer: OrchidVectorWriter | None = None,
    ) -> CodeRagIndex:
        return cls(
            root=root,
            reader=reader,
            writer=writer,
            enabled=config.rag.enabled,
            namespace=config.rag.namespace,
            top_k=config.rag.top_k,
        )

    async def index_chunks(self, chunks: Sequence[CodeChunk], *, scope: OrchidRAGScope) -> int:
        """Upsert one document per chunk for ``scope``; a disabled index is a no-op."""

        if not self._enabled:
            return 0
        if self._writer is None:
            raise ValueError("code RAG indexing needs an OrchidVectorWriter")
        documents = [self._document(chunk, scope=scope) for chunk in chunks]
        if not documents:
            return 0
        await self._writer.upsert(documents, self.namespace)
        return len(documents)

    async def index_symbols(self, path: Path, symbols: Sequence[SymbolEntry], *, scope: OrchidRAGScope) -> int:
        if not self._enabled:
            return 0
        return await self.index_chunks(chunk_symbols(path, symbols), scope=scope)

    async def index_repo_map(self, repo_map: RepoMap, *, scope: OrchidRAGScope) -> int:
        if not self._enabled:
            return 0
        indexed = 0
        for entry in repo_map.files:
            indexed += await self.index_symbols(self._root / entry.path, entry.symbols, scope=scope)
        return indexed

    async def index_repo_map_for_tenant(self, repo_map: RepoMap, *, tenant_key: str | None) -> int:
        """Index the repo map for a run tenant; missing tenants use the default scope."""

        return await self.index_repo_map(repo_map, scope=_scope_for_tenant(tenant_key))

    async def retrieve_for_tenant(
        self,
        query: str,
        *,
        tenant_key: str | None,
        k: int | None = None,
    ) -> tuple[OrchidSearchResult, ...]:
        """Retrieve code context for a run tenant; missing tenants use the default scope."""

        return await self.retrieve(query, scope=_scope_for_tenant(tenant_key), k=k)

    async def retrieve(
        self,
        query: str,
        *,
        scope: OrchidRAGScope,
        k: int | None = None,
    ) -> tuple[OrchidSearchResult, ...]:
        """Retrieve current, tenant-matching code documents; stale rows are excluded."""

        if not self._enabled:
            return ()
        if self._reader is None:
            raise ValueError("code RAG retrieval needs an OrchidVectorReader")
        limit = self.top_k if k is None else k
        if limit < 1:
            return ()
        requested = limit
        cap = max(limit * 10, 100)
        collected: list[OrchidSearchResult] = []
        seen: set[str] = set()
        for _ in range(6):
            results = await self._reader.retrieve(
                query,
                namespace=self.namespace,
                k=requested,
                scope=scope,
            )
            current: list[OrchidSearchResult] = []
            for result in results:
                if not self._is_current(result.document, scope=scope):
                    continue
                key = result.document.id or f"{result.document.page_content}:{result.document.metadata}"
                if key in seen:
                    continue
                seen.add(key)
                current.append(result)
            if len(results) > requested:
                # A test/legacy reader ignored k and returned its whole store.
                collected.extend(current)
                return tuple(collected)
            collected.extend(current)
            if len(collected) >= limit:
                return tuple(collected[:limit])
            if len(results) < requested or requested >= cap:
                return tuple(collected)
            requested = min(cap, max(requested + limit, requested * 2))
        return tuple(collected)

    def _document(self, chunk: CodeChunk, *, scope: OrchidRAGScope) -> OrchidDocument:
        metadata = chunk.metadata()
        metadata.update(
            {
                "tenant_id": scope.tenant_id,
                "user_id": scope.user_id,
                "chat_id": scope.chat_id,
                "agent_id": scope.agent_id,
                "scope": resolve_scope_level(scope),
                "scope_key": scope_key(scope),
            }
        )
        identity = f"{scope_key(scope)}|{chunk.document_id()}"
        document_id = "code-" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:32]
        return OrchidDocument(id=document_id, page_content=chunk.text, metadata=metadata)

    def _is_current(self, document: OrchidDocument, *, scope: OrchidRAGScope) -> bool:
        metadata = document.metadata
        if not isinstance(metadata, Mapping):
            return False
        if metadata.get("tenant_id") != scope.tenant_id:
            return False
        relative = metadata.get("path")
        digest = metadata.get("source_hash")
        if not isinstance(relative, str) or not relative.strip():
            return False
        if not isinstance(digest, str) or len(digest) != 64:
            return False
        try:
            candidate = (self._root / relative).resolve()
            candidate.relative_to(self._root)
        except (OSError, RuntimeError, ValueError):
            return False
        try:
            raw = candidate.read_bytes()
        except OSError:
            return False
        return hashlib.sha256(raw).hexdigest() == digest


def build_code_rag(
    config: CodingConfig,
    *,
    root: str | Path,
    reader: OrchidVectorReader | None = None,
    writer: OrchidVectorWriter | None = None,
) -> CodeRagIndex | None:
    """Return an enabled adapter, or ``None`` when the opt-in config is off."""

    if not config.rag.enabled:
        return None
    return CodeRagIndex.from_config(config, root=root, reader=reader, writer=writer)


def _scope_for_tenant(tenant_key: str | None) -> OrchidRAGScope:
    return OrchidRAGScope(tenant_id=tenant_key or "default")
