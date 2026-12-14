"""Optional tree-sitter edit backend and symbol extraction.

The backend is an adapter behind the v0 ``EditBackend`` protocol: it resolves
the same anchor IR, replaces the exact tree-sitter byte span, and validates the
complete result by parsing it again. The optional grammars are imported only
when an extension selects this backend; a missing extra or grammar makes the
registry fall back to the text backend with its visible ``text`` resolver.

Tree-sitter is never imported by ``edit/ir.py``, ``store/base.py`` or
``orchid_ai/core``. This module keeps its own optional imports lazy so the
default package import stays stdlib-only.
"""

from __future__ import annotations

import importlib
from dataclasses import dataclass
from typing import Any, Final

from .ir import ANCHOR_NOT_FOUND, INVALID_EDIT, EditError, SymbolEdit
from .registry import UNSUPPORTED_FILE_TYPE

__all__ = [
    "TREE_SITTER_EXTENSIONS",
    "TreeSitterEditor",
    "tree_sitter_editor_for",
]

TREE_SITTER_EXTENSIONS: Final[tuple[str, ...]] = (
    ".go",
    ".js",
    ".mjs",
    ".cjs",
    ".jsx",
    ".ts",
    ".mts",
    ".cts",
    ".tsx",
    ".rs",
)
_KINDS = frozenset({"module", "type", "function", "method"})
_OPS = frozenset({"replace", "insert_before", "insert_after", "delete", "append_module"})


@dataclass(frozen=True, slots=True)
class _Spec:
    language: str
    module: str
    attribute: str
    extensions: tuple[str, ...]
    symbols: dict[str, str]


_SPECS: Final[tuple[_Spec, ...]] = (
    _Spec(
        "go",
        "tree_sitter_go",
        "language",
        (".go",),
        {
            "function_declaration": "function",
            "method_declaration": "method",
            "type_declaration": "type",
        },
    ),
    _Spec(
        "javascript",
        "tree_sitter_javascript",
        "language",
        (".js", ".mjs", ".cjs", ".jsx"),
        {
            "function_declaration": "function",
            "generator_function_declaration": "function",
            "class_declaration": "type",
            "method_definition": "method",
        },
    ),
    _Spec(
        "typescript",
        "tree_sitter_typescript",
        "language_typescript",
        (".ts", ".mts", ".cts"),
        {
            "function_declaration": "function",
            "generator_function_declaration": "function",
            "class_declaration": "type",
            "method_definition": "method",
            "interface_declaration": "type",
            "type_alias_declaration": "type",
            "enum_declaration": "type",
        },
    ),
    _Spec(
        "tsx",
        "tree_sitter_typescript",
        "language_tsx",
        (".tsx",),
        {
            "function_declaration": "function",
            "generator_function_declaration": "function",
            "class_declaration": "type",
            "method_definition": "method",
            "interface_declaration": "type",
            "type_alias_declaration": "type",
            "enum_declaration": "type",
        },
    ),
    _Spec(
        "rust",
        "tree_sitter_rust",
        "language",
        (".rs",),
        {
            "function_item": "function",
            "struct_item": "type",
            "enum_item": "type",
            "trait_item": "type",
            "type_item": "type",
            "mod_item": "module",
            "impl_item": "type",
        },
    ),
)

_EXTENSIONS: Final[dict[str, _Spec]] = {extension: spec for spec in _SPECS for extension in spec.extensions}
_OWNER_TYPES: Final[frozenset[str]] = frozenset({"class_declaration", "impl_item", "trait_item", "mod_item"})


@dataclass(frozen=True, slots=True)
class _Symbol:
    node: Any
    name: str
    qualname: str
    kind: str


