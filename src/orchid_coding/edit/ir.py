"""Language-neutral edit IR shared by every backend.

The IR carries text plus an anchor, never a syntax tree: a model emits what it
wants written, and the backend supplies the precision. ``content_hash`` covers
the anchor's current source bytes so an applier can refuse a stale edit without
guessing. Error codes are stable machine output; the detail is for the model.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Literal

__all__ = [
    "ANCHOR_NOT_FOUND",
    "DELETE_NOT_ALLOWED",
    "INVALID_EDIT",
    "OUT_OF_SCOPE_PATH",
    "STALE_ANCHOR",
    "EditError",
    "EditErrorCode",
    "EditOp",
    "EditResult",
    "SymbolAnchor",
    "SymbolEdit",
    "SymbolKind",
    "sha256_bytes",
    "sha256_text",
]

EditOp = Literal["replace", "insert_before", "insert_after", "delete", "append_module"]
SymbolKind = Literal["module", "type", "function", "method"]
EditErrorCode = Literal[
    "anchor_not_found",
    "stale_anchor",
    "invalid_edit",
    "out_of_scope_path",
    "delete_not_allowed",
]

ANCHOR_NOT_FOUND = "anchor_not_found"
STALE_ANCHOR = "stale_anchor"
INVALID_EDIT = "invalid_edit"
OUT_OF_SCOPE_PATH = "out_of_scope_path"
DELETE_NOT_ALLOWED = "delete_not_allowed"


# ORCHID-MEM: 01a26995-fdc3-7dd8-a7e8-18eb16eeb587 — Language-neutral anchor value: file, symbol, kind, occurrence and content hash.
@dataclass(frozen=True, slots=True)
class SymbolAnchor:
    """What the edit names, not where the bytes happen to be.

    ``occurrence`` is 1-based and is required only when a qualified name is
    redefined; ``0`` means "unspecified", so an ambiguous anchor is refused.
    ``line_start`` and ``line_end`` are 1-based and inclusive, and disambiguate
    by location for backends that cannot resolve the symbol themselves. A
    module anchor covers the whole file, so its occurrence and line hints are
    ignored. ``content_hash`` covers the anchor's source exactly as sliced,
    including the last line's terminator when the file has one.
    """

    file: str
    symbol: str
    kind: SymbolKind
    occurrence: int = 0
    content_hash: str = ""
    line_start: int | None = None
    line_end: int | None = None


@dataclass(frozen=True, slots=True)
class SymbolEdit:
    """One request: an anchor, an operation and the text to emit."""

    anchor: SymbolAnchor
    op: EditOp
    new_text: str = ""
    rationale: str = ""


@dataclass(frozen=True, slots=True)
class EditResult:
    """The model-facing outcome; ``resolved_by`` is always named when known.

    ``applied_sha`` is the SHA-256 of the complete file after a successful
    write; ``before_sha`` is the SHA-256 of the file before it, so the caller
    can journal both without re-reading the file.
    """

    ok: bool
    file: str = ""
    symbol: str = ""
    resolved_by: str = ""
    applied_sha: str = ""
    error_code: str = ""
    error_detail: str = ""
    error_line: int | None = None
    error_column: int | None = None
    before_sha: str = ""

    @property
    def after_sha(self) -> str:
        """Alias used by journal writers that name both sides symmetrically."""

        return self.applied_sha


class EditError(Exception):
    """A refused edit carrying a stable code and an optional source position."""

    def __init__(
        self,
        code: str,
        detail: str,
        *,
        line: int | None = None,
        column: int | None = None,
    ) -> None:
        self.code = code
        self.detail = detail
        self.line = line
        self.column = column
        super().__init__(detail)


def sha256_text(text: str) -> str:
    """Hash the exact source text of an anchor, encoded as UTF-8."""

    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_bytes(data: bytes) -> str:
    """Hash raw file bytes for the before/after journal."""

    return hashlib.sha256(data).hexdigest()
