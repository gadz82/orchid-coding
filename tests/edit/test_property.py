"""Property tests: self-replacement stays byte-identical through both backends."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from orchid_coding.edit.applier import EditApplier
from orchid_coding.edit.ir import SymbolAnchor, SymbolEdit, sha256_bytes, sha256_text
from orchid_coding.edit.python_editor import PythonEditor
from orchid_coding.edit.registry import backend_for
from orchid_coding.edit.resolver import resolve
from orchid_coding.edit.splice import split_lines
from orchid_coding.edit.text_editor import TextEditor

PYTHON_SOURCE = """\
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
"""

RUST_SOURCE = """\
use std::collections::HashMap;

fn main() {
    let mut values: HashMap<&str, i32> = HashMap::new();
    values.insert("one", 1);
    println!("{:?}", values);
}
"""

JSON_SOURCE = """\
{
  "name": "orchid",
  "items": [1, 2, 3]
}
"""

TEXT_SOURCE = """\
Heading
    indented one
  dedented two
last
"""


def _ranges(line_count: int) -> Iterator[tuple[int, int]]:
    for start in range(1, line_count + 1):
        for end in range(start, line_count + 1):
            yield start, end


def test_python_self_replacement_is_byte_identical_for_every_symbol() -> None:
    editor = PythonEditor()
    anchors = [
        ("", "module"),
        ("compute", "function"),
        ("Outer", "type"),
        ("Outer.Inner", "type"),
        ("Outer.Inner.method", "method"),
        ("Outer.Inner.value", "method"),
        ("handler", "function"),
    ]
    lines = split_lines(PYTHON_SOURCE)

    for symbol, kind in anchors:
        anchor = SymbolAnchor("mod.py", symbol, kind)
        resolved = resolve(PYTHON_SOURCE, anchor, filename="mod.py")
        expected = "".join(lines[resolved.start_line - 1 : resolved.end_line])

        assert resolved.anchor_text == expected
        assert resolved.content_hash == sha256_text(expected)
        assert (
            editor.apply(PYTHON_SOURCE, SymbolEdit(anchor, "replace", resolved.anchor_text), "mod.py") == PYTHON_SOURCE
        )


@pytest.mark.parametrize(("file", "source"), [("main.rs", RUST_SOURCE), ("config.json", JSON_SOURCE)])
def test_text_self_replacement_is_byte_identical_for_every_line_range(file: str, source: str) -> None:
    editor = TextEditor()
    lines = split_lines(source)

    for start, end in _ranges(len(lines)):
        anchor = SymbolAnchor(file, "", "function", line_start=start, line_end=end)
        current = editor.anchor_text(source, SymbolEdit(anchor, "replace", "x"), file)

        assert current == "".join(lines[start - 1 : end])
        assert editor.apply(source, SymbolEdit(anchor, "replace", current), file) == source


def test_text_self_replacement_preserves_crlf_bytes() -> None:
    source = "fn main() {\r\n    let value = 1;\r\n}\r\n"
    anchor = SymbolAnchor("main.rs", "", "function", line_start=2, line_end=2)

    current = TextEditor().anchor_text(source, SymbolEdit(anchor, "replace", "x"), "main.rs")

    assert current == "    let value = 1;\r\n"
    assert TextEditor().apply(source, SymbolEdit(anchor, "replace", current), "main.rs") == source


def test_text_non_identity_replacement_is_verbatim_for_every_line_range() -> None:
    editor = TextEditor()
    lines = split_lines(TEXT_SOURCE)
    note = "note\n"

    for start, end in _ranges(len(lines)):
        anchor = SymbolAnchor("notes.txt", "", "function", line_start=start, line_end=end)
        current = editor.anchor_text(TEXT_SOURCE, SymbolEdit(anchor, "replace", "x"), "notes.txt")
        expected = "".join(lines[: start - 1]) + current + note + "".join(lines[end:])

        assert editor.apply(TEXT_SOURCE, SymbolEdit(anchor, "replace", current + note), "notes.txt") == expected


def test_text_non_identity_replacement_preserves_crlf_bytes() -> None:
    source = "a\r\n    b\r\nc\r\n"
    anchor = SymbolAnchor("notes.txt", "", "function", line_start=2, line_end=2)

    result = TextEditor().apply(source, SymbolEdit(anchor, "replace", "    changed\r\n"), "notes.txt")

    assert result == "a\r\n    changed\r\nc\r\n"


@pytest.mark.parametrize(
    ("file", "anchor", "resolved_by"),
    [
        ("mod.py", SymbolAnchor("mod.py", "compute", "function"), "python"),
        ("main.rs", SymbolAnchor("main.rs", "", "function", line_start=4, line_end=6), "text"),
    ],
)
def test_self_replacement_is_byte_identical_through_the_applier(
    tmp_path: Path, file: str, anchor: SymbolAnchor, resolved_by: str
) -> None:
    source = PYTHON_SOURCE if file.endswith(".py") else RUST_SOURCE
    path = tmp_path / file
    path.write_text(source, encoding="utf-8")
    backend = backend_for(file)
    current = backend.anchor_text(source, SymbolEdit(anchor, "replace", "x"), file)
    hashed = SymbolAnchor(
        anchor.file,
        anchor.symbol,
        anchor.kind,
        occurrence=anchor.occurrence,
        content_hash=sha256_text(current),
        line_start=anchor.line_start,
        line_end=anchor.line_end,
    )

    result = EditApplier(tmp_path, backend_selector=backend_for).apply(SymbolEdit(hashed, "replace", current))

    assert result.ok is True, result.error_detail
    assert result.resolved_by == resolved_by
    assert result.before_sha == result.applied_sha == sha256_bytes(source.encode("utf-8"))
    assert path.read_text(encoding="utf-8") == source
