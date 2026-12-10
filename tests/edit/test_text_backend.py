"""Text backend tests: ranges, literal selectors, invariants and binary refusal."""

from __future__ import annotations

import builtins
from pathlib import Path
from typing import Self

import pytest

from orchid_coding.edit.applier import EditApplier
from orchid_coding.edit.ir import (
    ANCHOR_NOT_FOUND,
    INVALID_EDIT,
    STALE_ANCHOR,
    EditError,
    SymbolAnchor,
    SymbolEdit,
    sha256_bytes,
    sha256_text,
)
from orchid_coding.edit.registry import (
    UNSUPPORTED_ENCODING,
    UNSUPPORTED_FILE_TYPE,
    backend_for,
)
from orchid_coding.edit.text_editor import TextEditor, decode_source, read_source

EDITOR = TextEditor()


def _anchor(file: str, symbol: str = "", kind: str = "function", **kwargs: object) -> SymbolAnchor:
    return SymbolAnchor(file, symbol, kind, **kwargs)  # type: ignore[arg-type]


def _edit(anchor: SymbolAnchor, op: str = "replace", text: str = "x") -> SymbolEdit:
    return SymbolEdit(anchor, op, text)  # type: ignore[arg-type]


def _anchor_text(source: str, anchor: SymbolAnchor, file: str) -> str:
    return EDITOR.anchor_text(source, _edit(anchor), file)


def test_a_range_replacement_with_identical_bytes_is_a_no_op() -> None:
    source = 'fn main() {\n    let value = 1;\nprintln!("{}", value);\n}\n'
    anchor = _anchor("main.rs", kind="function", line_start=2, line_end=3)
    current = _anchor_text(source, anchor, "main.rs")

    assert current == '    let value = 1;\nprintln!("{}", value);\n'
    assert EDITOR.apply(source, _edit(anchor, text=current), "main.rs") == source


def test_a_no_op_replace_through_the_applier_keeps_both_hashes(tmp_path: Path) -> None:
    source = "fn main() {\n    let value = 1;\n}\n"
    path = tmp_path / "main.rs"
    path.write_text(source, encoding="utf-8")
    anchor = _anchor("main.rs", kind="function", line_start=2, line_end=2)
    current = _anchor_text(source, anchor, "main.rs")
    anchored = SymbolAnchor(
        "main.rs",
        "",
        "function",
        line_start=2,
        line_end=2,
        content_hash=sha256_text(current),
    )

    result = EditApplier(tmp_path, backend_selector=backend_for).apply(SymbolEdit(anchored, "replace", current))

    assert result.ok is True
    assert result.resolved_by == "text"
    assert result.before_sha == result.applied_sha == sha256_bytes(source.encode("utf-8"))
    assert path.read_text(encoding="utf-8") == source


def test_an_explicit_range_wins_over_the_literal_selector() -> None:
    source = "alpha\nbeta\nalpha\n"

    assert _anchor_text(source, _anchor("notes.txt", "alpha", line_start=3), "notes.txt") == "alpha\n"
    assert _anchor_text(source, _anchor("notes.txt", "alpha", line_end=2), "notes.txt") == "beta\n"


def test_a_range_beyond_the_file_is_an_anchor_failure() -> None:
    with pytest.raises(EditError) as caught:
        _anchor_text("alpha\n", _anchor("notes.txt", "alpha", line_start=2), "notes.txt")

    assert caught.value.code == ANCHOR_NOT_FOUND
    assert "outside" in caught.value.detail


def test_literal_selector_needs_an_occurrence_when_repeated() -> None:
    source = "fn main() {\n}\n\nfn main() {\n}\n"

    with pytest.raises(EditError) as caught:
        _anchor_text(source, _anchor("main.rs", "fn main"), "main.rs")

    assert caught.value.code == ANCHOR_NOT_FOUND
    assert "occurs on 2 lines" in caught.value.detail
    assert "occurrence 1 at line 1" in caught.value.detail
    assert "occurrence 2 at line 4" in caught.value.detail
    assert "pass occurrence=1..2" in caught.value.detail


