"""Edge-case tests for the stdlib-``ast`` Python backend (spec section 7.4)."""

from __future__ import annotations

import ast

import pytest

from orchid_coding.edit import (
    ANCHOR_NOT_FOUND,
    INVALID_EDIT,
    EditError,
    PythonEditor,
    SymbolAnchor,
    SymbolEdit,
    collect_symbols,
    resolve,
    sha256_bytes,
    split_lines,
)
from orchid_coding.edit.resolver import parse_python

EDITOR = PythonEditor()


def _anchor(symbol: str, kind: str, **kwargs: object) -> SymbolAnchor:
    return SymbolAnchor(file="mod.py", symbol=symbol, kind=kind, **kwargs)  # type: ignore[arg-type]


def _edit(anchor: SymbolAnchor, op: str = "replace", text: str = "x = 1") -> SymbolEdit:
    return SymbolEdit(anchor=anchor, op=op, new_text=text)  # type: ignore[arg-type]


def _anchor_text(source: str, anchor: SymbolAnchor) -> str:
    return EDITOR.anchor_text(source, _edit(anchor), "mod.py")


def test_collect_symbols_reports_qualified_names_and_kinds() -> None:
    source = """\
def top():
    def nested():
        return 1
    return nested

class Outer:
    class Inner:
        def method(self):
            return 1

    async def async_method(self):
        return 2

    handler = lambda self, value: value

    annotated: object = lambda self: 1

async def fetcher():
    return 3

if True:
    def conditional():
        return 4
"""

    symbols = [(symbol.qualname, symbol.kind) for symbol in collect_symbols(source)]

    assert symbols == [
        ("top", "function"),
        ("top.nested", "function"),
        ("Outer", "type"),
        ("Outer.Inner", "type"),
        ("Outer.Inner.method", "method"),
        ("Outer.async_method", "method"),
        ("Outer.handler", "method"),
        ("Outer.annotated", "method"),
        ("fetcher", "function"),
        ("conditional", "function"),
    ]


def test_decorated_function_span_starts_at_the_first_decorator() -> None:
    source = """\
import functools

@functools.cache
@logged(
    "compute"
)
def compute(x):
    return x + 1

value = compute(1)
"""
    anchor = _anchor("compute", "function")
    anchor_text = _anchor_text(source, anchor)

    assert anchor_text.startswith("@functools.cache\n@logged(")
    assert anchor_text.endswith("    return x + 1\n")
    assert collect_symbols(source)[0].start_line == 3

    new_text = anchor_text.replace("x + 1", "x + 2")
    result = EDITOR.apply(source, _edit(anchor, text=new_text), "mod.py")

    assert result == source.replace("x + 1", "x + 2")
    assert "@functools.cache" in result
    ast.parse(result)


def test_decorated_function_self_replacement_is_byte_identical() -> None:
    source = """\
@first
@second(arg=1)
def compute(x):
    return x + 1
"""
    anchor = _anchor("compute", "function")

    result = EDITOR.apply(source, _edit(anchor, text=_anchor_text(source, anchor)), "mod.py")

    assert result == source


def test_nested_method_reindents_a_column_zero_payload() -> None:
    source = """\
class Outer:
    class Inner:
        def method(self):
            return 1

        def other(self):
            return 2
"""
    anchor = _anchor("Outer.Inner.method", "method")

    result = EDITOR.apply(source, _edit(anchor, text="def method(self):\n    return 9"), "mod.py")

    assert "        def method(self):\n            return 9\n" in result
    assert "        def other(self):\n            return 2\n" in result
    ast.parse(result)


def test_nested_method_self_replacement_is_byte_identical() -> None:
    source = """\
class Outer:
    @property
    def value(self):
        return 1
"""
    anchor = _anchor("Outer.value", "method")

    result = EDITOR.apply(source, _edit(anchor, text=_anchor_text(source, anchor)), "mod.py")

    assert result == source


def test_non_ascii_identifier_and_comment_survive_a_replace() -> None:
    source = """\
def café():  # accentué
    return "déjà"


# unrelated café note
value = café()
"""
    anchor = _anchor("café", "function")
    new_text = 'def café():  # accentué\n    return "déjà vu"\n'

    result = EDITOR.apply(source, _edit(anchor, text=new_text), "mod.py")

    assert result == 'def café():  # accentué\n    return "déjà vu"\n\n\n# unrelated café note\nvalue = café()\n'
    ast.parse(result)


