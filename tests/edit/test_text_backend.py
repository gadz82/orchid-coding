"""Text backend tests: verbatim splices, selectors, invariants and binary refusal."""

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
    backend_selector,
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


def test_a_single_line_replacement_keeps_the_emitted_indentation() -> None:
    source = "fn main() {\n    run();\n}\n"
    anchor = _anchor("main.rs", "run()")

    result = EDITOR.apply(source, _edit(anchor, text="run();\n"), "main.rs")

    assert result == "fn main() {\nrun();\n}\n"


def test_a_multi_line_range_crossing_a_dedent_does_not_move_the_siblings() -> None:
    source = "root:\n  first: 1\nsibling:\n  value: 2\n"
    anchor = _anchor("config.yaml", kind="function", line_start=2, line_end=3)
    current = _anchor_text(source, anchor, "config.yaml")

    result = EDITOR.apply(source, _edit(anchor, text=current + "  # note\n"), "config.yaml")

    assert result == "root:\n  first: 1\nsibling:\n  # note\n  value: 2\n"


def test_yaml_structure_is_preserved_by_a_verbatim_insert() -> None:
    source = "root:\n  items:\n    - one\n"
    anchor = _anchor("config.yml", "    - one")

    result = EDITOR.apply(source, _edit(anchor, "insert_after", "    - two\n"), "config.yml")

    assert result == "root:\n  items:\n    - one\n    - two\n"


@pytest.mark.parametrize(
    ("file", "source", "symbol", "payload", "expected"),
    [
        ("notes.txt", "Title\n\nBody\n", "Body", "New body\n", "Title\n\nNew body\n"),
        ("README.md", "# Title\n\nOld\n", "Old", "New\n", "# Title\n\nNew\n"),
    ],
)
def test_plain_text_and_markdown_replace_verbatim(
    file: str, source: str, symbol: str, payload: str, expected: str
) -> None:
    assert EDITOR.apply(source, _edit(_anchor(file, symbol), text=payload), file) == expected


def test_insert_and_append_are_verbatim() -> None:
    source = "fn main() {\n    run();\n}\n"
    line = _anchor("main.rs", "run()")
    module = _anchor("main.rs", "", "module")

    inserted_before = EDITOR.apply(source, _edit(line, "insert_before", "// note\n"), "main.rs")
    inserted_after = EDITOR.apply(source, _edit(line, "insert_after", "// note\n"), "main.rs")
    appended = EDITOR.apply(source, _edit(module, "append_module", "fn extra() {}\n"), "main.rs")

    assert inserted_before == "fn main() {\n// note\n    run();\n}\n"
    assert inserted_after == "fn main() {\n    run();\n// note\n}\n"
    assert appended == source + "fn extra() {}\n"


def test_delete_removes_exactly_the_anchored_range() -> None:
    source = "alpha\n\nbeta\n"

    result = EDITOR.apply(source, _edit(_anchor("notes.txt", "alpha"), "delete", ""), "notes.txt")

    assert result == "\nbeta\n"


def test_an_empty_file_accepts_a_module_append() -> None:
    module = _anchor("notes.txt", "", "module")

    assert EDITOR.apply("", _edit(module, "append_module", "first\n"), "notes.txt") == "first\n"


def test_mixed_line_endings_survive_delete_insert_append_and_replace() -> None:
    source = "a\r\nb\nc\r\n"
    line = _anchor("notes.txt", kind="function", line_start=2, line_end=2)
    module = _anchor("notes.txt", "", "module")

    deleted = EDITOR.apply(source, _edit(line, "delete", ""), "notes.txt")
    inserted_before = EDITOR.apply(source, _edit(line, "insert_before", "x\r\n"), "notes.txt")
    inserted_after = EDITOR.apply(source, _edit(line, "insert_after", "x\n"), "notes.txt")
    appended = EDITOR.apply(source, _edit(module, "append_module", "d\r\n"), "notes.txt")
    replaced = EDITOR.apply(source, _edit(line, text="x\r\n"), "notes.txt")

    assert deleted == "a\r\nc\r\n"
    assert inserted_before == "a\r\nx\r\nb\nc\r\n"
    assert inserted_after == "a\r\nb\nx\nc\r\n"
    assert appended == "a\r\nb\nc\r\nd\r\n"
    assert replaced == "a\r\nx\r\nc\r\n"