def test_occurrence_selects_the_nth_matching_line() -> None:
    source = "fn main() {\n}\n\nfn main() {\n}\n"

    assert _anchor_text(source, _anchor("main.rs", "fn main", occurrence=2), "main.rs") == "fn main() {\n"

    with pytest.raises(EditError) as caught:
        _anchor_text(source, _anchor("main.rs", "fn main", occurrence=3), "main.rs")

    assert caught.value.code == ANCHOR_NOT_FOUND
    assert "occurrence 3 is out of range" in caught.value.detail


def test_a_missing_literal_selector_is_an_anchor_failure() -> None:
    with pytest.raises(EditError) as caught:
        _anchor_text("alpha\n", _anchor("notes.txt", "missing"), "notes.txt")

    assert caught.value.code == ANCHOR_NOT_FOUND
    assert "does not occur" in caught.value.detail


def test_a_module_anchor_covers_the_whole_file_and_ignores_line_hints() -> None:
    source = "alpha\nbeta\n"

    assert _anchor_text(source, _anchor("notes.txt", "", "module", line_start=2), "notes.txt") == source


def test_replace_insert_delete_and_append_through_the_text_backend() -> None:
    source = "fn main() {\n    let value = 1;\n}\n"
    line = _anchor("main.rs", "let value")
    module = _anchor("main.rs", "", "module")

    replaced = EDITOR.apply(source, _edit(line, text="    let value = 2;"), "main.rs")
    inserted_before = EDITOR.apply(source, _edit(line, "insert_before", "// note"), "main.rs")
    inserted_after = EDITOR.apply(source, _edit(line, "insert_after", "// note"), "main.rs")
    deleted = EDITOR.apply(source, _edit(line, "delete", ""), "main.rs")
    appended = EDITOR.apply(source, _edit(module, "append_module", "fn extra() {}"), "main.rs")

    assert replaced == "fn main() {\n    let value = 2;\n}\n"
    assert inserted_before == "fn main() {\n    // note\n    let value = 1;\n}\n"
    assert inserted_after == "fn main() {\n    let value = 1;\n    // note\n}\n"
    assert deleted == "fn main() {\n}\n"
    assert appended == source + "fn extra() {}\n"


def test_invalid_payloads_are_refused_before_splicing() -> None:
    cases = [
        _edit(_anchor("main.rs", "let value"), "delete", "x"),
        _edit(_anchor("main.rs", "let value"), "replace", ""),
        _edit(_anchor("main.rs", "let value", "class"), "replace", "x"),
        _edit(_anchor("main.rs", "let value"), "rename", "x"),
        _edit(_anchor("main.rs", "let value", occurrence=-1), "replace", "x"),
        _edit(_anchor("main.rs", "let value", line_start=0), "replace", "x"),
        _edit(_anchor("main.rs", "let value", line_start=5, line_end=2), "replace", "x"),
        _edit(_anchor("main.rs", "name", "module"), "replace", "x"),
        _edit(_anchor("main.rs", "let value"), "append_module", "x"),
        _edit(_anchor("main.rs", "", "function"), "replace", "x"),
    ]

    for edit in cases:
        with pytest.raises(EditError) as caught:
            EDITOR.apply("fn main() {}\n", edit, "main.rs")
        assert caught.value.code == INVALID_EDIT


def test_invalid_json_is_refused_with_a_position() -> None:
    anchor = _anchor("config.json", "", "module")

    with pytest.raises(EditError) as caught:
        EDITOR.apply('{"name": "orchid"}\n', _edit(anchor, text='{"name": }\n'), "config.json")

    assert caught.value.code == INVALID_EDIT
    assert caught.value.line == 1
    assert caught.value.column is not None
    assert "as JSON" in caught.value.detail


def test_valid_json_edits_are_accepted() -> None:
    anchor = _anchor("config.json", "", "module")

    result = EDITOR.apply(
        '{"name": "orchid"}\n',
        _edit(anchor, text='{"name": "coding"}\n'),
        "config.json",
    )

    assert result == '{"name": "coding"}\n'


