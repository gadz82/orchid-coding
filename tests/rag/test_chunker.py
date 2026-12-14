"""Code RAG chunking, tenant scope, opt-in gate and stale-document exclusion."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from orchid_ai import (
    OrchidDocument,
    OrchidSearchResult,
    OrchidVectorReader,
    OrchidVectorWriter,
)
from orchid_ai.rag.scopes import OrchidRAGScope, scope_key

from orchid_coding.config.schema import CodingConfig, RagConfig, RoleConfig, RolesConfig
from orchid_coding.rag import (
    DEFAULT_CODE_RAG_NAMESPACE,
    CodeChunk,
    CodeRagIndex,
    build_code_rag,
    chunk_symbols,
)
from orchid_coding.symbols.repo_map import SymbolEntry

SOURCE = "import os\n\n\ndef helper():\n    return 1\n\n\nclass App:\n    def run(self):\n        return 2\n"


def _roles() -> RolesConfig:
    return RolesConfig(
        planner=RoleConfig(agent="planner"),
        implementer=RoleConfig(agent="implementer"),
        verifier=RoleConfig(agent="verifier"),
    )


def _config(**rag: object) -> CodingConfig:
    data: dict[str, object] = {"roles": _roles()}
    if rag:
        data["rag"] = rag
    return CodingConfig.model_validate(data)


def _symbols(path: str = "src/app.py") -> tuple[SymbolEntry, ...]:
    return (
        SymbolEntry(
            path=path,
            qualname="helper",
            kind="function",
            lineno=4,
            end_lineno=5,
            signature="def helper()",
        ),
        SymbolEntry(
            path=path,
            qualname="App",
            kind="type",
            lineno=8,
            end_lineno=10,
            signature="class App",
        ),
        SymbolEntry(
            path=path,
            qualname="App.run",
            kind="method",
            lineno=9,
            end_lineno=10,
            signature="def run(self)",
        ),
    )


def _write_repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.py").write_text(SOURCE, encoding="utf-8")
    return root


class FakeWriter(OrchidVectorWriter):
    def __init__(self) -> None:
        self.calls: list[tuple[str, list[OrchidDocument]]] = []
        self.documents: list[OrchidDocument] = []

    async def index(self, documents: list[OrchidDocument], namespace: str) -> None:
        self.calls.append((namespace, list(documents)))
        self.documents.extend(documents)

    async def upsert(self, documents: list[OrchidDocument], namespace: str) -> None:
        self.calls.append((namespace, list(documents)))
        by_id = {document.id: document for document in self.documents}
        for document in documents:
            if document.id is not None:
                by_id[document.id] = document
        self.documents = list(by_id.values())

    async def delete(self, document_ids: list[str], namespace: str) -> None:
        self.calls.append((namespace, []))
        self.documents = [document for document in self.documents if document.id not in set(document_ids)]


class FakeReader(OrchidVectorReader):
    """A reader that returns all stored documents, ignoring scope filters."""

    def __init__(self, documents: list[OrchidDocument]) -> None:
        self.documents = list(documents)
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
        return [OrchidSearchResult(document=document, score=1.0) for document in self.documents]


def test_chunk_symbols_emits_one_document_per_symbol_with_metadata(tmp_path: Path) -> None:
    root = _write_repo(tmp_path)
    source = root / "src" / "app.py"

    chunks = chunk_symbols(source, _symbols())

    assert len(chunks) == 3
    assert [chunk.qualname for chunk in chunks] == ["helper", "App", "App.run"]
    assert [chunk.kind for chunk in chunks] == ["function", "type", "method"]
    assert [chunk.lineno for chunk in chunks] == [4, 8, 9]
    assert chunks[0].text == "def helper():\n    return 1"
    assert chunks[1].text == "class App:\n    def run(self):\n        return 2"
    assert chunks[2].text == "    def run(self):\n        return 2"
    expected_hash = hashlib.sha256(source.read_bytes()).hexdigest()
    for chunk in chunks:
        metadata = chunk.metadata()
        assert metadata["path"] == "src/app.py"
        assert metadata["qualname"] == chunk.qualname
        assert metadata["kind"] == chunk.kind
        assert metadata["lineno"] == chunk.lineno
        assert metadata["source_hash"] == expected_hash
        assert chunk.path == "src/app.py"
    assert len({chunk.document_id() for chunk in chunks}) == 3


def test_chunk_symbols_is_empty_for_missing_or_empty_inputs(tmp_path: Path) -> None:
    assert chunk_symbols(tmp_path / "missing.py", _symbols()) == ()
    assert chunk_symbols(tmp_path / "missing.py", ()) == ()


def test_config_rag_is_off_by_default_and_strict(tmp_path: Path) -> None:
    config = CodingConfig(roles=_roles())

    assert config.rag == RagConfig()
    assert config.rag.enabled is False
    assert config.rag.namespace == DEFAULT_CODE_RAG_NAMESPACE
    assert build_code_rag(config, root=tmp_path) is None
    enabled = _config(enabled=True, namespace="code", top_k=3)
    assert build_code_rag(enabled, root=tmp_path) is not None
    with pytest.raises(ValueError, match="unknown key"):
        _config(bogus=True)
    with pytest.raises(ValueError, match="unknown key"):
        _config(enabled=True, unexpected=1)


@pytest.mark.asyncio
async def test_opt_in_indexing_makes_no_writer_or_reader_call(tmp_path: Path) -> None:
    root = _write_repo(tmp_path)
    writer = FakeWriter()
    reader = FakeReader([])
    config = _config()
    index = CodeRagIndex.from_config(config, root=root, reader=reader, writer=writer)
    scope = OrchidRAGScope(tenant_id="tenant-a")

    assert index.enabled is False
    assert await index.index_symbols(root / "src" / "app.py", _symbols(), scope=scope) == 0
    assert await index.retrieve("helper", scope=scope) == ()
    assert writer.calls == []
    assert reader.calls == []
    assert build_code_rag(config, root=root, reader=reader, writer=writer) is None


@pytest.mark.asyncio
async def test_index_writes_one_tenant_scoped_document_per_symbol(tmp_path: Path) -> None:
    root = _write_repo(tmp_path)
    writer = FakeWriter()
    index = CodeRagIndex.from_config(
        _config(enabled=True, namespace="code-ns", top_k=3),
        root=root,
        writer=writer,
    )
    scope = OrchidRAGScope(tenant_id="tenant-a")

    written = await index.index_symbols(root / "src" / "app.py", _symbols(), scope=scope)

    assert written == 3
    assert len(writer.calls) == 1
    namespace, documents = writer.calls[0]
    assert namespace == "code-ns"
    assert len(documents) == 3
    for document, chunk in zip(documents, chunk_symbols(root / "src" / "app.py", _symbols()), strict=True):
        assert document.id is not None
        assert document.page_content == chunk.text
        metadata = document.metadata
        assert metadata["path"] == "src/app.py"
        assert metadata["qualname"] == chunk.qualname
        assert metadata["kind"] == chunk.kind
        assert metadata["lineno"] == chunk.lineno
        assert metadata["source_hash"] == chunk.source_hash
        assert metadata["tenant_id"] == "tenant-a"
        assert metadata["scope"] == "tenant"
        assert metadata["scope_key"] == scope_key(scope)


@pytest.mark.asyncio
async def test_retrieval_is_tenant_scoped_and_uses_the_dedicated_namespace(tmp_path: Path) -> None:
    root = _write_repo(tmp_path)
    writer = FakeWriter()
    index = CodeRagIndex.from_config(
        _config(enabled=True, namespace="code-ns", top_k=2),
        root=root,
        writer=writer,
    )
    tenant_a = OrchidRAGScope(tenant_id="tenant-a")
    tenant_b = OrchidRAGScope(tenant_id="tenant-b")
    chunks = chunk_symbols(root / "src" / "app.py", _symbols())
    await index.index_chunks(chunks, scope=tenant_a)
    await index.index_chunks(chunks, scope=tenant_b)
    assert len(writer.documents) == 6
    assert len({document.id for document in writer.documents}) == 6
    reader = FakeReader(writer.documents)
    index = CodeRagIndex.from_config(
        _config(enabled=True, namespace="code-ns", top_k=2),
        root=root,
        reader=reader,
        writer=writer,
    )

    results_a = await index.retrieve("helper", scope=tenant_a)
    results_b = await index.retrieve("helper", scope=tenant_b)

    assert len(results_a) == 3
    assert all(result.document.metadata["tenant_id"] == "tenant-a" for result in results_a)
    assert len(results_b) == 3
    assert all(result.document.metadata["tenant_id"] == "tenant-b" for result in results_b)
    assert reader.calls[0] == ("helper", "code-ns", 2, tenant_a)
    assert reader.calls[1] == ("helper", "code-ns", 2, tenant_b)


@pytest.mark.asyncio
async def test_stale_documents_are_excluded_and_fresh_ones_returned(tmp_path: Path) -> None:
    root = _write_repo(tmp_path)
    writer = FakeWriter()
    index = CodeRagIndex.from_config(_config(enabled=True), root=root, writer=writer)
    scope = OrchidRAGScope(tenant_id="tenant-a")
    stale_path = root / "src" / "stale.py"
    fresh_path = root / "src" / "fresh.py"
    stale_path.write_text("def stale():\n    return 1\n", encoding="utf-8")
    fresh_path.write_text("def fresh():\n    return 2\n", encoding="utf-8")
    stale_symbol = SymbolEntry(
        path="src/stale.py",
        qualname="stale",
        kind="function",
        lineno=1,
        end_lineno=2,
        signature="def stale()",
    )
    fresh_symbol = SymbolEntry(
        path="src/fresh.py",
        qualname="fresh",
        kind="function",
        lineno=1,
        end_lineno=2,
        signature="def fresh()",
    )
    await index.index_symbols(stale_path, [stale_symbol], scope=scope)
    await index.index_symbols(fresh_path, [fresh_symbol], scope=scope)
    stale_path.write_text("def stale():\n    return 99\n", encoding="utf-8")
    reader = FakeReader(writer.documents)
    index = CodeRagIndex.from_config(_config(enabled=True), root=root, reader=reader, writer=writer)

    results = await index.retrieve("symbol", scope=scope)

    assert len(results) == 1
    assert results[0].document.metadata["qualname"] == "fresh"
    assert results[0].document.metadata["path"] == "src/fresh.py"


@pytest.mark.asyncio
async def test_missing_or_escaping_paths_are_excluded(tmp_path: Path) -> None:
    root = _write_repo(tmp_path)
    scope = OrchidRAGScope(tenant_id="tenant-a")
    outside = tmp_path / "outside.py"
    outside.write_text("def escape():\n    return 1\n", encoding="utf-8")
    digest = hashlib.sha256(outside.read_bytes()).hexdigest()
    escaping = OrchidDocument(
        id="escape",
        page_content="def escape():\n    return 1\n",
        metadata={
            "path": "../outside.py",
            "qualname": "escape",
            "kind": "function",
            "lineno": 1,
            "source_hash": digest,
            "tenant_id": "tenant-a",
        },
    )
    missing = OrchidDocument(
        id="missing",
        page_content="",
        metadata={
            "path": "src/missing.py",
            "qualname": "gone",
            "kind": "function",
            "lineno": 1,
            "source_hash": digest,
            "tenant_id": "tenant-a",
        },
    )
    index = CodeRagIndex(
        root=root,
        reader=FakeReader([escaping, missing]),
        enabled=True,
    )

    assert await index.retrieve("escape", scope=scope) == ()


@pytest.mark.asyncio
async def test_explicit_chunk_indexing_and_document_id_stability(tmp_path: Path) -> None:
    root = _write_repo(tmp_path)
    writer = FakeWriter()
    index = CodeRagIndex(root=root, writer=writer, enabled=True)
    scope = OrchidRAGScope(tenant_id="tenant-a")
    chunk = CodeChunk(
        path="src/app.py",
        qualname="helper",
        kind="function",
        lineno=4,
        text="def helper():\n    return 1",
        end_lineno=5,
        source_hash=hashlib.sha256((root / "src" / "app.py").read_bytes()).hexdigest(),
    )
    await index.index_chunks([chunk], scope=scope)
    first_id = writer.documents[0].id
    await index.index_chunks([chunk], scope=scope)

    assert len(writer.documents) == 1
    assert writer.documents[0].id == first_id
