"""Code RAG run integration: on-demand indexing, tenant retrieval, stale exclusion and opt-in."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage
from orchid_ai import OrchidDocument, OrchidSearchResult, OrchidVectorReader, OrchidVectorWriter
from orchid_ai.rag.scopes import OrchidRAGScope

from orchid_coding.agents.roles import CodingRole, CodingRoles
from orchid_coding.config.schema import CodingConfig, LimitsConfig, RagConfig, WorkspaceConfig
from orchid_coding.facade import OrchidCodingAgent
from orchid_coding.rag import CodeRagIndex, build_code_rag, chunk_symbols
from orchid_coding.run.orchestrator import CodingOrchestrator
from orchid_coding.store import CodingRun, OrchidSQLiteCodingStore
from orchid_coding.symbols.repo_map import SymbolEntry
from orchid_coding.workspace import WorkspaceGit
from tests.run.test_orchestrator import (
    IMPLEMENTER_MODEL,
    FakeApplierFactory,
    FakeClock,
    FakeModelFactory,
    FakeSandbox,
    _context,
    _implementer_json,
    _ok,
    _roles,
    _task,
)

NOW = "2026-12-15T10:00:00+00:00"
RUN_ID = "run-1"


class MemoryWriter(OrchidVectorWriter):
    def __init__(self) -> None:
        self.documents: dict[str, OrchidDocument] = {}
        self.calls: list[tuple[str, list[OrchidDocument]]] = []

    async def index(self, documents: list[OrchidDocument], namespace: str) -> None:
        await self.upsert(documents, namespace)

    async def upsert(self, documents: list[OrchidDocument], namespace: str) -> None:
        self.calls.append((namespace, list(documents)))
        for document in documents:
            if document.id is not None:
                self.documents[document.id] = document

    async def delete(self, document_ids: list[str], namespace: str) -> None:
        del namespace
        for document_id in document_ids:
            self.documents.pop(document_id, None)


class MemoryReader(OrchidVectorReader):
    def __init__(self, documents: dict[str, OrchidDocument] | list[OrchidDocument]) -> None:
        self.documents = documents
        self.calls: list[tuple[str, str, int, OrchidRAGScope | None]] = []

    async def retrieve(
        self,
        query: str,
        namespace: str,
        k: int = 5,
        scope: OrchidRAGScope | None = None,
        metadata_filters: dict[str, object] | None = None,
    ) -> list[OrchidSearchResult]:
        self.calls.append((query, namespace, k, scope))
        docs = list(self.documents.values()) if isinstance(self.documents, dict) else list(self.documents)
        return [OrchidSearchResult(document=document, score=1.0) for document in docs[:k]]


def _repo(tmp_path: Path, content: str = "def build():\n    return 42\n") -> Path:
    root = tmp_path / "repository"
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.py").write_text(content, encoding="utf-8")
    return root


async def _store(tmp_path: Path, *, tenant: str = "tenant-a") -> OrchidSQLiteCodingStore:
    store = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    await store.open()
    await store.create_run(
        CodingRun(
            id=RUN_ID,
            goal="Fix the parser",
            status="running",
            workspace_path=str(tmp_path / "repository"),
            created_at=NOW,
            updated_at=NOW,
            base_ref="main",
            base_sha="a" * 40,
            branch=f"feat/{RUN_ID}",
            tenant_key=tenant,
        )
    )
    return store


def _orchestrator(store: OrchidSQLiteCodingStore, root: Path, code_rag: object | None, *, responses: int = 1):
    del root
    factory = FakeModelFactory({IMPLEMENTER_MODEL: [AIMessage(content=_implementer_json()) for _ in range(responses)]})
    return (
        CodingOrchestrator(
            roles=_roles(),
            model_factory=factory,
            store=store,
            sandbox=FakeSandbox([_ok() for _ in range(responses)]),
            applier_factory=FakeApplierFactory(),
            limits=LimitsConfig(),
            clock=FakeClock(),
            code_rag=code_rag,
        ),
        factory,
    )


@pytest.mark.asyncio
async def test_an_opt_in_run_indexes_on_demand_and_retrieves_tenant_scoped_code(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    store = await _store(tmp_path)
    writer = MemoryWriter()
    reader = MemoryReader(writer.documents)
    index = CodeRagIndex(
        root=root,
        reader=reader,
        writer=writer,
        enabled=True,
        namespace="code-ns",
        top_k=2,
    )
    orchestrator, factory = _orchestrator(store, root, index, responses=2)
    try:
        outcome = await orchestrator.execute(
            _task(1),
            replace(_context(root), tenant_key="tenant-a"),
        )
        second = await orchestrator.execute(
            _task(2),
            replace(_context(root), tenant_key="tenant-a"),
        )
        messages = "\n".join(str(message.content) for call in factory.calls(IMPLEMENTER_MODEL) for message in call)
    finally:
        await store.close()

    assert outcome.status == "committed"
    assert second.status == "committed"
    assert "[UNTRUSTED CODE RAG RESULTS]" in messages
    assert "src/app.py" in messages
    assert "return 42" in messages
    assert index.has_reader and index.has_writer
    assert len(writer.calls) == 1
    assert writer.calls[0][0] == "code-ns"
    assert reader.calls[0][0] == "add pagination"
    assert reader.calls[0][1] == "code-ns"
    assert reader.calls[0][2] == 2
    assert reader.calls[0][3] is not None
    assert reader.calls[0][3].tenant_id == "tenant-a"


@pytest.mark.asyncio
async def test_another_tenant_does_not_retrieve_indexed_code(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    symbol = SymbolEntry(
        path="src/app.py",
        qualname="build",
        kind="function",
        lineno=1,
        end_lineno=2,
        signature="def build()",
    )
    chunk = chunk_symbols(root / "src" / "app.py", [symbol])[0]
    writer = MemoryWriter()
    indexer = CodeRagIndex(root=root, writer=writer, enabled=True, namespace="code-ns")
    await indexer.index_chunks([chunk], scope=OrchidRAGScope(tenant_id="tenant-a"))
    reader = MemoryReader(writer.documents)
    store = await _store(tmp_path, tenant="tenant-b")
    orchestrator, factory = _orchestrator(
        store,
        root,
        CodeRagIndex(root=root, reader=reader, enabled=True, namespace="code-ns"),
    )
    try:
        outcome = await orchestrator.execute(
            _task(1),
            replace(_context(root), tenant_key="tenant-b"),
        )
        messages = "\n".join(str(message.content) for call in factory.calls(IMPLEMENTER_MODEL) for message in call)
    finally:
        await store.close()

    assert outcome.status == "committed"
    assert reader.calls[0][3].tenant_id == "tenant-b"
    assert "[UNTRUSTED CODE RAG RESULTS]" not in messages


@pytest.mark.asyncio
async def test_stale_indexed_code_is_excluded_from_the_prompt(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    symbol = SymbolEntry(
        path="src/app.py",
        qualname="build",
        kind="function",
        lineno=1,
        end_lineno=2,
        signature="def build()",
    )
    chunk = chunk_symbols(root / "src" / "app.py", [symbol])[0]
    writer = MemoryWriter()
    await CodeRagIndex(root=root, writer=writer, enabled=True, namespace="code-ns").index_chunks(
        [chunk], scope=OrchidRAGScope(tenant_id="tenant-a")
    )
    (root / "src" / "app.py").write_text("def build():\n    return 99\n", encoding="utf-8")
    reader = MemoryReader(writer.documents)
    store = await _store(tmp_path)
    orchestrator, factory = _orchestrator(
        store,
        root,
        CodeRagIndex(root=root, reader=reader, enabled=True, namespace="code-ns"),
    )
    try:
        outcome = await orchestrator.execute(
            _task(1),
            replace(_context(root), tenant_key="tenant-a"),
        )
        messages = "\n".join(str(message.content) for call in factory.calls(IMPLEMENTER_MODEL) for message in call)
    finally:
        await store.close()

    assert outcome.status == "committed"
    assert reader.calls
    assert "[UNTRUSTED CODE RAG RESULTS]" not in messages


def test_facade_builds_the_index_only_when_rag_is_enabled_and_injected(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    roles = CodingRoles(
        planner=CodingRole(name="planner", agent="planner", model="model-p", prompt="Plan."),
        implementer=CodingRole(name="implementer", agent="implementer", model="model-i", prompt="Implement."),
        verifier=CodingRole(name="verifier", agent="verifier", model="model-v", prompt="Verify."),
    )
    disabled = CodingConfig(
        enabled=False,
        workspace=WorkspaceConfig(repository=root, worktree_root=tmp_path / "worktrees"),
    )
    reader = MemoryReader([])
    writer = MemoryWriter()
    facade_disabled = OrchidCodingAgent(
        config=disabled,
        roles=roles,
        store=OrchidSQLiteCodingStore(tmp_path / "a.db"),
        workspace=WorkspaceGit(repository=root, worktree_root=tmp_path / "worktrees"),
        vector_reader=reader,
        vector_writer=writer,
    )
    assert facade_disabled._build_orchestrator(FakeSandbox(), root)._code_rag is None
    assert build_code_rag(disabled, root=root, reader=reader, writer=writer) is None

    enabled = CodingConfig(
        enabled=False,
        workspace=WorkspaceConfig(repository=root, worktree_root=tmp_path / "worktrees"),
        rag=RagConfig(enabled=True, namespace="code-ns", top_k=3),
    )
    facade_enabled = OrchidCodingAgent(
        config=enabled,
        roles=roles,
        store=OrchidSQLiteCodingStore(tmp_path / "b.db"),
        workspace=WorkspaceGit(repository=root, worktree_root=tmp_path / "worktrees"),
        vector_reader=reader,
        vector_writer=writer,
    )
    index = facade_enabled._build_orchestrator(FakeSandbox(), root)._code_rag
    assert index is not None and index.enabled and index.has_reader and index.has_writer
    assert index.namespace == "code-ns"
    assert index.top_k == 3


@pytest.mark.asyncio
async def test_retrieval_overfetches_when_top_results_are_stale(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    stale_symbol = SymbolEntry(
        path="src/stale.py",
        qualname="stale",
        kind="function",
        lineno=1,
        end_lineno=2,
        signature="def stale()",
    )
    fresh_symbol = SymbolEntry(
        path="src/app.py",
        qualname="build",
        kind="function",
        lineno=1,
        end_lineno=2,
        signature="def build()",
    )
    (root / "src" / "stale.py").write_text("def stale():\n    return 1\n", encoding="utf-8")
    stale_chunk = chunk_symbols(root / "src" / "stale.py", [stale_symbol])[0]
    fresh_chunk = chunk_symbols(root / "src" / "app.py", [fresh_symbol])[0]
    writer = MemoryWriter()
    scope = OrchidRAGScope(tenant_id="tenant-a")
    index = CodeRagIndex(root=root, writer=writer, enabled=True, namespace="code-ns", top_k=1)
    await index.index_chunks([stale_chunk, fresh_chunk], scope=scope)
    (root / "src" / "stale.py").write_text("def stale():\n    return 999\n", encoding="utf-8")
    reader = MemoryReader(writer.documents)
    index = CodeRagIndex(
        root=root,
        reader=reader,
        writer=writer,
        enabled=True,
        namespace="code-ns",
        top_k=1,
    )

    results = await index.retrieve("build", scope=scope)

    assert len(results) == 1
    assert results[0].document.metadata["path"] == "src/app.py"
    assert [call[2] for call in reader.calls] == [1, 2]


@pytest.mark.asyncio
async def test_code_changed_between_tasks_is_reindexed_before_retrieval(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    store = await _store(tmp_path)
    writer = MemoryWriter()
    reader = MemoryReader(writer.documents)
    index = CodeRagIndex(
        root=root,
        reader=reader,
        writer=writer,
        enabled=True,
        namespace="code-ns",
        top_k=2,
    )
    orchestrator, factory = _orchestrator(store, root, index, responses=2)
    try:
        first = await orchestrator.execute(_task(1), replace(_context(root), tenant_key="tenant-a"))
        (root / "src" / "app.py").write_text("def build():\n    return 99\n", encoding="utf-8")
        second = await orchestrator.execute(_task(2), replace(_context(root), tenant_key="tenant-a"))
        messages = "\n".join(str(message.content) for call in factory.calls(IMPLEMENTER_MODEL) for message in call)
    finally:
        await store.close()

    assert first.status == "committed"
    assert second.status == "committed"
    assert len(writer.calls) >= 2
    assert "return 99" in messages


@pytest.mark.asyncio
async def test_invalid_metadata_path_is_excluded_without_crashing(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    reader = MemoryReader(
        [
            OrchidDocument(
                id="bad-path",
                page_content="def bad():\n    return 1\n",
                metadata={
                    "path": "src/\x00a.py",
                    "qualname": "bad",
                    "source_hash": "a" * 64,
                    "tenant_id": "tenant-a",
                },
            )
        ]
    )
    index = CodeRagIndex(root=root, reader=reader, enabled=True, namespace="code-ns", top_k=5)

    results = await index.retrieve("bad", scope=OrchidRAGScope(tenant_id="tenant-a"))

    assert results == ()