def test_invalid_yaml_is_refused_with_a_position() -> None:
    anchor = _anchor("config.yaml", "", "module")

    with pytest.raises(EditError) as caught:
        EDITOR.apply("name: orchid\nitems:\n  - one\n", _edit(anchor, text="name: [orchid\n"), "config.yaml")

    assert caught.value.code == INVALID_EDIT
    assert caught.value.line is not None
    assert caught.value.column is not None
    assert "as YAML" in caught.value.detail


def test_valid_yaml_edits_are_accepted() -> None:
    anchor = _anchor("config.yml", "", "module")

    result = EDITOR.apply(
        "name: orchid\nitems:\n  - one\n",
        _edit(anchor, text="name: coding\nitems:\n  - one\n"),
        "config.yml",
    )

    assert result == "name: coding\nitems:\n  - one\n"


def test_an_unclosed_brace_is_refused() -> None:
    anchor = _anchor("main.rs", "", "module")

    with pytest.raises(EditError) as caught:
        EDITOR.apply("fn main() {}\n", _edit(anchor, text="fn main() {\n"), "main.rs")

    assert caught.value.code == INVALID_EDIT
    assert "unclosed brace" in caught.value.detail


def test_a_stray_closing_brace_is_refused() -> None:
    anchor = _anchor("main.rs", "", "module")

    with pytest.raises(EditError) as caught:
        EDITOR.apply("fn main() {}\n", _edit(anchor, text="}\n"), "main.rs")

    assert caught.value.code == INVALID_EDIT
    assert "unbalanced closing brace" in caught.value.detail


def test_braces_in_strings_and_comments_do_not_count() -> None:
    source = 'fn main() {\n    let open = "{";\n    // }\n    let nested = r#"{"#;\n}\n'

    EDITOR.validate(source, "main.rs")


def test_escaped_braces_in_a_regex_literal_do_not_count() -> None:
    source = "const pattern = /\\{/;\nfunction match(value: string) {\n  return pattern.test(value);\n}\n"

    EDITOR.validate(source, "app.ts")


def test_rust_raw_strings_with_inner_quotes_are_skipped() -> None:
    source = 'fn main() {\n    let text = r#"a "b" c" d"#;\n}\n'

    EDITOR.validate(source, "main.rs")


def test_an_unterminated_block_comment_is_a_trailing_structure_error() -> None:
    with pytest.raises(EditError) as caught:
        EDITOR.validate("fn main() {\n/* note\n}\n", "main.rs")

    assert caught.value.code == INVALID_EDIT
    assert "block comment starting at line 2 is not closed" in caught.value.detail


def test_a_dedent_to_a_level_that_was_never_opened_is_refused() -> None:
    anchor = _anchor("mod.pyi", "", "module")

    with pytest.raises(EditError) as caught:
        EDITOR.apply("def f():\n    return 1\n", _edit(anchor, text="def f():\n    return 1\n  return 2\n"), "mod.pyi")

    assert caught.value.code == INVALID_EDIT
    assert caught.value.line == 3
    assert "dedents to a level" in caught.value.detail


def test_mixed_tabs_and_spaces_in_one_indent_are_refused() -> None:
    with pytest.raises(EditError) as caught:
        EDITOR.validate("def f():\n \treturn 1\n", "mod.pyi")

    assert caught.value.code == INVALID_EDIT
    assert caught.value.line == 2
    assert "mixes tabs and spaces" in caught.value.detail


def test_continuation_lines_and_triple_quoted_strings_are_not_indentation_blocks() -> None:
    source = (
        "def f():\n"
        '    """doc\n'
        "  odd indentation inside the string\n"
        '    """\n'
        "    return call(\n"
        "        one,\n"
        "      two,\n"
        "    )\n"
    )

    EDITOR.validate(source, "mod.pyi")


def test_an_unclosed_triple_quoted_string_is_refused() -> None:
    with pytest.raises(EditError) as caught:
        EDITOR.validate('def f():\n    """doc\n    return 1\n', "mod.pyi")

    assert caught.value.code == INVALID_EDIT
    assert "triple-quoted string is not closed" in caught.value.detail


def test_a_nul_in_the_source_is_refused_as_binary() -> None:
    anchor = _anchor("main.rs", "", "module")

    with pytest.raises(EditError) as caught:
        EDITOR.apply("fn main() {}\x00", _edit(anchor, text="fn main() { }\n"), "main.rs")

    assert caught.value.code == UNSUPPORTED_FILE_TYPE
    assert "binary" in caught.value.detail


