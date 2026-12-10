"""The stdlib-``ast`` backend for Python files.

The backend resolves the anchor, computes the span, re-indents the emitted text,
splices it and parses the complete result. It never writes: the applier owns the
filesystem and the atomic replace.
"""

from __future__ import annotations

from .ir import INVALID_EDIT, EditError, SymbolEdit
from .resolver import ResolvedSymbol, parse_python, resolve
from .splice import Span, splice

__all__ = ["PythonEditor"]

_KINDS = frozenset({"module", "type", "function", "method"})
_OPS = frozenset({"replace", "insert_before", "insert_after", "delete", "append_module"})


class PythonEditor:
    """Resolve, splice and validate Python edits through the standard library."""

    name = "python"

    def anchor_text(self, source: str, edit: SymbolEdit, file: str = "<memory>") -> str:
        """Return the exact current source of the anchor, decorators included."""

        self._validate_anchor(edit)
        tree = parse_python(source, filename=file)
        return resolve(source, edit.anchor, tree=tree, filename=file).anchor_text

    def apply(self, source: str, edit: SymbolEdit, file: str = "<memory>") -> str:
        """Return the complete new source, or raise ``EditError`` with a position."""

        self._validate_edit(edit)
        tree = parse_python(source, filename=file)
        resolved = resolve(source, edit.anchor, tree=tree, filename=file)
        new_source = splice(source, edit, _span_for(resolved, edit))
        self.validate(new_source, file)
        return new_source

    def validate(self, source: str, file: str = "<memory>") -> None:
        """Refuse a complete source that does not parse, naming line and column."""

        parse_python(source, filename=file)

    def _validate_edit(self, edit: SymbolEdit) -> None:
        self._validate_anchor(edit)
        if edit.op == "delete":
            if edit.new_text:
                raise EditError(INVALID_EDIT, "a delete edit carries no new_text")
        elif not edit.new_text:
            raise EditError(INVALID_EDIT, f"op {edit.op!r} requires non-empty new_text")

    def _validate_anchor(self, edit: SymbolEdit) -> None:
        anchor = edit.anchor
        if edit.op not in _OPS:
            raise EditError(INVALID_EDIT, f"unknown edit op {edit.op!r}; accepted ops: {', '.join(sorted(_OPS))}")
        if anchor.kind not in _KINDS:
            raise EditError(
                INVALID_EDIT,
                f"unknown symbol kind {anchor.kind!r}; accepted kinds: {', '.join(sorted(_KINDS))}",
            )
        if edit.op == "append_module" and (anchor.kind != "module" or anchor.symbol):
            raise EditError(INVALID_EDIT, "append_module requires a module anchor with an empty symbol")


def _span_for(resolved: ResolvedSymbol, edit: SymbolEdit) -> Span:
    if edit.op == "append_module":
        return Span(start_line=1, end_line=0, indent="")
    if edit.op == "insert_before":
        return Span(start_line=resolved.start_line, end_line=resolved.start_line, indent=resolved.indent)
    if edit.op == "insert_after":
        return Span(start_line=resolved.end_line, end_line=resolved.end_line, indent=resolved.indent)
    return Span(start_line=resolved.start_line, end_line=resolved.end_line, indent=resolved.indent)
