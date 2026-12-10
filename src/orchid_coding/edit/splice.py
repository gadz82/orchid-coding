"""Line arithmetic and re-indentation for emitted edit text.

The module deliberately knows nothing about syntax trees: a backend resolves a
span, and this module turns the emitted text into bytes that fit that span.
Splitting on the three newline forms Python accepts matches the line numbers its
AST reports; other Unicode line separators stay inside their line.
"""

from __future__ import annotations

from dataclasses import dataclass

from .ir import INVALID_EDIT, EditError, SymbolEdit

__all__ = ["Span", "character_column", "reindent", "splice", "split_lines"]

_OPS = frozenset({"replace", "insert_before", "insert_after", "delete", "append_module"})


@dataclass(frozen=True, slots=True)
class Span:
    """The anchor's extent, inclusive and 1-based; ``indent`` is characters."""

    start_line: int
    end_line: int
    indent: str = ""


def split_lines(text: str) -> list[str]:
    """Split on ``\n``, ``\r\n`` and lone ``\r``, keeping terminators.

    Python's tokenizer treats all three as line endings, so the line numbers the
    AST reports stay aligned with this list.
    """

    if not text:
        return []
    lines: list[str] = []
    start = 0
    index = 0
    while index < len(text):
        char = text[index]
        if char == "\r":
            if index + 1 < len(text) and text[index + 1] == "\n":
                lines.append(text[start : index + 2])
                index += 2
            else:
                lines.append(text[start : index + 1])
                index += 1
            start = index
        elif char == "\n":
            lines.append(text[start : index + 1])
            index += 1
            start = index
        else:
            index += 1
    if start < len(text):
        lines.append(text[start:])
    return lines


def character_column(line: str, byte_offset: int) -> int:
    """Convert an AST UTF-8 byte ``col_offset`` into a character index."""

    if byte_offset <= 0:
        return 0
    data = line.encode("utf-8")
    if byte_offset >= len(data):
        return len(line)
    # A byte offset inside a multi-byte character cannot name a character; use the
    # longest valid prefix rather than shifting the splice by one.
    return len(data[:byte_offset].decode("utf-8", errors="ignore"))


def reindent(text: str, indent: str) -> str:
    """Move emitted text to ``indent``, stripping the first line's own prefix.

    Emitted ``\r\n`` and lone ``\r`` endings are normalized to ``\n`` here; the
    splicer re-applies the target span's terminator, so this normalization is
    deliberate rather than a silent corruption of the file. Text copied from the
    file already carries the anchor indent on every line; adding it again would
    double the nesting. Detect that common prefix and remove it before
    re-applying, so self-replacement is byte-identical.
    """

    normalized = _normalize_newlines(text)
    lines = normalized.split("\n")
    populated = [line for line in lines if line.strip()]
    if indent and populated and all(line.startswith(indent) for line in populated):
        lines = [line[len(indent) :] if line.startswith(indent) and line.strip() else line for line in lines]

    stripped_first = False
    adjusted: list[str] = []
    for line in lines:
        if not stripped_first and line.strip():
            line = line.lstrip(" \t")
            stripped_first = True
        adjusted.append(indent + line if line.strip() else line)
    return "\n".join(adjusted)


def splice(source: str, edit: SymbolEdit, span: Span) -> str:
    """Return the complete new source for one edit, or raise ``invalid_edit``."""

    op = edit.op
    if op not in _OPS:
        raise EditError(INVALID_EDIT, f"unknown edit op {op!r}; accepted ops: {', '.join(sorted(_OPS))}")
    if op == "delete":
        if edit.new_text:
            raise EditError(INVALID_EDIT, "a delete edit carries no new_text")
    elif not edit.new_text:
        raise EditError(INVALID_EDIT, f"op {op!r} requires non-empty new_text")

    if span.start_line < 1 or span.end_line < 0:
        raise EditError(INVALID_EDIT, f"invalid span {span.start_line}..{span.end_line}")

    lines = split_lines(source)
    if op == "replace":
        return _replace(source, lines, edit, span)
    if op == "delete":
        return _delete(lines, edit, span)
    if op == "insert_before":
        return _insert_before(lines, edit, span)
    if op == "insert_after":
        return _insert_after(lines, edit, span)
    return _append(source, edit, span)


