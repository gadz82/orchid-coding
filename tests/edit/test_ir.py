"""Contract tests for the language-neutral edit IR."""

from __future__ import annotations

import ast
import hashlib
import sys
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import get_args

import pytest

from orchid_coding.edit.ir import (
    ANCHOR_NOT_FOUND,
    DELETE_NOT_ALLOWED,
    INVALID_EDIT,
    OUT_OF_SCOPE_PATH,
    STALE_ANCHOR,
    EditError,
    EditOp,
    EditResult,
    SymbolAnchor,
    SymbolEdit,
    SymbolKind,
    sha256_bytes,
    sha256_text,
)

PACKAGE_ROOT = Path(__file__).resolve().parents[2] / "src" / "orchid_coding"


def test_anchor_defaults_are_optional_and_frozen() -> None:
    anchor = SymbolAnchor(file="pkg/mod.py", symbol="Class.method", kind="method")

    assert anchor.occurrence == 0
    assert anchor.content_hash == ""
    assert anchor.line_start is None
    assert anchor.line_end is None

    with pytest.raises(FrozenInstanceError):
        anchor.symbol = "other"  # type: ignore[misc]


def test_edit_carries_text_and_rationale() -> None:
    anchor = SymbolAnchor("a.py", "f", "function")
    edit = SymbolEdit(anchor=anchor, op="replace", new_text="def f():\n    return 2\n", rationale="raise the answer")

    assert edit.anchor is anchor
    assert edit.op == "replace"
    assert edit.new_text.startswith("def f")
    assert edit.rationale == "raise the answer"


def test_edit_defaults_are_empty() -> None:
    edit = SymbolEdit(anchor=SymbolAnchor("a.py", "", "module"), op="append_module")

    assert edit.new_text == ""
    assert edit.rationale == ""


def test_success_result_has_both_hashes_and_an_after_alias() -> None:
    result = EditResult(
        ok=True,
        file="a.py",
        symbol="f",
        resolved_by="python",
        applied_sha="a" * 64,
        before_sha="b" * 64,
    )

    assert result.ok is True
    assert result.error_code == ""
    assert result.applied_sha == "a" * 64
    assert result.after_sha == result.applied_sha
    assert result.before_sha == "b" * 64
    assert result.error_line is None
    assert result.error_column is None


def test_failure_result_defaults_are_empty() -> None:
    result = EditResult(ok=False)

    assert result.file == ""
    assert result.symbol == ""
    assert result.resolved_by == ""
    assert result.applied_sha == ""
    assert result.error_detail == ""


def test_result_is_frozen_and_slots_are_used() -> None:
    result = EditResult(ok=False, error_code=STALE_ANCHOR)

    with pytest.raises(FrozenInstanceError):
        result.ok = True  # type: ignore[misc]
    assert not hasattr(result, "__dict__")


def test_edit_error_carries_a_stable_code_and_position() -> None:
    error = EditError(INVALID_EDIT, "edited file does not parse", line=4, column=7)

    assert error.code == INVALID_EDIT
    assert error.detail == "edited file does not parse"
    assert error.line == 4
    assert error.column == 7
    assert str(error) == "edited file does not parse"


def test_documented_error_codes_are_distinct() -> None:
    codes = {ANCHOR_NOT_FOUND, STALE_ANCHOR, INVALID_EDIT, OUT_OF_SCOPE_PATH, DELETE_NOT_ALLOWED}

    assert codes == {"anchor_not_found", "stale_anchor", "invalid_edit", "out_of_scope_path", "delete_not_allowed"}


def test_public_literals_are_the_documented_values() -> None:
    assert set(get_args(EditOp)) == {"replace", "insert_before", "insert_after", "delete", "append_module"}
    assert set(get_args(SymbolKind)) == {"module", "type", "function", "method"}


def test_sha256_helpers_hash_the_exact_text_and_bytes() -> None:
    text = "def café():\n    return 'déjà'\n"

    assert sha256_text(text) == hashlib.sha256(text.encode("utf-8")).hexdigest()
    assert sha256_bytes(text.encode("utf-8")) == sha256_text(text)
    assert sha256_text(text) != sha256_text(text + "\n")


def test_ir_imports_only_the_standard_library() -> None:
    path = PACKAGE_ROOT / "edit" / "ir.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    imports: list[tuple[str, bool]] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.extend((alias.name, False) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imports.append((node.module or "", bool(node.level)))

    assert [module for module, relative in imports if relative] == []
    assert [module for module, _ in imports if module.split(".")[0] not in sys.stdlib_module_names] == []
