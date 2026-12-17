"""Repository map: parsing, lexical fallback, ranking, cache and budget."""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio

from orchid_coding.edit.registry import register_backend, unregister_backend
from orchid_coding.edit.text_editor import TextEditor
from orchid_coding.store import OrchidSQLiteCodingStore
from orchid_coding.symbols import FileEntry, RepoMapBuilder, SymbolCache, search

PY_APP = '''"""App module doc."""
from src import models
from .util import helper


class Paginator:
    """Paginate users."""

    def __init__(self, size: int = 10) -> None:
        self.size = size

    async def page(self, items: list[str]) -> list[str]:
        return items[: self.size]


def build(size: int) -> Paginator:
    """Build a paginator."""
    return Paginator(size)
'''

GO_SOURCE = """package main

// Add sums two numbers.
func Add(a int, b int) int {
    return a + b
}

type Server struct {
    Port int
}
"""

RUST_SOURCE = """/// A point.
pub struct Point {
    x: i32,
}

pub fn distance(a: &Point) -> i32 {
    a.x
}
"""


def _write(root: Path, relative: str, content: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _entry(repo_map: Any, path: str) -> Any:
    return next(entry for entry in repo_map.files if entry.path == path)


@pytest_asyncio.fixture
async def store(tmp_path: Path) -> Any:
    coding_store = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    await coding_store.open()
    yield coding_store
    await coding_store.close()


# ── Parsing ───────────────────────────────────────────────────────────────


async def test_python_signatures_without_bodies(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _write(root, "src/app.py", PY_APP)
    _write(root, "src/models.py", '"""Models."""\n\n\nclass User:\n    """A user."""\n')
    _write(root, "src/util.py", "def helper(value: str) -> str:\n    return value.upper()\n")

    repo_map = await RepoMapBuilder(root).build()
    entry = _entry(repo_map, "src/app.py")

    assert entry.resolved_by == "python"
    assert entry.module_doc == "App module doc."
    assert "src.models" in entry.imports
    assert "src.util.helper" in entry.imports
    symbols = {symbol.qualname: symbol for symbol in entry.symbols}
    assert symbols["Paginator"].kind == "type"
    assert symbols["Paginator"].signature == "class Paginator"
    assert symbols["Paginator.__init__"].kind == "method"
    assert symbols["Paginator.__init__"].signature == "def __init__(self, size: int=10) -> None"
    assert symbols["Paginator.page"].signature == "async def page(self, items: list[str]) -> list[str]"
    assert symbols["build"].kind == "function"
    assert symbols["build"].signature == "def build(size: int) -> Paginator"
    assert symbols["build"].doc_first_line == "Build a paginator."
    assert symbols["Paginator.__init__"].lineno < symbols["Paginator.__init__"].end_lineno
    for symbol in entry.symbols:
        assert "return" not in symbol.signature
        assert "self.size" not in symbol.signature


async def test_lexical_map_covers_go_and_rust(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("orchid_coding.symbols.repo_map.backend_for", lambda path, head=None: TextEditor())
    root = tmp_path / "repo"
    _write(root, "go/main.go", GO_SOURCE)
    _write(root, "rust/lib.rs", RUST_SOURCE)

    repo_map = await RepoMapBuilder(root).build()
    go = _entry(repo_map, "go/main.go")
    rust = _entry(repo_map, "rust/lib.rs")

    assert go.resolved_by == "text"
    assert rust.resolved_by == "text"
    go_symbols = {symbol.qualname: symbol for symbol in go.symbols}
    assert go_symbols["Add"].kind == "function"
    assert go_symbols["Add"].signature == "func Add(a int, b int) int"
    assert go_symbols["Add"].doc_first_line == "Add sums two numbers."
    assert go_symbols["Server"].kind == "type"
    assert go_symbols["Server"].signature == "type Server struct"
    assert "return" not in go_symbols["Add"].signature
    rust_symbols = {symbol.qualname: symbol for symbol in rust.symbols}
    assert rust_symbols["Point"].kind == "type"
    assert rust_symbols["Point"].signature == "pub struct Point"
    assert rust_symbols["Point"].doc_first_line == "A point."
    assert rust_symbols["distance"].kind == "function"
    assert rust_symbols["distance"].signature == "pub fn distance(a: &Point) -> i32"


async def test_lexical_map_covers_more_common_languages(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _write(root, "scripts/deploy.sh", "deploy() {\n  echo hi\n}\n")
    _write(root, "kotlin/Main.kt", "fun main() {\n}\n")
    _write(root, "ruby/app.rb", "module App\n  def run\n  end\nend\n")

    repo_map = await RepoMapBuilder(root).build()

    shell = {symbol.qualname: symbol for symbol in _entry(repo_map, "scripts/deploy.sh").symbols}
    kotlin = {symbol.qualname: symbol for symbol in _entry(repo_map, "kotlin/Main.kt").symbols}
    ruby = {symbol.qualname: symbol for symbol in _entry(repo_map, "ruby/app.rb").symbols}
    assert shell["deploy"].kind == "function"
    assert shell["deploy"].signature == "deploy()"
    assert kotlin["main"].kind == "function"
    assert ruby["App"].kind == "module"


class _FakeBackend:
    name = "fake_backend"

    def anchor_text(self, source: str, edit: Any, file: str = "<memory>") -> str:
        return ""

    def apply(self, source: str, edit: Any, file: str = "<memory>") -> str:
        return source

    def validate(self, source: str, file: str = "<memory>") -> None:
        return None


async def test_a_registered_edit_backend_name_is_reported(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _write(root, "src/x.foo", "def thing():\n    return 1\n")
    register_backend(".foo", _FakeBackend(), replace=True)
    try:
        entry = _entry(await RepoMapBuilder(root).build(), "src/x.foo")
    finally:
        unregister_backend(".foo")

    assert entry.resolved_by == "fake_backend"
    assert entry.symbols[0].resolved_by == "fake_backend"
    assert {symbol.qualname for symbol in entry.symbols} == {"thing"}


async def test_a_python_syntax_error_falls_back_without_a_body(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _write(root, "broken.py", "def ok():\n    return 1\n\ndef broken(:\n    pass\n")

    entry = _entry(await RepoMapBuilder(root).build(), "broken.py")

    assert entry.resolved_by == "text"
    signatures = [symbol.signature for symbol in entry.symbols]
    assert "def ok():" in signatures
    assert all("return" not in signature for signature in signatures)


async def test_a_kotlin_expression_body_is_not_rendered(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _write(root, "Main.kt", "fun f() = 1\n")

    entry = _entry(await RepoMapBuilder(root).build(), "Main.kt")

    assert entry.symbols[0].signature == "fun f() ="


async def test_c_block_comments_and_includes_are_parsed(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _write(
        root,
        "c/lib.c",
        "#include <stdio.h>\n/**\n * Adds numbers.\n */\nint add(int a, int b) {\n    return a + b;\n}\n",
    )

    entry = _entry(await RepoMapBuilder(root).build(), "c/lib.c")

    assert entry.imports == ("stdio.h",)
    assert entry.symbols[0].qualname == "add"
    assert entry.symbols[0].signature == "int add(int a, int b)"
    assert entry.symbols[0].doc_first_line == "Adds numbers."


async def test_a_one_line_c_definition_is_mapped_without_its_body(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _write(root, "c/one.c", "int add(int a, int b) { return a + b; }\n")

    entry = _entry(await RepoMapBuilder(root).build(), "c/one.c")

    assert entry.symbols[0].signature == "int add(int a, int b)"
    assert "return" not in entry.symbols[0].signature


async def test_c_header_guards_do_not_pollute_docs(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _write(
        root,
        "c/guard.h",
        "#ifndef GUARD_H\n#define GUARD_H\n/** Adds numbers. */\nint add(int a, int b) { return a + b; }\n#endif\n",
    )

    entry = _entry(await RepoMapBuilder(root).build(), "c/guard.h")

    assert "ifndef" not in entry.module_doc
    assert "define" not in entry.module_doc
    assert entry.symbols[0].doc_first_line == "Adds numbers."


async def test_go_grouped_imports_with_aliases_are_parsed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("orchid_coding.symbols.repo_map.backend_for", lambda path, head=None: TextEditor())
    root = tmp_path / "repo"
    _write(
        root,
        "go/imports.go",
        'package main\n\nimport (\n    "fmt"\n    _ "embed"\n    alias "os"\n)\n\nfunc Add() {}\n',
    )

    entry = _entry(await RepoMapBuilder(root).build(), "go/imports.go")

    assert entry.imports == ("embed", "fmt", "os")


async def test_python_lexical_fallback_keeps_annotations_and_strings(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _write(
        root,
        "defs.py",
        "def a(x: dict[str, int] = {}) -> None: pass\n"
        "def b(x={1: 2}): pass\n"
        "def c() -> 'a:b': pass\n\n"
        "def broken(:\n    pass\n",
    )

    entry = _entry(await RepoMapBuilder(root).build(), "defs.py")

    signatures = {symbol.qualname: symbol.signature for symbol in entry.symbols}
    assert signatures["a"] == "def a(x: dict[str, int] = {}) -> None:"
    assert signatures["b"] == "def b(x={1: 2}):"
    assert signatures["c"] == "def c() -> 'a:b':"
    assert all("pass" not in signature for signature in signatures.values())


async def test_python_definitions_under_control_flow_and_decorators_are_mapped(
    tmp_path: Path,
) -> None:
    root = tmp_path / "repo"
    _write(
        root,
        "src/conditional.py",
        "from typing import TYPE_CHECKING\n\n"
        "if TYPE_CHECKING:\n"
        "    def hidden() -> None:\n"
        "        pass\n\n"
        "def decorate(fn):\n"
        "    return fn\n\n"
        "@decorate\n"
        "def decorated() -> None:\n"
        "    pass\n",
    )

    entry = _entry(await RepoMapBuilder(root).build(), "src/conditional.py")

    symbols = {symbol.qualname: symbol for symbol in entry.symbols}
    assert "hidden" in symbols
    assert "decorated" in symbols
    assert symbols["decorated"].lineno == 10
    assert entry.module_doc == ""


async def test_the_map_reports_the_backend_for_every_file(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _write(root, "src/app.py", PY_APP)
    _write(root, "go/main.go", GO_SOURCE)

    repo_map = await RepoMapBuilder(root).build()

    by_path = {entry.path: entry.resolved_by for entry in repo_map.files}
    assert by_path["src/app.py"] == "python"
    assert by_path["go/main.go"] in {"text", "tree_sitter:go"}


async def test_binary_and_undecodable_files_are_skipped(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _write(root, "src/app.py", PY_APP)
    (root / "bin.dat").write_bytes(b"\x00\x01\x02")
    (root / "latin.txt").write_bytes(b"caf\xe9")

    repo_map = await RepoMapBuilder(root).build()

    assert [entry.path for entry in repo_map.files] == ["src/app.py"]


async def test_a_git_worktree_file_is_not_in_the_map(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _write(root, "src/app.py", PY_APP)
    (root / ".git").write_text("gitdir: /elsewhere/.git/worktrees/repo\n", encoding="utf-8")

    repo_map = await RepoMapBuilder(root).build()

    assert [entry.path for entry in repo_map.files] == ["src/app.py"]


async def test_a_git_directory_is_pruned(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _write(root, "src/app.py", PY_APP)
    for index in range(100):
        _write(root, f".git/objects/{index:02d}/blob", "not a symbol map")
    _write(root, ".venv/lib/site.py", "def ignored() -> None:\n    pass\n")

    repo_map = await RepoMapBuilder(root).build()

    assert [entry.path for entry in repo_map.files] == ["src/app.py"]


# ── Ranking, rendering and budget ────────────────────────────────────────


async def test_ranking_uses_task_paths_then_dependencies_then_symbols_then_fan_in(
    tmp_path: Path,
) -> None:
    root = tmp_path / "repo"
    _write(root, "src/target.py", "def target_fn() -> None:\n    pass\n")
    _write(root, "src/dependency.py", "def dependency_fn() -> None:\n    pass\n")
    _write(root, "src/named.py", "def named_symbol() -> None:\n    pass\n")
    _write(root, "src/popular.py", "def popular() -> None:\n    pass\n")
    _write(root, "src/importer_one.py", "import src.popular\n")
    _write(root, "src/importer_two.py", "import src.popular\n")
    repo_map = await RepoMapBuilder(root).build()

    rendered = repo_map.render(
        token_budget=10_000,
        task_paths=("src/target.py",),
        dependency_paths=("src/dependency.py",),
        task_terms=("named",),
    )
    headers = [line for line in rendered.splitlines() if line.startswith("src/")]

    assert headers[:4] == [
        "src/target.py [python]",
        "src/dependency.py [python]",
        "src/named.py [python]",
        "src/popular.py [python]",
    ]


async def test_render_is_deterministic_and_never_emits_a_body(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _write(root, "src/app.py", PY_APP)
    _write(root, "go/main.go", GO_SOURCE)
    first = await RepoMapBuilder(root).build()
    second = await RepoMapBuilder(root).build()

    one = first.render(token_budget=10_000)
    two = second.render(token_budget=10_000)

    assert one == two
    assert "# repo map (signatures only; bodies excluded)" in one
    assert "return" not in one
    assert "self.size" not in one


async def test_a_tight_budget_returns_a_complete_prefix(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _write(root, "src/app.py", PY_APP)
    _write(root, "go/main.go", GO_SOURCE)
    repo_map = await RepoMapBuilder(root).build()
    full = repo_map.render(token_budget=10_000)
    tight = repo_map.render(token_budget=40)

    assert tight
    assert len(tight) < len(full)
    assert full.startswith(tight)
    for line in tight.splitlines():
        assert line in full.splitlines()


async def test_query_matches_qualnames_and_signatures(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _write(root, "src/app.py", PY_APP)
    repo_map = await RepoMapBuilder(root).build()

    by_name = repo_map.query("page")
    by_signature = repo_map.query("list[str]")
    limited = repo_map.query("", limit=1)

    assert any(symbol.qualname == "Paginator.page" for symbol in by_name)
    assert any(symbol.qualname == "Paginator.page" for symbol in by_signature)
    assert len(limited) == 1
    assert search(repo_map, "paginator") == repo_map.query("paginator")


# ── Cache and performance ─────────────────────────────────────────────────


async def test_the_store_cache_hits_and_reparses_only_the_changed_file(
    tmp_path: Path, store: OrchidSQLiteCodingStore
) -> None:
    root = tmp_path / "repo"
    _write(root, "src/app.py", PY_APP)
    _write(root, "src/other.py", "def other() -> None:\n    pass\n")
    cache = SymbolCache(store, root)
    builder = RepoMapBuilder(root)

    first = await builder.build(cache=cache)
    assert set(builder.parsed) == {"src/app.py", "src/other.py"}
    assert {entry.path for entry in first.files} == {"src/app.py", "src/other.py"}

    builder.parsed.clear()
    second = await builder.build(cache=cache)
    assert builder.parsed == []
    assert cache.hits == 2
    assert {entry.path for entry in second.files} == {"src/app.py", "src/other.py"}

    _write(root, "src/app.py", PY_APP.replace("Build a paginator.", "Build one paginator."))
    builder.parsed.clear()
    third = await builder.build(cache=cache)

    assert builder.parsed == ["src/app.py"]
    assert cache.misses >= 1
    app = _entry(third, "src/app.py")
    assert any(symbol.doc_first_line == "Build one paginator." for symbol in app.symbols)


async def test_a_corrupt_cache_row_is_a_miss_and_rebuilds(tmp_path: Path, store: OrchidSQLiteCodingStore) -> None:
    root = tmp_path / "repo"
    _write(root, "src/app.py", PY_APP)
    cache = SymbolCache(store, root)
    builder = RepoMapBuilder(root)
    await builder.build(cache=cache)

    connection = sqlite3.connect(store.path)
    try:
        connection.execute("UPDATE coding_symbol_cache SET symbols = ?", ("{not json",))
        connection.commit()
    finally:
        connection.close()
    builder.parsed.clear()
    rebuilt = await builder.build(cache=cache)
    assert builder.parsed == ["src/app.py"]
    assert _entry(rebuilt, "src/app.py").symbols

    connection = sqlite3.connect(store.path)
    try:
        connection.execute(
            "UPDATE coding_symbol_cache SET symbols = ?",
            ('{"path":"src/app.py","symbols":["x"],"resolved_by":"text"}',),
        )
        connection.commit()
    finally:
        connection.close()
    builder.parsed.clear()
    await builder.build(cache=cache)
    assert builder.parsed == ["src/app.py"]

    connection = sqlite3.connect(store.path)
    try:
        connection.execute(
            "UPDATE coding_symbol_cache SET symbols = ?",
            ('{"path":"src/app.py","resolved_by":"text"}',),
        )
        connection.commit()
    finally:
        connection.close()
    builder.parsed.clear()
    await builder.build(cache=cache)
    assert builder.parsed == ["src/app.py"]


async def test_the_cache_detects_a_same_size_content_change(tmp_path: Path, store: OrchidSQLiteCodingStore) -> None:
    root = tmp_path / "repo"
    _write(root, "src/app.py", "def f():\n    return 1\n")
    cache = SymbolCache(store, root)
    builder = RepoMapBuilder(root)
    await builder.build(cache=cache)

    _write(root, "src/app.py", "def f():\n    return 2\n")
    builder.parsed.clear()
    await builder.build(cache=cache)

    assert builder.parsed == ["src/app.py"]


async def test_the_cache_never_lives_in_the_worktree(tmp_path: Path, store: OrchidSQLiteCodingStore) -> None:
    root = tmp_path / "repo"
    _write(root, "src/app.py", PY_APP)
    cache = SymbolCache(store, root)

    await RepoMapBuilder(root).build(cache=cache)

    assert not any(path.name.startswith("symbol-cache") for path in root.rglob("*"))
    assert not (root / ".orchid-coding").exists()


async def test_a_cold_rebuild_of_one_thousand_files_stays_under_two_seconds(
    tmp_path: Path,
) -> None:
    root = tmp_path / "repo"
    for index in range(1_000):
        _write(
            root,
            f"pkg/mod_{index:04d}.py",
            f"def f_{index}() -> int:\n    return {index}\n",
        )
    builder = RepoMapBuilder(root)
    started = time.perf_counter()
    first = await builder.build()
    elapsed = time.perf_counter() - started
    second = await RepoMapBuilder(root).build()

    assert elapsed < 2.0
    assert len(first.files) == 1_000
    assert first.files == second.files
    assert first.render(token_budget=10_000) == second.render(token_budget=10_000)


async def test_task_paths_match_literals_before_globs_and_ignore_broken_globs(
    tmp_path: Path,
) -> None:
    root = tmp_path / "repo"
    _write(root, "src/[draft].py", "def draft() -> None:\n    pass\n")
    _write(root, "src/other.py", "def other() -> None:\n    pass\n")
    repo_map = await RepoMapBuilder(root).build()

    rendered = repo_map.render(
        token_budget=10_000,
        task_paths=("src/[draft].py", "src/[broken"),
    )
    headers = [line for line in rendered.splitlines() if line.startswith("src/")]

    assert headers[0] == "src/[draft].py [python]"


class _LegacyFakeCache:
    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], FileEntry] = {}
        self.gets = 0
        self.puts = 0

    async def get(self, path: str, sha256: str) -> FileEntry | None:
        self.gets += 1
        return self.rows.get((path, sha256))

    async def put(self, path: str, sha256: str, entry: FileEntry) -> None:
        self.puts += 1
        self.rows[(path, sha256)] = entry


async def test_legacy_get_put_cache_keeps_full_builder_path_and_stats(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _write(root, "src/app.py", "def build() -> int:\n    return 1\n")
    cache = _LegacyFakeCache()
    builder = RepoMapBuilder(root)
    first, stats = await builder.build_with_cache(cache=cache)
    second = await builder.build(cache=cache)
    assert [entry.path for entry in first.files] == ["src/app.py"]
    assert first.files == second.files
    assert cache.puts == 1 and cache.gets == 2
    assert stats == {
        "hits": 0,
        "misses": 0,
        "parsed": 1,
        "deleted": 0,
        "evicted": 0,
        "reused": 0,
        "entries": 1,
    }
    assert builder.last_stats["parsed"] == 0
    full = await RepoMapBuilder(root).build(refresh="full")
    assert full.files == first.files
    assert isinstance(first.files[0], FileEntry)
