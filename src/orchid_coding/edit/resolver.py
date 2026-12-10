"""Qualified-name resolution for Python source.

The resolver is an AST walk, never a text search: a triple-quoted string that
contains ``def`` cannot shadow a real definition. Qualified names use dots
(``Outer.Inner.method``); ``occurrence`` is 1-based and must be supplied when a
name is redefined, because guessing would edit the wrong definition.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass

from .ir import (
    ANCHOR_NOT_FOUND,
    INVALID_EDIT,
    EditError,
    SymbolAnchor,
    SymbolKind,
    sha256_text,
)
from .splice import character_column, split_lines

__all__ = ["ResolvedSymbol", "Symbol", "collect_symbols", "resolve"]

_KINDS = frozenset({"module", "type", "function", "method"})
_MAX_SUGGESTIONS = 5
_MAX_DISTANCE = 2
_Rejected = dict[tuple[str, SymbolKind], tuple[int, int, str]]


@dataclass(frozen=True, slots=True)
class Symbol:
    """One anchorable definition, in source order."""

    qualname: str
    kind: SymbolKind
    start_line: int
    end_line: int
    definition_line: int
    indent: str


@dataclass(frozen=True, slots=True)
class ResolvedSymbol:
    """A selected definition plus everything a splice needs."""

    qualname: str
    kind: SymbolKind
    occurrence: int
    total: int
    start_line: int
    end_line: int
    indent: str
    anchor_text: str

    @property
    def content_hash(self) -> str:
        return sha256_text(self.anchor_text)


def _scan(
    source: str,
    *,
    tree: ast.Module | None = None,
    filename: str = "<unknown>",
) -> tuple[tuple[Symbol, ...], _Rejected]:
    lines = split_lines(source)
    parsed = tree if tree is not None else parse_python(source, filename=filename)
    collector = _Collector(lines)
    collector.visit(parsed)
    symbols = sorted(collector.symbols, key=lambda symbol: (symbol.start_line, symbol.definition_line, symbol.qualname))
    return tuple(symbols), dict(collector.rejected)


def collect_symbols(source: str, *, tree: ast.Module | None = None, filename: str = "<unknown>") -> tuple[Symbol, ...]:
    """List every safely anchorable definition in source order."""

    symbols, _ = _scan(source, tree=tree, filename=filename)
    return symbols


def resolve(
    source: str,
    anchor: SymbolAnchor,
    *,
    tree: ast.Module | None = None,
    filename: str = "<unknown>",
) -> ResolvedSymbol:
    """Resolve ``anchor`` against ``source`` or raise a stable ``EditError``.

    A module anchor is the whole file, so its occurrence and line hints are
    ignored. A lambda assigned on a line that also holds other code is not
    anchorable: line splicing it would edit more than the model named.
    """

    _validate_anchor(anchor)
    parsed = tree if tree is not None else parse_python(source, filename=filename)
    lines = split_lines(source)

    if anchor.kind == "module":
        end_line = len(lines)
        return ResolvedSymbol(
            qualname="",
            kind="module",
            occurrence=1,
            total=1,
            start_line=1,
            end_line=end_line,
            indent="",
            anchor_text="".join(lines),
        )

    symbols, rejected = _scan(source, tree=parsed, filename=filename)
    all_matches = [symbol for symbol in symbols if symbol.qualname == anchor.symbol and symbol.kind == anchor.kind]
    if not all_matches:
        rejection = rejected.get((anchor.symbol, anchor.kind))
        if rejection is not None:
            line, column, reason = rejection
            raise EditError(
                INVALID_EDIT,
                f"cannot anchor {anchor.kind} {anchor.symbol!r} at line {line}, column {column + 1}: "
                f"{reason}; give the definition its own line and a single name",
                line=line,
                column=column + 1,
            )
        raise _not_found(anchor, symbols, filename)

    total = len(all_matches)
    noun = "definition" if total == 1 else "definitions"
    matches = all_matches
    if anchor.occurrence > 0:
        if anchor.occurrence > total:
            raise EditError(
                ANCHOR_NOT_FOUND,
                f"{anchor.symbol!r} has {total} {anchor.kind} {noun} in {filename}; "
                f"occurrence {anchor.occurrence} is out of range",
                line=matches[0].start_line,
            )
        symbol = matches[anchor.occurrence - 1]
        if not _contains_line(symbol, anchor):
            raise EditError(
                ANCHOR_NOT_FOUND,
                f"no {anchor.kind} {anchor.symbol!r} at lines {_line_label(anchor)} in {filename}",
                line=anchor.line_start,
            )
        occurrence = anchor.occurrence
    else:
        if anchor.line_start is not None or anchor.line_end is not None:
            located = _by_line(matches, anchor)
            if not located:
                raise EditError(
                    ANCHOR_NOT_FOUND,
                    f"no {anchor.kind} {anchor.symbol!r} at lines {_line_label(anchor)} in {filename}",
                    line=anchor.line_start,
                )
            matches = located
        if len(matches) > 1:
            candidates = ", ".join(
                f"occurrence {all_matches.index(candidate) + 1} at line {candidate.start_line}" for candidate in matches
            )
            raise EditError(
                ANCHOR_NOT_FOUND,
                f"{anchor.symbol!r} has {total} {anchor.kind} {noun} in {filename}; "
                f"pass occurrence=1..{total} ({candidates})",
                line=matches[0].start_line,
            )
        symbol = matches[0]
        occurrence = all_matches.index(symbol) + 1

    return ResolvedSymbol(
        qualname=symbol.qualname,
        kind=symbol.kind,
        occurrence=occurrence,
        total=total,
        start_line=symbol.start_line,
        end_line=symbol.end_line,
        indent=symbol.indent,
        anchor_text="".join(lines[symbol.start_line - 1 : symbol.end_line]),
    )


def parse_python(source: str, *, filename: str = "<unknown>") -> ast.Module:
    """Parse complete source, mapping ``SyntaxError`` and ``ValueError`` onto ``invalid_edit``."""

    try:
        return ast.parse(source, filename=filename)
    except SyntaxError as exc:
        raise EditError(
            INVALID_EDIT,
            f"cannot parse {filename}: {exc.msg}",
            line=exc.lineno,
            column=_column(exc.offset),
        ) from exc
    except ValueError as exc:
        # NUL bytes reach compile() as ValueError on 3.11/3.12; there is no source position.
        raise EditError(INVALID_EDIT, f"cannot parse {filename}: {exc}") from exc


class _Collector(ast.NodeVisitor):
    def __init__(self, lines: list[str]) -> None:
        self._lines = lines
        self._scopes: list[tuple[str, SymbolKind]] = []
        self.symbols: list[Symbol] = []
        self.rejected: _Rejected = {}

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._add(node, node.name, "type")
        self._scopes.append((node.name, "type"))
        for child in node.body:
            self.visit(child)
        self._scopes.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        kind: SymbolKind = "method" if self._scope_kind() == "type" else "function"
        self._add(node, node.name, kind)
        self._scopes.append((node.name, "function"))
        for child in node.body:
            self.visit(child)
        self._scopes.pop()

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        kind: SymbolKind = "method" if self._scope_kind() == "type" else "function"
        self._add(node, node.name, kind)
        self._scopes.append((node.name, "function"))
        for child in node.body:
            self.visit(child)
        self._scopes.pop()

    def visit_Assign(self, node: ast.Assign) -> None:
        if not isinstance(node.value, ast.Lambda):
            self.generic_visit(node)
            return
        if len(node.targets) != 1 or not isinstance(node.targets[0], ast.Name):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    self._reject(
                        self._qualname(target.id),
                        self._lambda_kind(),
                        node,
                        "has multiple assignment targets",
                    )
            return
        self._add_lambda(node, node.targets[0].id)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if isinstance(node.value, ast.Lambda) and isinstance(node.target, ast.Name):
            self._add_lambda(node, node.target.id)
        else:
            self.generic_visit(node)

    def visit_Lambda(self, _node: ast.Lambda) -> None:
        """A lambda is anchorable only through the name it is assigned to."""

    def _add_lambda(self, node: ast.Assign | ast.AnnAssign, name: str) -> None:
        kind = self._lambda_kind()
        qualname = self._qualname(name)
        line = _line_text(self._lines, node.lineno)
        column = character_column(line, node.col_offset)
        if line[:column].strip():
            self._reject(qualname, kind, node, "shares its line with code before it")
            return

        end_lineno = getattr(node, "end_lineno", None) or node.lineno
        end_offset = getattr(node, "end_col_offset", None)
        if end_offset is not None:
            end_line = _line_text(self._lines, end_lineno)
            remainder = end_line[character_column(end_line, end_offset) :].strip()
            if remainder and not remainder.startswith("#"):
                self._reject(qualname, kind, node, "shares its line with code after it")
                return
        self._add(node, name, kind)

    def _reject(self, qualname: str, kind: SymbolKind, node: ast.AST, reason: str) -> None:
        line = getattr(node, "lineno", 1)
        text = _line_text(self._lines, line)
        column = character_column(text, getattr(node, "col_offset", 0))
        self.rejected[(qualname, kind)] = (line, column, reason)

    def _lambda_kind(self) -> SymbolKind:
        return "method" if self._scope_kind() == "type" else "function"

    def _scope_kind(self) -> SymbolKind:
        return self._scopes[-1][1] if self._scopes else "module"

    def _qualname(self, name: str) -> str:
        return ".".join([scope for scope, _ in self._scopes] + [name])

    def _add(self, node: ast.AST, name: str, kind: SymbolKind) -> None:
        lineno = getattr(node, "lineno", 1)
        end_lineno = getattr(node, "end_lineno", None) or lineno
        decorators = getattr(node, "decorator_list", ())
        start_line = min([decorator.lineno for decorator in decorators] + [lineno])
        line = _line_text(self._lines, lineno)
        column = character_column(line, getattr(node, "col_offset", 0))
        indent = line[:column]
        if indent.strip():
            # A definition that starts after other code cannot be replaced by a line splice
            # without editing that code too, so it is refused instead of mis-anchored.
            self._reject(self._qualname(name), kind, node, "shares its line with code before it")
            return
        self.symbols.append(
            Symbol(
                qualname=self._qualname(name),
                kind=kind,
                start_line=start_line,
                end_line=end_lineno,
                definition_line=lineno,
                indent=indent,
            )
        )


def _validate_anchor(anchor: SymbolAnchor) -> None:
    if anchor.kind not in _KINDS:
        raise EditError(
            INVALID_EDIT, f"unknown symbol kind {anchor.kind!r}; accepted kinds: {', '.join(sorted(_KINDS))}"
        )
    if anchor.occurrence < 0:
        raise EditError(INVALID_EDIT, "occurrence must be zero (unspecified) or a positive 1-based index")
    for label, value in (("line_start", anchor.line_start), ("line_end", anchor.line_end)):
        if value is not None and value < 1:
            raise EditError(INVALID_EDIT, f"{label} must be a positive 1-based line number")
    if anchor.line_start is not None and anchor.line_end is not None and anchor.line_end < anchor.line_start:
        raise EditError(INVALID_EDIT, "line_end must not precede line_start")
    if anchor.kind == "module":
        if anchor.symbol:
            raise EditError(INVALID_EDIT, "a module anchor uses an empty symbol")
    elif not anchor.symbol:
        raise EditError(INVALID_EDIT, f"a {anchor.kind} anchor must name a qualified symbol")


def _by_line(symbols: list[Symbol], anchor: SymbolAnchor) -> list[Symbol]:
    if anchor.line_start is None and anchor.line_end is None:
        return symbols
    low = anchor.line_start if anchor.line_start is not None else anchor.line_end
    high = anchor.line_end if anchor.line_end is not None else low
    assert low is not None and high is not None
    return [symbol for symbol in symbols if symbol.start_line <= low and high <= symbol.end_line]


def _contains_line(symbol: Symbol, anchor: SymbolAnchor) -> bool:
    if anchor.line_start is None and anchor.line_end is None:
        return True
    low = anchor.line_start if anchor.line_start is not None else anchor.line_end
    high = anchor.line_end if anchor.line_end is not None else low
    assert low is not None and high is not None
    return symbol.start_line <= low and high <= symbol.end_line


def _not_found(anchor: SymbolAnchor, symbols: tuple[Symbol, ...], filename: str) -> EditError:
    same_name = [symbol for symbol in symbols if symbol.qualname == anchor.symbol]
    if same_name:
        kinds = ", ".join(sorted({symbol.kind for symbol in same_name}))
        return EditError(
            ANCHOR_NOT_FOUND,
            f"no {anchor.kind} {anchor.symbol!r} in {filename}; the name exists as {kinds} at "
            f"line {same_name[0].start_line}",
            line=same_name[0].start_line,
        )

    suggestions = _suggestions(anchor.symbol, symbols)
    suffix = f"; candidates: {suggestions}" if suggestions else ""
    return EditError(ANCHOR_NOT_FOUND, f"no {anchor.kind} {anchor.symbol!r} in {filename}{suffix}")


def _suggestions(name: str, symbols: tuple[Symbol, ...]) -> str:
    ranked: list[tuple[int, str, SymbolKind, int]] = []
    seen: set[tuple[str, SymbolKind]] = set()
    for symbol in symbols:
        key = (symbol.qualname, symbol.kind)
        if key in seen:
            continue
        distance = min(
            _distance(name.casefold(), symbol.qualname.casefold()),
            _distance(name.casefold(), symbol.qualname.rsplit(".", 1)[-1].casefold()),
        )
        if distance <= _MAX_DISTANCE:
            seen.add(key)
            ranked.append((distance, symbol.qualname, symbol.kind, symbol.start_line))
    ranked.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
    return ", ".join(f"{qualname} ({kind}, line {line})" for _, qualname, kind, line in ranked[:_MAX_SUGGESTIONS])


def _distance(left: str, right: str) -> int:
    if abs(len(left) - len(right)) > _MAX_DISTANCE:
        return _MAX_DISTANCE + 1
    previous = list(range(len(right) + 1))
    for row, left_char in enumerate(left, start=1):
        current = [row]
        for column, right_char in enumerate(right, start=1):
            current.append(
                min(
                    previous[column] + 1,
                    current[column - 1] + 1,
                    previous[column - 1] + (left_char != right_char),
                )
            )
        if min(current) > _MAX_DISTANCE:
            return _MAX_DISTANCE + 1
        previous = current
    return previous[-1]


def _line_text(lines: list[str], lineno: int) -> str:
    if not 1 <= lineno <= len(lines):
        return ""
    return lines[lineno - 1].removesuffix("\n").removesuffix("\r")


def _line_label(anchor: SymbolAnchor) -> str:
    if anchor.line_start is None and anchor.line_end is None:
        return "<unspecified>"
    return f"{anchor.line_start or '?'}..{anchor.line_end or anchor.line_start}"


def _column(offset: int | None) -> int | None:
    if offset is None or offset < 1:
        return None
    return offset