def test_an_explicit_range_wins_over_the_literal_selector() -> None:
    source = "alpha\nbeta\nalpha\n"

    assert _anchor_text(source, _anchor("notes.txt", "alpha", line_start=3), "notes.txt") == "alpha\n"
    assert _anchor_text(source, _anchor("notes.txt", "alpha", line_end=2), "notes.txt") == "beta\n"


def test_a_range_beyond_the_file_is_an_anchor_failure() -> None:
    with pytest.raises(EditError) as caught:
        _anchor_text("alpha\n", _anchor("notes.txt", "alpha", line_start=2), "notes.txt")

    assert caught.value.code == ANCHOR_NOT_FOUND
    assert "outside" in caught.value.detail


def test_a_repeated_selector_requires_an_explicit_range() -> None:
    source = "alpha\nbeta\nalpha\n"

    for occurrence in (0, 1, 2):
        with pytest.raises(EditError) as caught:
            _anchor_text(source, _anchor("notes.txt", "alpha", occurrence=occurrence), "notes.txt")

        assert caught.value.code == ANCHOR_NOT_FOUND
        assert "pass line_start/line_end" in caught.value.detail


def test_an_identical_line_inserted_before_occurrence_two_is_refused() -> None:
    original = "alpha\nbeta\nalpha\n"
    shifted = "alpha\n" + original
    anchor = SymbolAnchor("notes.txt", "alpha", "function", occurrence=2, content_hash=sha256_text("alpha\n"))

    with pytest.raises(EditError) as caught:
        _anchor_text(shifted, anchor, "notes.txt")

    assert caught.value.code == ANCHOR_NOT_FOUND
    assert "line_start/line_end" in caught.value.detail


def test_a_unique_selector_accepts_occurrence_zero_or_one() -> None:
    source = "alpha\nbeta\n"

    assert _anchor_text(source, _anchor("notes.txt", "alpha"), "notes.txt") == "alpha\n"
    assert _anchor_text(source, _anchor("notes.txt", "alpha", occurrence=1), "notes.txt") == "alpha\n"

    with pytest.raises(EditError) as caught:
        _anchor_text(source, _anchor("notes.txt", "alpha", occurrence=2), "notes.txt")

    assert caught.value.code == ANCHOR_NOT_FOUND
    assert "out of range" in caught.value.detail


def test_a_missing_literal_selector_is_an_anchor_failure() -> None:
    with pytest.raises(EditError) as caught:
        _anchor_text("alpha\n", _anchor("notes.txt", "missing"), "notes.txt")

    assert caught.value.code == ANCHOR_NOT_FOUND
    assert "does not occur" in caught.value.detail


def test_a_module_anchor_covers_the_whole_file_and_ignores_line_hints() -> None:
    source = "alpha\nbeta\n"

    assert _anchor_text(source, _anchor("notes.txt", "", "module", line_start=2), "notes.txt") == source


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


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity"])
def test_non_finite_json_numbers_are_refused(literal: str) -> None:
    with pytest.raises(EditError) as caught:
        EDITOR.validate(f'{{"value": {literal}}}', "config.json")

    assert caught.value.code == INVALID_EDIT
    assert literal in caught.value.detail
    assert "not valid JSON" in caught.value.detail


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


def test_yaml_multi_documents_and_custom_tags_are_accepted() -> None:
    source = "---\nname: one\n---\nvalue: !Custom\n  nested: true\n"

    EDITOR.validate(source, "config.yaml")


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


def test_rust_raw_strings_with_inner_quotes_are_skipped() -> None:
    source = 'fn main() {\n    let text = r#"a "b" c" d"#;\n}\n'

    EDITOR.validate(source, "main.rs")


def test_rust_nested_block_comments_are_skipped() -> None:
    source = "fn main() {\n    /* outer /* inner */ still } */\n}\n"

    EDITOR.validate(source, "main.rs")


def test_kotlin_nested_block_comments_are_skipped() -> None:
    source = "fun main() {\n    /* outer /* inner */ still } */\n}\n"

    EDITOR.validate(source, "main.kt")


