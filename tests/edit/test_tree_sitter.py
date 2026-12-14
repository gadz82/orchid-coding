"""Tree-sitter backend: optional grammar, exact spans, validation and fallback."""

from __future__ import annotations

import importlib
from pathlib import Path
from typing import Any

import pytest

from orchid_coding.edit.applier import EditApplier
from orchid_coding.edit.ir import (
    ANCHOR_NOT_FOUND,
    INVALID_EDIT,
    EditError,
    SymbolAnchor,
    SymbolEdit,
    sha256_bytes,
    sha256_text,
)
from orchid_coding.edit.registry import backend_for
from orchid_coding.edit.text_editor import TextEditor
from orchid_coding.edit.tree_sitter_editor import TREE_SITTER_EXTENSIONS, TreeSitterEditor

pytest.importorskip("tree_sitter")
pytest.importorskip("tree_sitter_go")
pytest.importorskip("tree_sitter_javascript")
pytest.importorskip("tree_sitter_rust")
pytest.importorskip("tree_sitter_typescript")

GO_SOURCE = """\
package main

func Serve(x int) string {
    return "x"
}

type Server struct{}
func (s *Server) Handle(x int) error { return nil }
"""
JS_SOURCE = """\
function serve(x) { return x; }
class Server { handle(x) { return x; } }
"""
RUST_SOURCE = """\
fn serve(x: i32) -> i32 { x }
struct Server;
impl Server { fn handle(&self) {} }
"""


def _anchor(path: str, symbol: str, kind: str, **kwargs: Any) -> SymbolAnchor:
    return SymbolAnchor(path, symbol, kind, **kwargs)


def test_go_backend_resolves_functions_type_and_method() -> None:
    backend = backend_for("main.go")

    assert isinstance(backend, TreeSitterEditor)
    assert backend.name == "tree_sitter:go"
    assert [(symbol.qualname, symbol.kind) for symbol in backend.symbols(GO_SOURCE, "main.go")] == [
        ("Serve", "function"),
        ("Server", "type"),
        ("Server.Handle", "method"),
    ]


@pytest.mark.parametrize(
    ("file", "source", "expected"),
    [
        ("main.js", JS_SOURCE, [("serve", "function"), ("Server", "type"), ("Server.handle", "method")]),
        ("main.rs", RUST_SOURCE, [("serve", "function"), ("Server", "type"), ("Server.handle", "method")]),
    ],
)
def test_javascript_and_rust_backends_resolve_symbols(file: str, source: str, expected: list[tuple[str, str]]) -> None:
    backend = backend_for(file)

    assert backend.name.startswith("tree_sitter:")
    assert [(symbol.qualname, symbol.kind) for symbol in backend.symbols(source, file)] == expected


def test_replace_with_own_source_is_byte_identical_for_every_go_symbol() -> None:
    backend = backend_for("main.go")

    for symbol in backend.symbols(GO_SOURCE, "main.go"):
        anchor = _anchor("main.go", symbol.qualname, symbol.kind)
        current = backend.anchor_text(GO_SOURCE, SymbolEdit(anchor, "replace", "x"), "main.go")

        assert backend.apply(GO_SOURCE, SymbolEdit(anchor, "replace", current), "main.go") == GO_SOURCE


def test_replace_with_own_source_is_byte_identical_through_the_applier(tmp_path: Path) -> None:
    source = GO_SOURCE
    path = tmp_path / "main.go"
    path.write_text(source, encoding="utf-8")
    backend = backend_for("main.go")
    anchor = _anchor("main.go", "Serve", "function")
    current = backend.anchor_text(source, SymbolEdit(anchor, "replace", "x"), "main.go")
    hashed = SymbolAnchor("main.go", "Serve", "function", content_hash=sha256_text(current))

    result = EditApplier(tmp_path, backend_selector=backend_for).apply(SymbolEdit(hashed, "replace", current))

    assert result.ok is True, result.error_detail
    assert result.resolved_by == "tree_sitter:go"
    assert result.before_sha == result.applied_sha == sha256_bytes(source.encode("utf-8"))
    assert path.read_text(encoding="utf-8") == source