def test_duplicate_definition_without_occurrence_is_refused_with_candidates() -> None:
    source = "def f():\n    return 1\n\ndef f():\n    return 2\n"

    with pytest.raises(EditError) as caught:
        _anchor_text(source, _anchor("f", "function"))

    assert caught.value.code == ANCHOR_NOT_FOUND
    assert "2 function definitions" in caught.value.detail
    assert "occurrence 1 at line 1" in caught.value.detail
    assert "occurrence 2 at line 4" in caught.value.detail
    assert "pass occurrence=1..2" in caught.value.detail


def test_occurrence_selects_a_duplicate_and_rejects_out_of_range() -> None:
    source = "def f():\n    return 1\n\ndef f():\n    return 2\n"

    assert _anchor_text(source, _anchor("f", "function", occurrence=2)) == "def f():\n    return 2\n"

    with pytest.raises(EditError) as caught:
        _anchor_text(source, _anchor("f", "function", occurrence=3))

    assert caught.value.code == ANCHOR_NOT_FOUND
    assert "occurrence 3 is out of range" in caught.value.detail


def test_occurrence_beyond_a_single_definition_is_refused() -> None:
    source = "def f():\n    return 1\n"

    with pytest.raises(EditError) as caught:
        _anchor_text(source, _anchor("f", "function", occurrence=2))

    assert caught.value.code == ANCHOR_NOT_FOUND
    assert "has 1 function definition" in caught.value.detail


def test_line_range_disambiguates_a_duplicate() -> None:
    source = "def f():\n    return 1\n\ndef f():\n    return 2\n"

    assert _anchor_text(source, _anchor("f", "function", line_start=4, line_end=5)) == "def f():\n    return 2\n"
    assert _anchor_text(source, _anchor("f", "function", line_start=2)) == "def f():\n    return 1\n"

    with pytest.raises(EditError) as caught:
        _anchor_text(source, _anchor("f", "function", line_start=10))

    assert caught.value.code == ANCHOR_NOT_FOUND
    assert "at lines 10..10" in caught.value.detail


def test_occurrence_and_line_must_describe_the_same_definition() -> None:
    source = "def f():\n    return 1\n\ndef f():\n    return 2\n"

    assert (
        _anchor_text(source, _anchor("f", "function", occurrence=2, line_start=4, line_end=5))
        == "def f():\n    return 2\n"
    )

    with pytest.raises(EditError) as caught:
        _anchor_text(source, _anchor("f", "function", occurrence=1, line_start=4, line_end=5))

    assert caught.value.code == ANCHOR_NOT_FOUND
    assert "at lines 4..5" in caught.value.detail


def test_triple_quoted_string_containing_def_is_not_a_symbol() -> None:
    source = '''\
DOC = """
def fake(): pass
"""

def real():
    return 1
'''

    with pytest.raises(EditError) as caught:
        _anchor_text(source, _anchor("fake", "function"))

    assert caught.value.code == ANCHOR_NOT_FOUND
    assert _anchor_text(source, _anchor("real", "function")) == "def real():\n    return 1\n"


def test_async_def_and_lambda_assignment_are_functions() -> None:
    source = "async def fetch():\n    return 1\n\nhandler = lambda value: value + 1\n"

    assert _anchor_text(source, _anchor("fetch", "function")) == "async def fetch():\n    return 1\n"
    assert _anchor_text(source, _anchor("handler", "function")) == "handler = lambda value: value + 1\n"

    result = EDITOR.apply(source, _edit(_anchor("handler", "function"), text="handler = lambda value: value * 2"))

    assert result == "async def fetch():\n    return 1\n\nhandler = lambda value: value * 2\n"
    ast.parse(result)


def test_async_method_and_class_lambda_are_methods() -> None:
    source = "class C:\n    async def fetch(self):\n        return 1\n\n    handler = lambda self, value: value\n"

    assert _anchor_text(source, _anchor("C.fetch", "method")) == "    async def fetch(self):\n        return 1\n"
    assert _anchor_text(source, _anchor("C.handler", "method")) == "    handler = lambda self, value: value\n"


@pytest.mark.parametrize(
    ("source", "symbol", "kind", "reason"),
    [
        ("class C: h = lambda self: 1\n", "C.h", "method", "code before it"),
        ("a = b = lambda value: value\n", "a", "function", "multiple assignment targets"),
        ("if enabled: h = lambda: 1\n", "h", "function", "code before it"),
        ("calls.append(1); h = lambda: 1\n", "h", "function", "code before it"),
        ("h = lambda: 1; i = 2\n", "h", "function", "code after it"),
    ],
)
def test_mid_line_lambda_assignments_are_refused(source: str, symbol: str, kind: str, reason: str) -> None:
    with pytest.raises(EditError) as caught:
        _anchor_text(source, _anchor(symbol, kind))

    assert caught.value.code == INVALID_EDIT
    assert "cannot anchor" in caught.value.detail
    assert reason in caught.value.detail