def test_an_unclosed_nested_block_comment_is_refused() -> None:
    with pytest.raises(EditError) as caught:
        EDITOR.validate("fn main() {\n/* outer /* inner */\n}\n", "main.rs")

    assert caught.value.code == INVALID_EDIT
    assert "block comment starting at line 2 is not closed" in caught.value.detail


def test_cxx_raw_strings_are_skipped() -> None:
    source = 'int main() {\n    const char* s = R"tag({"a": "}"})tag";\n}\n'

    EDITOR.validate(source, "main.cpp")


def test_cxx_header_raw_strings_are_skipped() -> None:
    source = 'inline const char* s = R"tag({"a": "}"})tag";\n'

    EDITOR.validate(source, "header.h")


def test_objective_cpp_raw_strings_are_skipped() -> None:
    source = 'const char* s = R"({ nested })";\n'

    EDITOR.validate(source, "main.mm")


def test_dart_nested_block_comments_are_skipped() -> None:
    source = "void main() {\n    /* outer /* inner */ still } */\n}\n"

    EDITOR.validate(source, "main.dart")


def test_an_unclosed_cxx_raw_string_is_refused() -> None:
    with pytest.raises(EditError) as caught:
        EDITOR.validate('const char* s = R"tag(abc";\n', "main.cpp")

    assert caught.value.code == INVALID_EDIT
    assert "C++ raw string" in caught.value.detail


def test_escaped_braces_in_a_regex_literal_do_not_count() -> None:
    source = "const pattern = /\\{/;\nfunction match(value: string) {\n  return pattern.test(value);\n}\n"

    EDITOR.validate(source, "app.ts")


@pytest.mark.parametrize(
    "expression",
    [
        "total / count",
        "(total) / count",
        "values[0] / count",
        "{value: 1}.value / count",
        "i++ / 2",
        "i-- / 2",
        "a! / 2",
        "obj.return / 2",
    ],
)
def test_division_after_an_operand_is_not_mistaken_for_a_regex(expression: str) -> None:
    source = f"const ratio = {expression}, pattern = /{{/;\n"

    EDITOR.validate(source, "app.ts")


def test_a_division_assignment_is_not_a_regex() -> None:
    source = "let scale = 2;\nscale /= 2;\nconst pattern = /{/;\n"

    EDITOR.validate(source, "app.ts")


def test_a_less_than_comparison_before_a_regex_is_not_a_jsx_closing_tag() -> None:
    source = "const ok = a < /{/;\n"

    EDITOR.validate(source, "app.js")


def test_a_jsx_self_closing_tag_is_not_a_regex() -> None:
    source = 'const el = <img src="x" />;\nfunction f() { return el; }\n'

    EDITOR.validate(source, "app.tsx")


def test_a_jsx_apostrophe_does_not_open_a_string() -> None:
    source = "const el = <p>Don't panic</p>;\nfunction f() { return el; }\n"

    EDITOR.validate(source, "app.tsx")


def test_a_jsx_attribute_string_and_text_apostrophe_both_scan() -> None:
    source = "const el = <div title='{'>It's fine</div>;\n"

    EDITOR.validate(source, "app.jsx")


def test_a_normal_single_quoted_javascript_string_still_scans() -> None:
    source = "const name = '{';\nfunction f() { return name; }\n"

    EDITOR.validate(source, "app.js")


def test_a_regex_after_return_starts_an_expression() -> None:
    source = 'function f() {\n  return /{/.test("{");\n}\n'

    EDITOR.validate(source, "app.ts")


@pytest.mark.parametrize("file", ["app.js", "app.jsx", "app.ts", "app.tsx"])
def test_nested_jsx_in_an_expression_scans(file: str) -> None:
    source = "const el = <div>{flag && <p>text</p>}</div>;\n"

    EDITOR.validate(source, file)


def test_jsx_expression_with_a_block_body_scans() -> None:
    source = "const el = <div>{items.map((item) => { return <A key={item} />; })}</div>;\n"

    EDITOR.validate(source, "app.tsx")


def test_jsx_inside_a_template_expression_scans() -> None:
    source = "const el = <div>{`${cond ? <A /> : <B />}`}</div>;\n"

    EDITOR.validate(source, "app.tsx")