def test_a_missing_grammar_falls_back_to_text(monkeypatch: pytest.MonkeyPatch) -> None:
    real_import = importlib.import_module

    def fake_import(name: str, package: str | None = None) -> Any:
        if name == "tree_sitter_go":
            raise ImportError("grammar not installed")
        return real_import(name, package)

    monkeypatch.setattr("orchid_coding.edit.tree_sitter_editor.importlib.import_module", fake_import)

    backend = backend_for("main.go")

    assert isinstance(backend, TextEditor)
    assert backend.name == "text"


def test_an_unknown_extension_still_uses_text() -> None:
    assert backend_for("notes.unknown").name == "text"
    assert ".go" in TREE_SITTER_EXTENSIONS


def test_binary_source_is_refused() -> None:
    backend = backend_for("main.go")

    with pytest.raises(EditError) as caught:
        backend.validate("package main\n\x00", "main.go")

    assert caught.value.code == "unsupported_file_type"


def test_a_stale_hash_is_refused_through_the_tree_sitter_applier(tmp_path: Path) -> None:
    source = GO_SOURCE
    path = tmp_path / "main.go"
    path.write_text(source, encoding="utf-8")
    anchor = _anchor("main.go", "Serve", "function", content_hash="0" * 64)

    result = EditApplier(tmp_path, backend_selector=backend_for).apply(SymbolEdit(anchor, "replace", "x"))

    assert result.ok is False
    assert result.error_code == "stale_anchor"
    assert result.resolved_by == "tree_sitter:go"
    assert path.read_text(encoding="utf-8") == source


def test_invalid_syntax_is_refused() -> None:
    backend = backend_for("main.go")

    with pytest.raises(EditError) as caught:
        backend.validate("func Broken( {", "main.go")

    assert caught.value.code == INVALID_EDIT


def test_append_module_requires_a_module_anchor() -> None:
    backend = backend_for("main.go")
    anchor = _anchor("main.go", "Serve", "function")

    with pytest.raises(EditError) as caught:
        backend.apply(GO_SOURCE, SymbolEdit(anchor, "append_module", "// appended\n"), "main.go")

    assert caught.value.code == INVALID_EDIT


def test_module_anchor_supports_insert_before_and_after() -> None:
    backend = backend_for("main.go")
    anchor = _anchor("main.go", "", "module")

    before = backend.apply(GO_SOURCE, SymbolEdit(anchor, "insert_before", "// before\n"), "main.go")
    after = backend.apply(GO_SOURCE, SymbolEdit(anchor, "insert_after", "// after\n"), "main.go")

    assert before.startswith("// before\npackage main")
    assert after.endswith("// after\n")


def test_a_single_line_bound_falls_back_to_text() -> None:
    source = "package main\n\nfunc Serve() {\n    return\n}\n"
    backend = backend_for("main.go")
    anchor = _anchor("main.go", "", "function", line_start=4)

    current = backend.anchor_text(source, SymbolEdit(anchor, "replace", "x"), "main.go")

    assert current == "    return\n"
    assert backend.resolved_by == "text"


def test_a_literal_line_anchor_falls_back_to_text_and_is_named() -> None:
    backend = backend_for("main.go")
    anchor = _anchor("main.go", 'return "x"', "function")

    current = backend.anchor_text(GO_SOURCE, SymbolEdit(anchor, "replace", "x"), "main.go")
    result = backend.apply(
        GO_SOURCE,
        SymbolEdit(anchor, "replace", current),
        "main.go",
    )

    assert backend.name == "tree_sitter:go"
    assert backend.resolved_by == "text"
    assert result == GO_SOURCE


def test_an_unknown_symbol_is_a_typed_refusal() -> None:
    backend = backend_for("main.go")
    anchor = _anchor("main.go", "Missing", "function")

    with pytest.raises(EditError) as caught:
        backend.anchor_text(GO_SOURCE, SymbolEdit(anchor, "replace", "x"), "main.go")

    assert caught.value.code == ANCHOR_NOT_FOUND


def test_a_duplicate_symbol_requires_an_occurrence() -> None:
    source = "package main\n\nfunc Same() {}\nfunc Same() {}\n"
    backend = backend_for("main.go")

    with pytest.raises(EditError) as caught:
        backend.anchor_text(source, SymbolEdit(_anchor("main.go", "Same", "function"), "replace", "x"), "main.go")

    assert caught.value.code == ANCHOR_NOT_FOUND