def test_one_line_def_and_class_remain_anchorable() -> None:
    source = "def f(): return 1\n\nclass C: pass\n"

    assert _anchor_text(source, _anchor("f", "function")) == "def f(): return 1\n"
    assert _anchor_text(source, _anchor("C", "type")) == "class C: pass\n"


def test_non_ascii_prefix_is_refused_with_a_character_aware_column() -> None:
    source = 'x = "é"; h = lambda: 1\n'

    with pytest.raises(EditError) as caught:
        _anchor_text(source, _anchor("h", "function"))

    assert caught.value.code == INVALID_EDIT
    assert caught.value.line == 1
    assert caught.value.column == 10  # nine characters, not the ten-byte offset plus one
    assert "column 10" in caught.value.detail


def test_non_ascii_lambda_method_replacement_end_to_end() -> None:
    source = 'x = "é"\n\nclass Café:\n    handler = lambda self: "é"\n'
    anchor = _anchor("Café.handler", "method")
    resolved = resolve(source, anchor, filename="mod.py")

    assert resolved.indent == "    "
    result = EDITOR.apply(source, _edit(anchor, text='handler = lambda self: "déjà"'), "mod.py")

    assert result == 'x = "é"\n\nclass Café:\n    handler = lambda self: "déjà"\n'
    ast.parse(result)


def test_syntax_error_elsewhere_is_refused_with_line_and_column() -> None:
    source = "def good():\n    return 1\n\ndef broken(:\n    pass\n"

    with pytest.raises(EditError) as caught:
        EDITOR.apply(source, _edit(_anchor("good", "function")), "mod.py")

    assert caught.value.code == INVALID_EDIT
    assert caught.value.line == 4
    assert caught.value.column is not None


def test_parser_value_error_is_invalid_edit_without_a_position(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_args: object, **_kwargs: object) -> object:
        raise ValueError("source code string cannot contain null bytes")

    monkeypatch.setattr("orchid_coding.edit.resolver.ast.parse", boom)

    with pytest.raises(EditError) as caught:
        parse_python("x = 1", filename="mod.py")

    assert caught.value.code == INVALID_EDIT
    assert caught.value.line is None
    assert caught.value.column is None
    assert "null bytes" in caught.value.detail


def test_one_line_function_replacement_does_not_leave_a_dangling_newline() -> None:
    source = "def f(): return 1\n\nx = 2\n"

    result = EDITOR.apply(source, _edit(_anchor("f", "function"), text="def f():\n    return 2"), "mod.py")

    assert result == "def f():\n    return 2\n\nx = 2\n"
    ast.parse(result)


def test_crlf_source_keeps_its_line_endings_through_the_backend() -> None:
    source = "def f():\r\n    return 1\r\n\r\nx = 2\r\n"

    result = EDITOR.apply(source, _edit(_anchor("f", "function"), text="def f():\n    return 2"), "mod.py")

    assert result == "def f():\r\n    return 2\r\n\r\nx = 2\r\n"
    ast.parse(result)


def test_kind_mismatch_names_the_actual_kind() -> None:
    source = "class Service:\n    pass\n"

    with pytest.raises(EditError) as caught:
        _anchor_text(source, _anchor("Service", "function"))

    assert caught.value.code == ANCHOR_NOT_FOUND
    assert "exists as type" in caught.value.detail


def test_not_found_suggests_candidates_within_edit_distance_two() -> None:
    source = "def compute(x):\n    return x\n\ndef unrelated(value):\n    return value\n"

    with pytest.raises(EditError) as caught:
        _anchor_text(source, _anchor("compXXe", "function"))

    assert caught.value.code == ANCHOR_NOT_FOUND
    assert "compute (function, line 1)" in caught.value.detail
    assert "unrelated" not in caught.value.detail


def test_append_module_inserts_at_the_end_and_terminates() -> None:
    source = "x = 1\n"
    anchor = _anchor("", "module")

    result = EDITOR.apply(source, _edit(anchor, op="append_module", text="y = 2"), "mod.py")

    assert result == "x = 1\ny = 2\n"
    assert EDITOR.apply("", _edit(anchor, op="append_module", text="y = 2"), "mod.py") == "y = 2\n"


def test_append_module_requires_a_module_anchor() -> None:
    with pytest.raises(EditError) as caught:
        EDITOR.apply("x = 1\n", _edit(_anchor("x", "function"), op="append_module", text="y = 2"), "mod.py")

    assert caught.value.code == INVALID_EDIT


