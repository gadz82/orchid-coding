"""Repository map: parsing, lexical fallback, ranking, cache and budget."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest_asyncio

from orchid_coding.store import OrchidSQLiteCodingStore
from orchid_coding.symbols import RepoMapBuilder, SymbolCache, search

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


async def test_lexical_map_covers_go_and_rust(tmp_path: Path) -> None:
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


async def test_the_map_reports_the_backend_for_every_file(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _write(root, "src/app.py", PY_APP)
    _write(root, "go/main.go", GO_SOURCE)

    repo_map = await RepoMapBuilder(root).build()

    by_path = {entry.path: entry.resolved_by for entry in repo_map.files}
    assert by_path == {"go/main.go": "text", "src/app.py": "python"}


async def test_binary_and_undecodable_files_are_skipped(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _write(root, "src/app.py", PY_APP)
    (root / "bin.dat").write_bytes(b"\x00\x01\x02")
    (root / "latin.txt").write_bytes(b"caf\xe9")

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
