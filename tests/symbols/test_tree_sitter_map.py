"""Repo map integration: tree-sitter parser selection and deterministic symbols."""

from __future__ import annotations

from pathlib import Path

import pytest

from orchid_coding.symbols import RepoMapBuilder

pytest.importorskip("tree_sitter")
pytest.importorskip("tree_sitter_go")

GO_SOURCE = """\
package main

func Serve(x int) string {
    return "x"
}

type Server struct{}
func (s *Server) Handle(x int) error { return nil }
"""


async def test_the_repo_map_uses_tree_sitter_for_go(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "main.go").write_text(GO_SOURCE, encoding="utf-8")

    repo_map = await RepoMapBuilder(root).build()

    assert len(repo_map.files) == 1
    entry = repo_map.files[0]
    assert entry.resolved_by == "tree_sitter:go"
    assert [(symbol.qualname, symbol.kind) for symbol in entry.symbols] == [
        ("Serve", "function"),
        ("Server", "type"),
        ("Server.Handle", "method"),
    ]
    assert "return" not in entry.symbols[0].signature


async def test_tree_sitter_symbols_render_with_the_resolver(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "main.go").write_text(GO_SOURCE, encoding="utf-8")

    rendered = (await RepoMapBuilder(root).build()).render(token_budget=10_000)

    assert "main.go [tree_sitter:go]" in rendered
    assert "func Serve(x int) string" in rendered


async def test_a_broken_tree_sitter_parser_falls_back_to_lexical(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "main.go").write_text(GO_SOURCE, encoding="utf-8")

    class Broken:
        name = "tree_sitter:go"

        def symbols(self, source: str, file: str) -> object:
            raise RuntimeError("parser failed")

    monkeypatch.setattr("orchid_coding.symbols.repo_map.backend_for", lambda path, head=None: Broken())

    repo_map = await RepoMapBuilder(root).build()

    assert repo_map.files[0].resolved_by == "text"
    assert any(symbol.qualname == "Serve" for symbol in repo_map.files[0].symbols)