def test_module_replace_and_insert_use_the_whole_file() -> None:
    anchor = _anchor("", "module")

    assert EDITOR.apply("x = 1\n", _edit(anchor, text="y = 2\n"), "mod.py") == "y = 2\n"
    assert EDITOR.apply("x = 1\n", _edit(anchor, op="insert_before", text="y = 2"), "mod.py") == "y = 2\nx = 1\n"
    assert EDITOR.apply("x = 1\n", _edit(anchor, op="insert_after", text="y = 2"), "mod.py") == "x = 1\ny = 2\n"


def test_delete_removes_a_decorated_function_and_its_decorator() -> None:
    source = "@dec\ndef f():\n    return 1\n\ndef g():\n    return 2\n"

    result = EDITOR.apply(source, _edit(_anchor("f", "function"), op="delete", text=""), "mod.py")

    assert result == "def g():\n    return 2\n"
    assert "@dec" not in result


def test_insert_before_a_decorated_function_goes_before_the_decorator() -> None:
    source = "@dec\ndef f():\n    return 1\n"

    result = EDITOR.apply(source, _edit(_anchor("f", "function"), op="insert_before", text="# note"), "mod.py")

    assert result == "# note\n@dec\ndef f():\n    return 1\n"


def test_insert_after_a_function_goes_after_the_body() -> None:
    source = "def f():\n    return 1\n\nx = 2\n"

    result = EDITOR.apply(source, _edit(_anchor("f", "function"), op="insert_after", text="# note"), "mod.py")

    assert result == "def f():\n    return 1\n# note\n\nx = 2\n"


def test_invalid_payloads_are_refused_before_splicing() -> None:
    source = "def f():\n    return 1\n"

    cases = [
        SymbolEdit(_anchor("f", "function"), "delete", "def f(): pass"),
        SymbolEdit(_anchor("f", "function"), "replace", ""),
        SymbolEdit(SymbolAnchor("mod.py", "f", "class"), "replace", "x = 1"),  # type: ignore[arg-type]
        SymbolEdit(_anchor("f", "function"), "rename", "x = 1"),  # type: ignore[arg-type]
        SymbolEdit(_anchor("f", "function", occurrence=-1), "replace", "x = 1"),
        SymbolEdit(_anchor("f", "function", line_start=0), "replace", "x = 1"),
        SymbolEdit(_anchor("f", "function", line_start=5, line_end=2), "replace", "x = 1"),
        SymbolEdit(SymbolAnchor("mod.py", "", "function"), "replace", "x = 1"),
        SymbolEdit(_anchor("f", "function"), "append_module", "x = 1"),
    ]

    for edit in cases:
        with pytest.raises(EditError) as caught:
            EDITOR.apply(source, edit, "mod.py")
        assert caught.value.code == INVALID_EDIT


def test_invalid_generated_source_reports_a_position() -> None:
    source = "class C:\n    pass\n"

    with pytest.raises(EditError) as caught:
        EDITOR.apply(source, _edit(_anchor("C", "type"), text="class C:"), "mod.py")

    assert caught.value.code == INVALID_EDIT
    assert caught.value.line is not None
    assert caught.value.column is not None


def test_self_replacement_property_is_byte_identical_for_every_symbol() -> None:
    source = """\
import functools


@functools.cache
def compute(x):
    return x + 1


class Outer:
    class Inner:
        def method(self):
            return 1

        @property
        def value(self):
            return 2


handler = lambda value: value + 1


async def fetch():
    return 3


value = compute(1)
"""
    anchors = [
        _anchor("", "module"),
        _anchor("compute", "function"),
        _anchor("Outer", "type"),
        _anchor("Outer.Inner", "type"),
        _anchor("Outer.Inner.method", "method"),
        _anchor("Outer.Inner.value", "method"),
        _anchor("handler", "function"),
        _anchor("fetch", "function"),
    ]

    lines = split_lines(source)
    for anchor in anchors:
        resolved = resolve(source, anchor, filename="mod.py")
        expected = "".join(lines[resolved.start_line - 1 : resolved.end_line])
        assert resolved.anchor_text == expected
        assert resolved.content_hash == sha256_bytes(expected.encode("utf-8"))
        assert EDITOR.apply(source, _edit(anchor, text=resolved.anchor_text), "mod.py") == source


def test_module_replace_can_empty_a_file_but_delete_is_for_deletion() -> None:
    anchor = _anchor("", "module")

    assert EDITOR.apply("x = 1\n", _edit(anchor, text="\n"), "mod.py") == "\n"

    with pytest.raises(EditError) as caught:
        EDITOR.apply("x = 1\n", _edit(anchor, op="delete", text="x = 1"), "mod.py")

    assert caught.value.code == INVALID_EDIT