@pytest.mark.parametrize("file", ["app.js", "app.jsx", "app.ts", "app.tsx"])
def test_jsx_in_an_attribute_expression_scans(file: str) -> None:
    source = "const el = <Foo bar={<A>text</A>} />;\n"

    EDITOR.validate(source, file)


def test_regex_literals_may_contain_slash_operators_and_braces() -> None:
    source = "const close = />}/;\nconst assign = /=\\s*{/;\n"

    EDITOR.validate(source, "app.ts")


def test_a_regex_after_a_division_operator_starts_an_expression() -> None:
    source = "const value = total / /{/.source;\n"

    EDITOR.validate(source, "app.ts")


def test_jsx_text_quotes_comments_urls_and_apostrophes_are_data() -> None:
    source = (
        "const el = (\n"
        "  <div>\n"
        "    'Tis the '90s, said \"hi\" at https://example.com/a//b // not a comment\n"
        "    {value} After an expression it's fine > really\n"
        "  </div>\n"
        ");\n"
    )

    EDITOR.validate(source, "app.jsx")


def test_jsx_fragments_and_self_closing_children_scan() -> None:
    source = "const el = <><A /><B />{condition && <C>text</C>}</>;\n"

    EDITOR.validate(source, "app.jsx")


def test_jsx_text_after_a_closing_tag_is_data() -> None:
    source = "const el = <p>'Tis the '90s</p>;\n"

    EDITOR.validate(source, "app.js")


def test_jsx_text_after_a_nested_tag_is_data() -> None:
    source = "const el = <div><span>tag</span>It's fine</div>;\n"

    EDITOR.validate(source, "app.jsx")


def test_typescript_generics_and_type_assertions_are_not_jsx() -> None:
    source = (
        "const identity = <T,>(value: T): T => value;\n"
        "const constrained = <T extends object>(value: T): T => value;\n"
        "const asserted = <number>value / 2;\n"
    )

    EDITOR.validate(source, "app.ts")


def test_typescript_generic_arrow_in_tsx_falls_back_to_code() -> None:
    source = "const identity = <T,>(value: T): T => value;\n"

    EDITOR.validate(source, "app.tsx")


def test_typescript_generics_followed_by_regexes_are_not_jsx() -> None:
    source = "const identity = <T,>(value: T): T => value, pattern = /{/;\n"

    EDITOR.validate(source, "app.ts")


def test_a_tight_less_than_comparison_before_a_regex() -> None:
    source = "const ok = a<b>/{/;\n"

    EDITOR.validate(source, "app.ts")


def test_a_tight_comparison_chain_before_a_regex() -> None:
    source = "const ok = a<b && c>d, pattern = /{/;\n"

    EDITOR.validate(source, "app.ts")


def test_template_literals_with_nested_expressions_and_braces_scan() -> None:
    source = "const text = `outer ${`inner ${value + 1}`} and { braces }`;\n"

    EDITOR.validate(source, "app.ts")


def test_regex_inside_a_jsx_expression_is_not_a_jsx_tag() -> None:
    source = "const el = <div>{/<p>/.test(value) ? `a` : `b`}</div>;\n"

    EDITOR.validate(source, "app.tsx")


def test_brackets_in_code_expressions_are_counted() -> None:
    source = (
        "const value = (items[0] + {a: 1}.a);\nconst element = <div>{items.map((item) => <A key={item} />)}</div>;\n"
    )

    EDITOR.validate(source, "app.tsx")


def test_an_unbalanced_code_bracket_is_refused() -> None:
    with pytest.raises(EditError) as caught:
        EDITOR.validate("const value = (1 + 2;\n", "app.ts")

    assert caught.value.code == INVALID_EDIT
    assert "unclosed '('" in caught.value.detail


def test_brackets_in_strings_comments_regexes_and_jsx_text_are_skipped() -> None:
    source = 'const a = "([{";\nconst b = /[(){}[\\]]/;\n// )]}\n/* ]} */\nconst el = <p>( [ text ] ) {value}</p>;\n'

    EDITOR.validate(source, "app.tsx")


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


def test_separate_tab_and_space_blocks_are_allowed() -> None:
    source = "def one():\n\treturn 1\n\ndef two():\n    return 2\n"

    EDITOR.validate(source, "mod.pyx")


