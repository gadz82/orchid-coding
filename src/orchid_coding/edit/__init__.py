"""Symbol-anchored editing: IR, Python backend, splicer and atomic applier."""

from __future__ import annotations

from .applier import EditApplier, EditBackend
from .ir import (
    ANCHOR_NOT_FOUND,
    DELETE_NOT_ALLOWED,
    INVALID_EDIT,
    OUT_OF_SCOPE_PATH,
    STALE_ANCHOR,
    EditError,
    EditErrorCode,
    EditOp,
    EditResult,
    SymbolAnchor,
    SymbolEdit,
    SymbolKind,
    sha256_bytes,
    sha256_text,
)
from .python_editor import PythonEditor
from .resolver import ResolvedSymbol, Symbol, collect_symbols, resolve
from .splice import Span, character_column, reindent, splice, split_lines

__all__ = [
    "ANCHOR_NOT_FOUND",
    "DELETE_NOT_ALLOWED",
    "INVALID_EDIT",
    "OUT_OF_SCOPE_PATH",
    "STALE_ANCHOR",
    "EditApplier",
    "EditBackend",
    "EditError",
    "EditErrorCode",
    "EditOp",
    "EditResult",
    "PythonEditor",
    "ResolvedSymbol",
    "Span",
    "Symbol",
    "SymbolAnchor",
    "SymbolEdit",
    "SymbolKind",
    "character_column",
    "collect_symbols",
    "reindent",
    "resolve",
    "sha256_bytes",
    "sha256_text",
    "splice",
    "split_lines",
]