# ORCHID-MEM: 01a27487-88fe-7907-9751-015f011df12c — Optional tree-sitter edit backend with exact byte spans, validation and a visible text fallback.
class TreeSitterEditor:
    """Resolve and splice tree-sitter nodes for one registered language."""

    def __init__(self, spec: _Spec) -> None:
        self._spec = spec
        self.name = f"tree_sitter:{spec.language}"
        self._language = _load_language(spec)
        self._parser = _build_parser(self._language)
        self._resolved_by = self.name

    @property
    def resolved_by(self) -> str:
        """The resolver used by the last operation (tree-sitter or its text fallback)."""

        return self._resolved_by

    def anchor_text(self, source: str, edit: SymbolEdit, file: str = "<memory>") -> str:
        """Return the exact bytes of the resolved node (or the module source)."""

        self._resolved_by = self.name
        self._validate_anchor(edit)
        _require_text(source, file)
        if edit.anchor.kind == "module":
            self._resolved_by = self.name
            return source
        if not edit.anchor.symbol:
            self._resolved_by = "text"
            from .text_editor import TextEditor

            return TextEditor().anchor_text(source, edit, file)
        try:
            resolved = self._resolve(source, edit, file)
        except EditError as exc:
            if exc.code != ANCHOR_NOT_FOUND:
                raise
            self._resolved_by = "text"
            from .text_editor import TextEditor

            return TextEditor().anchor_text(source, edit, file)
        self._resolved_by = self.name
        return _node_text(source, resolved.node)

    def apply(self, source: str, edit: SymbolEdit, file: str = "<memory>") -> str:
        """Return the complete new source after a byte-span splice."""

        self._resolved_by = self.name
        self._validate_edit(edit)
        _require_text(source, file)
        raw = source.encode("utf-8")
        if edit.anchor.kind == "module":
            if edit.op in {"append_module", "insert_after"}:
                new_source = source + edit.new_text
            elif edit.op == "insert_before":
                new_source = edit.new_text + source
            elif edit.op == "replace":
                new_source = edit.new_text
            elif edit.op == "delete":
                new_source = ""
            else:
                raise EditError(INVALID_EDIT, "a module anchor supports replace, insert, delete and append_module")
            self.validate(new_source, file)
            return new_source
        if not edit.anchor.symbol:
            self._resolved_by = "text"
            from .text_editor import TextEditor

            return TextEditor().apply(source, edit, file)
        try:
            resolved = self._resolve(source, edit, file)
        except EditError as exc:
            if exc.code != ANCHOR_NOT_FOUND:
                raise
            self._resolved_by = "text"
            from .text_editor import TextEditor

            return TextEditor().apply(source, edit, file)
        self._resolved_by = self.name
        start = resolved.node.start_byte
        end = resolved.node.end_byte
        replacement = edit.new_text.encode("utf-8")
        if edit.op == "insert_before":
            new_raw = raw[:start] + replacement + raw[start:]
        elif edit.op == "insert_after":
            new_raw = raw[:end] + replacement + raw[end:]
        elif edit.op == "delete":
            new_raw = raw[:start] + raw[end:]
        else:
            new_raw = raw[:start] + replacement + raw[end:]
        try:
            new_source = new_raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise EditError(INVALID_EDIT, f"the edited source for {file} is not valid UTF-8: {exc}") from exc
        self.validate(new_source, file)
        return new_source

    def validate(self, source: str, file: str = "<memory>") -> None:
        """Refuse binary text or a complete source whose tree contains an error node."""

        _require_text(source, file)
        tree = self._parse(source, file)
        if tree.root_node.has_error:
            error = _first_error(tree.root_node)
            line = error.start_point[0] + 1 if error is not None else None
            column = error.start_point[1] + 1 if error is not None else None
            raise EditError(INVALID_EDIT, f"{file} does not parse as {self._spec.language}", line=line, column=column)

    def symbols(self, source: str, file: str = "<memory>") -> tuple[Any, ...]:
        """Return signature entries for the repo map; imported lazily to avoid a cycle."""

        from ..symbols.repo_map import SymbolEntry

        _require_text(source, file)
        tree = self._parse(source, file)
        entries: list[SymbolEntry] = []
        for symbol in self._symbols(source, tree):
            node = symbol.node
            signature = _signature(source, node)
            entries.append(
                SymbolEntry(
                    path=file,
                    qualname=symbol.qualname,
                    kind=symbol.kind,  # type: ignore[arg-type]
                    lineno=node.start_point[0] + 1,
                    end_lineno=node.end_point[0] + 1,
                    signature=signature,
                    resolved_by=self.name,
                )
            )
        entries.sort(key=lambda entry: (entry.lineno, entry.qualname))
        return tuple(entries)

    def _resolve(self, source: str, edit: SymbolEdit, file: str) -> _Symbol:
        anchor = edit.anchor
        tree = self._parse(source, file)
        symbols = [
            symbol
            for symbol in self._symbols(source, tree)
            if symbol.kind == anchor.kind and (symbol.name == anchor.symbol or symbol.qualname == anchor.symbol)
        ]
        if not symbols:
            raise EditError(
                ANCHOR_NOT_FOUND,
                f"symbol {anchor.symbol!r} ({anchor.kind}) was not found in {file}",
            )
        symbols.sort(key=lambda symbol: (symbol.node.start_byte, symbol.qualname))
        occurrence = anchor.occurrence
        if occurrence == 0:
            if len(symbols) > 1:
                raise EditError(
                    ANCHOR_NOT_FOUND,
                    f"symbol {anchor.symbol!r} is ambiguous in {file}; pass a qualified name or occurrence",
                    line=symbols[0].node.start_point[0] + 1,
                )
            return symbols[0]
        if occurrence > len(symbols):
            raise EditError(
                ANCHOR_NOT_FOUND,
                f"occurrence {occurrence} is out of range for {anchor.symbol!r} in {file}",
                line=symbols[0].node.start_point[0] + 1,
            )
        return symbols[occurrence - 1]

    def _symbols(self, source: str, tree: Any) -> tuple[_Symbol, ...]:
        symbols: list[_Symbol] = []
        for node in _walk(tree.root_node):
            kind = self._spec.symbols.get(node.type)
            if kind is None:
                continue
            name_node = node.child_by_field_name("name")
            if name_node is None and node.type == "type_declaration":
                name_node = _child_field(node, "type_spec", "name")
            if name_node is None:
                continue
            name = _node_text(source, name_node).strip()
            if not name:
                continue
            qualname = _qualname(source, node, name, self._spec)
            symbols.append(
                _Symbol(
                    node=node,
                    name=name,
                    qualname=qualname,
                    kind=_refine_kind(node, kind),
                )
            )
        return tuple(symbols)

    def _parse(self, source: str, file: str) -> Any:
        try:
            return self._parser.parse(source.encode("utf-8"))
        except Exception as exc:
            raise EditError(INVALID_EDIT, f"{file} could not be parsed as {self._spec.language}: {exc}") from exc

    def _validate_anchor(self, edit: SymbolEdit) -> None:
        anchor = edit.anchor
        if edit.op not in _OPS:
            raise EditError(INVALID_EDIT, f"unknown edit op {edit.op!r}")
        if anchor.kind not in _KINDS:
            raise EditError(INVALID_EDIT, f"unknown symbol kind {anchor.kind!r}")
        if anchor.occurrence < 0:
            raise EditError(INVALID_EDIT, "occurrence must be zero (unspecified) or a positive 1-based index")
        if anchor.kind == "module":
            if anchor.symbol:
                raise EditError(INVALID_EDIT, "a module anchor uses an empty symbol")
        elif not anchor.symbol and anchor.line_start is None and anchor.line_end is None:
            raise EditError(INVALID_EDIT, "a non-module tree-sitter anchor needs a symbol or a line range")

    def _validate_edit(self, edit: SymbolEdit) -> None:
        self._validate_anchor(edit)
        if edit.op == "append_module" and (edit.anchor.kind != "module" or edit.anchor.symbol):
            raise EditError(INVALID_EDIT, "append_module requires a module anchor with an empty symbol")
        if edit.op == "delete":
            if edit.new_text:
                raise EditError(INVALID_EDIT, "a delete edit carries no new_text")
        elif not edit.new_text:
            raise EditError(INVALID_EDIT, f"op {edit.op!r} requires non-empty new_text")