def test_decode_source_refuses_a_nul_byte() -> None:
    with pytest.raises(EditError) as caught:
        decode_source(b"plain\x00text", "blob.rs")

    assert caught.value.code == UNSUPPORTED_FILE_TYPE


def test_decode_source_refuses_invalid_utf8() -> None:
    with pytest.raises(EditError) as caught:
        decode_source(b"caf\xe9\n", "notes.txt")

    assert caught.value.code == UNSUPPORTED_ENCODING
    assert "not valid UTF-8" in caught.value.detail


def test_decode_source_accepts_non_ascii_utf8() -> None:
    assert decode_source("café\n".encode(), "notes.txt") == "café\n"


def test_read_source_refuses_a_binary_prefix_before_reading_the_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Probe:
        def __init__(self, data: bytes) -> None:
            self._data = data
            self._position = 0
            self.calls: list[int] = []

        def read(self, size: int = -1) -> bytes:
            self.calls.append(size)
            end = len(self._data) if size < 0 else self._position + size
            chunk = self._data[self._position : end]
            self._position += len(chunk)
            return chunk

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    probe = _Probe(b"\x00rest")
    monkeypatch.setattr(builtins, "open", lambda *_args, **_kwargs: probe)

    with pytest.raises(EditError) as caught:
        read_source(tmp_path / "blob.bin", probe_bytes=4)

    assert caught.value.code == UNSUPPORTED_FILE_TYPE
    assert probe.calls == [4]


def test_read_source_decodes_a_utf8_file(tmp_path: Path) -> None:
    path = tmp_path / "notes.txt"
    path.write_text("café\n", encoding="utf-8")

    assert read_source(path) == "café\n"


def test_read_source_refuses_an_unsupported_encoding(tmp_path: Path) -> None:
    path = tmp_path / "notes.txt"
    path.write_bytes(b"caf\xe9\n")

    with pytest.raises(EditError) as caught:
        read_source(path)

    assert caught.value.code == UNSUPPORTED_ENCODING


def test_a_rust_file_edits_through_the_text_backend_and_reports_text(tmp_path: Path) -> None:
    source = "fn main() {\n    let value = 1;\n}\n"
    path = tmp_path / "main.rs"
    path.write_text(source, encoding="utf-8")
    anchor = SymbolAnchor(
        "main.rs",
        "let value",
        "function",
        content_hash=sha256_text("    let value = 1;\n"),
    )

    result = EditApplier(tmp_path, backend_selector=backend_for).apply(
        SymbolEdit(anchor, "replace", "    let value = 2;")
    )

    assert result.ok is True, result.error_detail
    assert result.resolved_by == "text"
    assert result.before_sha == sha256_bytes(source.encode("utf-8"))
    assert path.read_text(encoding="utf-8") == "fn main() {\n    let value = 2;\n}\n"


def test_a_stale_hash_is_refused_through_the_text_backend(tmp_path: Path) -> None:
    source = "fn main() {}\n"
    path = tmp_path / "main.rs"
    path.write_text(source, encoding="utf-8")
    anchor = SymbolAnchor("main.rs", "", "module", content_hash="0" * 64)

    result = EditApplier(tmp_path, backend_selector=backend_for).apply(SymbolEdit(anchor, "replace", "fn main() { }\n"))

    assert result.ok is False
    assert result.error_code == STALE_ANCHOR
    assert result.resolved_by == "text"
    assert path.read_text(encoding="utf-8") == source


def test_the_applier_refuses_a_binary_file_through_the_registry(tmp_path: Path) -> None:
    raw = b"fn main() {}\n\x00"
    path = tmp_path / "main.rs"
    path.write_bytes(raw)
    anchor = SymbolAnchor("main.rs", "", "module")

    result = EditApplier(tmp_path, backend_selector=backend_for).apply(SymbolEdit(anchor, "replace", "fn main() { }\n"))

    assert result.ok is False
    assert result.error_code == UNSUPPORTED_FILE_TYPE
    assert path.read_bytes() == raw