def _replace(_source: str, lines: list[str], edit: SymbolEdit, span: Span) -> str:
    block, block_trailing = _block(edit.new_text, span.indent)
    newline = _newline_for(lines, span.start_line - 1)
    body = newline.join(block)

    if not lines:
        if span.start_line != 1 or span.end_line != 0:
            raise _outside(span, 0)
        return (body + newline) if block_trailing else body

    _require_span(span, len(lines))
    _require_uniform_endings(lines, span)
    terminal = block_trailing or span.end_line < len(lines) or _has_terminator(lines[span.end_line - 1])
    if terminal:
        body += newline
    return "".join(lines[: span.start_line - 1]) + body + "".join(lines[span.end_line :])


def _delete(lines: list[str], _edit: SymbolEdit, span: Span) -> str:
    if not lines:
        if span.start_line != 1 or span.end_line != 0:
            raise _outside(span, 0)
        return ""

    _require_span(span, len(lines))
    end = span.end_line
    # Deletion re-emits nothing, so mixed terminators inside the span cannot be normalized.
    # A definition is followed by its separating blank line in the common layout;
    # taking at most one keeps the surrounding structure intact.
    if end < len(lines) and not lines[end].strip():
        end += 1
    return "".join(lines[: span.start_line - 1]) + "".join(lines[end:])


def _insert_before(lines: list[str], edit: SymbolEdit, span: Span) -> str:
    block, _ = _block(edit.new_text, span.indent)
    newline = _newline_for(lines, span.start_line - 1)
    body = newline.join(block) + newline
    if not lines:
        if span.start_line != 1:
            raise _outside(span, 0)
        return body

    if not 1 <= span.start_line <= len(lines):
        raise _outside(span, len(lines))
    index = span.start_line - 1
    return "".join(lines[:index]) + body + "".join(lines[index:])


def _insert_after(lines: list[str], edit: SymbolEdit, span: Span) -> str:
    block, block_trailing = _block(edit.new_text, span.indent)
    newline = _newline_for(lines, span.end_line - 1)
    body = newline.join(block)
    if not lines:
        if span.end_line != 0:
            raise _outside(span, 0)
        return body + newline

    if not 1 <= span.end_line <= len(lines):
        raise _outside(span, len(lines))
    prefix = "".join(lines[: span.end_line])
    suffix = "".join(lines[span.end_line :])
    if span.end_line == len(lines) and not _has_terminator(lines[-1]):
        # The file had no final newline; keep that style unless the payload asked for one.
        return prefix + newline + body + (newline if block_trailing else "")
    return prefix + body + newline + suffix


def _append(source: str, edit: SymbolEdit, _span: Span) -> str:
    block, _ = _block(edit.new_text, "")
    newline = _newline_for(split_lines(source), -1)
    body = newline.join(block)
    separator = newline if source and not _has_terminator(source) else ""
    return source + separator + body + newline


def _block(text: str, indent: str) -> tuple[list[str], bool]:
    normalized = _normalize_newlines(reindent(text, indent))
    trailing = normalized.endswith("\n")
    if trailing:
        normalized = normalized[:-1]
    return normalized.split("\n"), trailing


def _require_span(span: Span, total: int) -> None:
    if span.start_line < 1 or span.start_line > total or span.end_line < span.start_line:
        raise _outside(span, total)
    if span.end_line > total:
        raise _outside(span, total)


def _require_uniform_endings(lines: list[str], span: Span) -> None:
    endings = {_line_ending(line) for line in lines[span.start_line - 1 : span.end_line]}
    endings.discard("")
    if len(endings) > 1:
        rendered = ", ".join(sorted(repr(ending) for ending in endings))
        raise EditError(
            INVALID_EDIT,
            f"the span {span.start_line}..{span.end_line} mixes line endings ({rendered}); refusing to normalize them",
        )


def _line_ending(line: str) -> str:
    if line.endswith("\r\n"):
        return "\r\n"
    if line.endswith("\n"):
        return "\n"
    if line.endswith("\r"):
        return "\r"
    return ""


def _outside(span: Span, total: int) -> EditError:
    return EditError(INVALID_EDIT, f"span {span.start_line}..{span.end_line} is outside a {total}-line file")


def _newline_for(lines: list[str], index: int) -> str:
    # The anchor's own line decides the style so a mixed-ending file keeps its local convention.
    if lines:
        ending = _line_ending(lines[max(0, min(index, len(lines) - 1))])
        if ending:
            return ending
    return "\n"


def _has_terminator(text: str) -> bool:
    return text.endswith(("\n", "\r"))


def _normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")
