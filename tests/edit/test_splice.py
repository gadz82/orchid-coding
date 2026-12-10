"""Line arithmetic, re-indentation and trailing-newline tests for the splicer."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from orchid_coding.edit import INVALID_EDIT
from orchid_coding.edit.ir import EditError, SymbolAnchor, SymbolEdit
from orchid_coding.edit.splice import Span, character_column, reindent, splice, split_lines

PACKAGE_ROOT = Path(__file__).resolve().parents[2] / "src" / "orchid_coding"
ANCHOR = SymbolAnchor("mod.py", "f", "function")


def _edit(op: str, text: str = "") -> SymbolEdit:
    return SymbolEdit(anchor=ANCHOR, op=op, new_text=text)  # type: ignore[arg-type]


def _span(start: int, end: int, indent: str = "") -> Span:
    return Span(start_line=start, end_line=end, indent=indent)


def test_character_column_converts_utf8_bytes_to_characters() -> None:
    assert character_column("    def f():", 4) == 4
    assert character_column("é = 1", 2) == 1
    assert character_column("é = 1", 3) == 2
    assert character_column("abc", 0) == 0
    assert character_column("abc", 99) == 3


def test_character_column_inside_a_multibyte_character_stays_on_a_boundary() -> None:
    assert character_column("é = 1", 1) == 0


def test_split_lines_matches_ast_line_numbers() -> None:
    assert split_lines("") == []
    assert split_lines("a\nb\n") == ["a\n", "b\n"]
    assert split_lines("a\nb") == ["a\n", "b"]
    assert split_lines("a\r\nb\r\n") == ["a\r\n", "b\r\n"]
    assert split_lines("a\rb\r") == ["a\r", "b\r"]
    assert split_lines("a\n\n") == ["a\n", "\n"]


def test_reindent_moves_column_zero_text_into_nested_scope() -> None:
    assert reindent("def f():\n    return 1", "    ") == "    def f():\n        return 1"


def test_reindent_does_not_double_an_already_indented_payload() -> None:
    payload = "    def f():\n        return 1"

    assert reindent(payload, "    ") == payload


def test_reindent_strips_the_first_line_but_keeps_blank_lines_blank() -> None:
    assert reindent("    def f():\n\n        return 1", "    ") == "    def f():\n\n        return 1"
    assert reindent("    pass", "") == "pass"


def test_reindent_uses_the_anchor_prefix_verbatim() -> None:
    assert reindent("def f():\n    return 1", "\t") == "\tdef f():\n\t    return 1"


def test_reindent_handles_a_leading_blank_line() -> None:
    assert reindent("\ndef f():\n    return 1", "    ") == "\n    def f():\n        return 1"


def test_replace_keeps_the_following_blank_line_and_statement() -> None:
    source = "def f():\n    return 1\n\nx = 2\n"

    result = splice(source, _edit("replace", "def f():\n    return 2"), _span(1, 2))

    assert result == "def f():\n    return 2\n\nx = 2\n"


def test_replace_one_line_definition_at_eof_without_newline() -> None:
    source = "def f(): return 1"

    result = splice(source, _edit("replace", "def f():\n    return 2"), _span(1, 1))

    assert result == "def f():\n    return 2"


def test_replace_one_line_definition_followed_by_code_gets_a_terminator() -> None:
    source = "def f(): return 1\nx = 2\n"

    result = splice(source, _edit("replace", "def f():\n    return 2"), _span(1, 1))

    assert result == "def f():\n    return 2\nx = 2\n"


def test_replace_covers_the_decorator_span() -> None:
    source = "@dec\ndef f():\n    return 1\n"

    result = splice(source, _edit("replace", "@dec\ndef f():\n    return 2"), _span(1, 3))

    assert result == "@dec\ndef f():\n    return 2\n"


def test_replace_preserves_crlf_line_endings() -> None:
    source = "def f():\r\n    return 1\r\n\r\nx = 2\r\n"

    result = splice(source, _edit("replace", "def f():\n    return 2"), _span(1, 2))

    assert result == "def f():\r\n    return 2\r\n\r\nx = 2\r\n"


def test_replace_preserves_lone_cr_line_endings() -> None:
    source = "def f():\r    return 1\r\rx = 2\r"

    result = splice(source, _edit("replace", "def f():\n    return 2"), _span(1, 2))

    assert result == "def f():\r    return 2\r\rx = 2\r"


def test_cr_only_eof_boundaries_keep_the_terminator() -> None:
    assert splice("x = 1\r", _edit("replace", "x = 2"), _span(1, 1)) == "x = 2\r"
    assert splice("x = 1\r", _edit("insert_after", "# note"), _span(1, 1)) == "x = 1\r# note\r"
    assert splice("x = 1\r", _edit("append_module", "y = 2"), _span(1, 0)) == "x = 1\ry = 2\r"


def test_replace_refuses_a_span_with_mixed_line_endings() -> None:
    source = "def f():\r\n    return 1\n\nx = 2\n"

    with pytest.raises(EditError) as caught:
        splice(source, _edit("replace", "def f():\n    return 2"), _span(1, 2))

    assert caught.value.code == INVALID_EDIT
    assert "mixes line endings" in caught.value.detail


def test_replace_reindents_a_nested_definition() -> None:
    source = "class C:\n    def m(self):\n        return 1\n"

    result = splice(source, _edit("replace", "def m(self):\n    return 2"), _span(2, 3, "    "))

    assert result == "class C:\n    def m(self):\n        return 2\n"


def test_replace_with_the_anchor_text_is_byte_identical() -> None:
    source = "class C:\n    def m(self):\n        return 1\n"
    span = _span(2, 3, "    ")
    anchor_text = "".join(split_lines(source)[1:3])

    assert splice(source, _edit("replace", anchor_text), span) == source


def test_replace_keeps_an_intentionally_trailing_blank_line() -> None:
    source = "x = 1\ny = 2\n"

    result = splice(source, _edit("replace", "a = 1\n\n"), _span(1, 1))

    assert result == "a = 1\n\ny = 2\n"


def test_delete_removes_the_span_and_at_most_one_trailing_blank_line() -> None:
    source = "def f():\n    return 1\n\ndef g():\n    return 2\n"

    assert splice(source, _edit("delete"), _span(1, 2)) == "def g():\n    return 2\n"


def test_delete_leaves_a_second_blank_line_in_place() -> None:
    source = "def f():\n    return 1\n\n\ndef g():\n    return 2\n"

    assert splice(source, _edit("delete"), _span(1, 2)) == "\ndef g():\n    return 2\n"


def test_delete_at_eof_keeps_the_previous_terminator() -> None:
    source = "x = 1\ndef f():\n    return 1"

    assert splice(source, _edit("delete"), _span(2, 3)) == "x = 1\n"


def test_delete_module_and_empty_module() -> None:
    assert splice("x = 1\n", _edit("delete"), _span(1, 1)) == ""
    assert splice("", _edit("delete"), _span(1, 0)) == ""


def test_insert_before_at_the_first_line_and_in_the_middle() -> None:
    source = "x = 1\ndef f():\n    return 1\n"

    assert splice(source, _edit("insert_before", "# first"), _span(1, 1)) == "# first\nx = 1\ndef f():\n    return 1\n"
    assert (
        splice(source, _edit("insert_before", "# middle"), _span(2, 2)) == "x = 1\n# middle\ndef f():\n    return 1\n"
    )


def test_insert_before_uses_the_anchor_indent() -> None:
    source = "class C:\n    def m(self):\n        return 1\n"

    result = splice(source, _edit("insert_before", "# note"), _span(2, 2, "    "))

    assert result == "class C:\n    # note\n    def m(self):\n        return 1\n"


def test_insert_after_in_the_middle_at_eof_and_without_a_final_newline() -> None:
    source = "def f():\n    return 1\n\ndef g():\n    return 2\n"

    assert (
        splice(source, _edit("insert_after", "# note"), _span(2, 2))
        == "def f():\n    return 1\n# note\n\ndef g():\n    return 2\n"
    )
    assert splice("x = 1\n", _edit("insert_after", "# note"), _span(1, 1)) == "x = 1\n# note\n"
    assert splice("x = 1", _edit("insert_after", "# note"), _span(1, 1)) == "x = 1\n# note"
    assert splice("x = 1", _edit("insert_after", "# note\n"), _span(1, 1)) == "x = 1\n# note\n"


def test_insert_on_an_empty_module() -> None:
    assert splice("", _edit("insert_before", "# note"), _span(1, 1)) == "# note\n"
    assert splice("", _edit("insert_after", "# note"), _span(1, 0)) == "# note\n"


def test_append_module_separates_and_terminates() -> None:
    assert splice("", _edit("append_module", "y = 2"), _span(1, 0)) == "y = 2\n"
    assert splice("x = 1\n", _edit("append_module", "y = 2"), _span(1, 0)) == "x = 1\ny = 2\n"
    assert splice("x = 1", _edit("append_module", "y = 2"), _span(1, 0)) == "x = 1\ny = 2\n"
    assert splice("x = 1\n\n", _edit("append_module", "y = 2"), _span(1, 0)) == "x = 1\n\ny = 2\n"
    assert splice("x = 1\n", _edit("append_module", "y = 2\n\n"), _span(1, 0)) == "x = 1\ny = 2\n\n"


def test_replace_an_empty_module() -> None:
    assert splice("", _edit("replace", "x = 1"), _span(1, 0)) == "x = 1"
    assert splice("", _edit("replace", "x = 1\n"), _span(1, 0)) == "x = 1\n"


@pytest.mark.parametrize(
    ("op", "text"),
    [("replace", ""), ("insert_before", ""), ("insert_after", ""), ("append_module", ""), ("rename", "x")],
)
def test_non_delete_ops_require_text_and_a_known_op(op: str, text: str) -> None:
    with pytest.raises(EditError) as caught:
        splice("x = 1\n", _edit(op, text), _span(1, 1))

    assert caught.value.code == INVALID_EDIT


def test_delete_must_not_carry_text() -> None:
    with pytest.raises(EditError) as caught:
        splice("x = 1\n", _edit("delete", "x = 2"), _span(1, 1))

    assert caught.value.code == INVALID_EDIT


@pytest.mark.parametrize("span", [_span(0, 1), _span(1, 9), _span(2, 1)])
def test_out_of_range_spans_are_refused(span: Span) -> None:
    with pytest.raises(EditError) as caught:
        splice("x = 1\n", _edit("replace", "x = 2"), span)

    assert caught.value.code == INVALID_EDIT


def test_splice_never_imports_the_ast_module() -> None:
    path = PACKAGE_ROOT / "edit" / "splice.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    package = ("orchid_coding", "edit")
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = package[: max(0, len(package) - (node.level - 1))]
                imported.add(".".join((*base, node.module)) if node.module else ".".join(base))
            elif node.module:
                imported.add(node.module)

    assert "ast" not in imported
    assert not any(module.startswith("ast.") for module in imported)
    assert not any(
        module == "orchid_coding.edit.resolver" or module.startswith("orchid_coding.edit.resolver.")
        for module in imported
    )