def test_unexpected_module_indentation_is_refused() -> None:
    with pytest.raises(EditError) as caught:
        EDITOR.validate("    x = 1\n", "mod.pxd")

    assert caught.value.code == INVALID_EDIT
    assert caught.value.line == 1
    assert "unexpected indentation" in caught.value.detail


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


def test_a_surrogate_in_the_emitted_text_is_refused() -> None:
    anchor = _anchor("notes.txt", "", "module")

    with pytest.raises(EditError) as caught:
        EDITOR.apply("ok\n", _edit(anchor, text="bad \ud800\n"), "notes.txt")

    assert caught.value.code == INVALID_EDIT
    assert "UTF-8" in caught.value.detail


def test_a_surrogate_in_the_source_is_refused_by_validate() -> None:
    with pytest.raises(EditError) as caught:
        EDITOR.validate("bad \ud800", "notes.txt")

    assert caught.value.code == INVALID_EDIT
    assert "UTF-8" in caught.value.detail


def test_a_surrogate_never_escapes_the_applier(tmp_path: Path) -> None:
    source = "ok\n"
    target = tmp_path / "notes.txt"
    target.write_text(source, encoding="utf-8")

    result = EditApplier(tmp_path, backend_selector=backend_selector(tmp_path)).apply(
        SymbolEdit(SymbolAnchor("notes.txt", "", "module"), "replace", "bad \ud800\n")
    )

    assert result.ok is False
    assert result.error_code == INVALID_EDIT
    assert "UTF-8" in result.error_detail
    assert target.read_text(encoding="utf-8") == source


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
        SymbolEdit(anchor, "replace", "    let value = 2;\n")
    )

    assert result.ok is True, result.error_detail
    assert result.resolved_by == "text"
    assert result.before_sha == sha256_bytes(source.encode("utf-8"))
    assert path.read_text(encoding="utf-8") == "fn main() {\n    let value = 2;\n}\n"


def test_a_stale_hash_is_refused_through_the_text_backend(tmp_path: Path) -> None:
    source = "fn main() {}\n"
    path = tmp_path / "main.custom"
    path.write_text(source, encoding="utf-8")
    anchor = SymbolAnchor("main.custom", "", "module", content_hash="0" * 64)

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


def test_a_backend_apply_failure_becomes_an_invalid_edit(tmp_path: Path) -> None:
    source = "alpha\n"
    path = tmp_path / "notes.txt"
    path.write_text(source, encoding="utf-8")
    backend = _FailingBackend(apply_error=RuntimeError("apply exploded"))

    result = EditApplier(tmp_path, backend=backend).apply(
        SymbolEdit(SymbolAnchor("notes.txt", "alpha", "function"), "replace", "beta\n")
    )

    assert result.ok is False
    assert result.error_code == INVALID_EDIT
    assert "apply exploded" in result.error_detail
    assert path.read_text(encoding="utf-8") == source


def test_a_backend_validation_failure_becomes_an_invalid_edit(tmp_path: Path) -> None:
    source = "alpha\n"
    path = tmp_path / "notes.txt"
    path.write_text(source, encoding="utf-8")
    backend = _FailingBackend(validate_error=RuntimeError("validate exploded"))

    result = EditApplier(tmp_path, backend=backend).apply(
        SymbolEdit(SymbolAnchor("notes.txt", "alpha", "function"), "replace", "beta\n")
    )

    assert result.ok is False
    assert result.error_code == INVALID_EDIT
    assert "validate exploded" in result.error_detail
    assert path.read_text(encoding="utf-8") == source
    assert [candidate for candidate in tmp_path.rglob("*.tmp")] == []


class _FailingBackend:
    name = "text"

    def __init__(self, *, apply_error: Exception | None = None, validate_error: Exception | None = None) -> None:
        self._inner = TextEditor()
        self._apply_error = apply_error
        self._validate_error = validate_error

    def anchor_text(self, source: str, edit: SymbolEdit, file: str = "<memory>") -> str:
        return self._inner.anchor_text(source, edit, file)

    def apply(self, source: str, edit: SymbolEdit, file: str = "<memory>") -> str:
        if self._apply_error is not None:
            raise self._apply_error
        return self._inner.apply(source, edit, file)

    def validate(self, source: str, file: str = "<memory>") -> None:
        if self._validate_error is not None:
            raise self._validate_error
        self._inner.validate(source, file)