def tree_sitter_editor_for(extension: str) -> TreeSitterEditor:
    """Build the registered tree-sitter backend for one extension."""

    suffix = extension.lower()
    if not suffix.startswith("."):
        suffix = f".{suffix}"
    spec = _EXTENSIONS.get(suffix)
    if spec is None:
        raise KeyError(f"no tree-sitter grammar is registered for {extension!r}")
    return TreeSitterEditor(spec)


def _require_text(source: str, file: str) -> None:
    if "\x00" in source:
        raise EditError(UNSUPPORTED_FILE_TYPE, f"{file} looks binary (NUL byte); refusing to edit it as text")


def _load_language(spec: _Spec) -> Any:
    from tree_sitter import Language

    module = importlib.import_module(spec.module)
    return Language(getattr(module, spec.attribute)())


def _build_parser(language: Any) -> Any:
    from tree_sitter import Parser

    return Parser(language)


def _walk(node: Any) -> Any:
    yield node
    for child in node.named_children:
        yield from _walk(child)


def _node_text(_source: str, node: Any) -> str:
    return node.text.decode("utf-8")


def _child_field(node: Any, child_type: str, field: str) -> Any:
    for child in node.named_children:
        if child.type == child_type:
            return child.child_by_field_name(field)
    return None


def _qualname(source: str, node: Any, name: str, spec: _Spec) -> str:
    parts: list[str] = []
    current = node.parent
    while current is not None:
        owner = _owner_name(source, current, spec)
        if owner:
            parts.append(owner)
        current = current.parent
    if node.type == "method_declaration":
        receiver = _go_receiver(source, node)
        if receiver:
            parts.append(receiver)
    parts.reverse()
    return ".".join([*parts, name])


def _owner_name(source: str, node: Any, spec: _Spec) -> str:
    if node.type not in _OWNER_TYPES:
        return ""
    name_node = node.child_by_field_name("name")
    if name_node is not None:
        return _node_text(source, name_node).strip()
    if node.type == "impl_item":
        type_node = node.child_by_field_name("type")
        if type_node is not None:
            return _node_text(source, type_node).strip()
    return ""


def _go_receiver(source: str, node: Any) -> str:
    receiver = node.child_by_field_name("receiver")
    if receiver is None:
        return ""
    for child in _walk(receiver):
        if child.type in {"type_identifier", "qualified_type"}:
            return _node_text(source, child).strip().lstrip("*")
    return ""


def _refine_kind(node: Any, kind: str) -> str:
    if node.type == "function_item" and any(
        ancestor.type in {"impl_item", "trait_item"} for ancestor in _ancestors(node)
    ):
        return "method"
    return kind


def _ancestors(node: Any) -> Any:
    current = node.parent
    while current is not None:
        yield current
        current = current.parent


def _signature(source: str, node: Any) -> str:
    body = node.child_by_field_name("body")
    if body is not None:
        raw = source.encode("utf-8")[node.start_byte : body.start_byte].decode("utf-8").strip()
        if raw:
            return raw
    first = _node_text(source, node).splitlines()[0].strip()
    return first.split("{", 1)[0].rstrip() or _node_text(source, node).strip()


def _first_error(node: Any) -> Any:
    if node.type == "ERROR" or node.is_missing:
        return node
    for child in node.children:
        found = _first_error(child)
        if found is not None:
            return found
    return None
