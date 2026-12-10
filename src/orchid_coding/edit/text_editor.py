"""The universal, hash-guarded line backend for files without a symbol parser.

The backend is deliberately lexical: it resolves an explicit line range, or the
literal text named by the anchor, and never infers a block boundary. It splices
the emitted text verbatim: no re-indentation, no newline normalization and no
blank-line trimming. ``content_hash`` covers the old range and is verified by
the applier, which owns the file. The per-language checks are guards, not
parsers, and the backend fails closed when it sees a construct it cannot scan.
"""

from __future__ import annotations

import json
import os
from pathlib import PurePath
from typing import Final

from .ir import (
    ANCHOR_NOT_FOUND,
    INVALID_EDIT,
    EditError,
    SymbolEdit,
)
from .registry import UNSUPPORTED_ENCODING, UNSUPPORTED_FILE_TYPE
from .splice import split_lines

__all__ = ["TextEditor", "decode_source", "read_source"]

_OPS = frozenset({"replace", "insert_before", "insert_after", "delete", "append_module"})
_KINDS = frozenset({"module", "type", "function", "method"})
_BINARY_PROBE_BYTES: Final = 8192

_JSON_EXTENSIONS = frozenset({".json"})
_YAML_EXTENSIONS = frozenset({".yaml", ".yml"})
_JAVASCRIPT_EXTENSIONS = frozenset({".js", ".mjs", ".cjs", ".jsx", ".ts", ".mts", ".cts", ".tsx"})
_C_LIKE_EXTENSIONS = frozenset(
    {
        ".c",
        ".h",
        ".cc",
        ".cp",
        ".cpp",
        ".cxx",
        ".c++",
        ".hh",
        ".hpp",
        ".hxx",
        ".h++",
        ".cs",
        ".java",
        ".js",
        ".mjs",
        ".cjs",
        ".jsx",
        ".ts",
        ".mts",
        ".cts",
        ".tsx",
        ".rs",
        ".go",
        ".swift",
        ".kt",
        ".kts",
        ".scala",
        ".sc",
        ".php",
        ".dart",
        ".mm",
        ".css",
        ".scss",
        ".less",
        ".zig",
        ".sol",
    }
)
_PYTHON_LIKE_EXTENSIONS = frozenset({".py", ".pyi", ".pyw", ".pyx", ".pxd"})
_NESTED_COMMENT_EXTENSIONS = frozenset({".rs", ".swift", ".kt", ".kts", ".scala", ".sc", ".dart"})
_CXX_RAW_STRING_EXTENSIONS = frozenset(
    {".h", ".cc", ".cp", ".cpp", ".cxx", ".c++", ".hh", ".hpp", ".hxx", ".h++", ".mm"}
)
_SINGLE_QUOTE_STRING_EXTENSIONS = frozenset({".php", ".css", ".scss", ".less", ".dart", ".sol"})
_BACKTICK_STRING_EXTENSIONS = frozenset({".php", ".go"})

_JS_REGEX_KEYWORDS = frozenset(
    {
        "return",
        "case",
        "typeof",
        "instanceof",
        "delete",
        "void",
        "throw",
        "new",
        "in",
        "of",
        "yield",
        "await",
        "else",
        "do",
    }
)
_JS_REGEX_PRECEDING = frozenset("([{,;:=!?&|+-*/%^~<>")
_OPERAND_END_CHARS = frozenset({")", "]", "}", '"', "'", "`"})


def read_source(path: str | os.PathLike[str], *, probe_bytes: int = _BINARY_PROBE_BYTES) -> str:
    """Read a UTF-8 source file, refusing a binary prefix before the rest is read."""

    label = os.fspath(path)
    try:
        with open(path, "rb") as handle:
            head = handle.read(probe_bytes)
            if b"\x00" in head:
                raise EditError(
                    UNSUPPORTED_FILE_TYPE,
                    f"{label} looks binary (NUL byte in the first {len(head)} bytes); refusing to edit it as text",
                )
            data = head + handle.read()
    except (OSError, ValueError) as exc:
        raise EditError(INVALID_EDIT, f"{label} could not be read: {exc}") from exc
    return decode_source(data, label)


def decode_source(data: bytes, file: str = "<memory>") -> str:
    """Decode UTF-8 bytes or raise a typed error for binary and unsupported encodings."""

    if b"\x00" in data:
        raise EditError(UNSUPPORTED_FILE_TYPE, f"{file} looks binary (NUL byte); refusing to edit it as text")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise EditError(
            UNSUPPORTED_ENCODING,
            f"{file} is not valid UTF-8 (byte {exc.start}); refusing to edit it as text",
        ) from exc


class TextEditor:
    """Resolve a line range or literal selector, splice and validate without a parser."""

    name = "text"

    def anchor_text(self, source: str, edit: SymbolEdit, file: str = "<memory>") -> str:
        """Return the exact current bytes of the resolved span."""

        self._validate_anchor(edit)
        _require_text(source, file)
        lines = split_lines(source)
        start, end = self._resolve_span(lines, edit, file)
        return _range_text(lines, start, end)

    def apply(self, source: str, edit: SymbolEdit, file: str = "<memory>") -> str:
        """Return the complete new source, or raise ``EditError`` with a position."""

        self._validate_edit(edit)
        _require_text(source, file)
        lines = split_lines(source)
        start, end = self._resolve_span(lines, edit, file)
        new_source = _splice(source, lines, start, end, edit)
        self.validate(new_source, file)
        return new_source

    def validate(self, source: str, file: str = "<memory>") -> None:
        """Run the cheap invariant for the file's extension, if it has one."""

        _require_text(source, file)
        suffix = _suffix(file)
        if suffix in _JSON_EXTENSIONS:
            _validate_json(source, file)
        elif suffix in _YAML_EXTENSIONS:
            _validate_yaml(source, file)
        elif suffix in _C_LIKE_EXTENSIONS:
            if suffix in _JAVASCRIPT_EXTENSIONS:
                _scan_javascript(source, file)
            else:
                _scan_brace_language(source, file)
        elif suffix in _PYTHON_LIKE_EXTENSIONS:
            _validate_indentation(source, file)

    def _resolve_span(self, lines: list[str], edit: SymbolEdit, file: str) -> tuple[int, int]:
        anchor = edit.anchor
        if anchor.kind == "module":
            return 1, len(lines)

        start = anchor.line_start if anchor.line_start is not None else anchor.line_end
        end = anchor.line_end if anchor.line_end is not None else anchor.line_start
        if start is not None and end is not None:
            if end > len(lines):
                raise EditError(
                    ANCHOR_NOT_FOUND,
                    f"lines {start}..{end} are outside {file} ({len(lines)} line(s))",
                    line=start,
                )
            return start, end

        matches = [number for number, line in enumerate(lines, start=1) if anchor.symbol in line]
        if not matches:
            raise EditError(ANCHOR_NOT_FOUND, f"literal selector {anchor.symbol!r} does not occur in {file}")
        if len(matches) > 1:
            candidates = ", ".join(f"line {line}" for line in matches)
            raise EditError(
                ANCHOR_NOT_FOUND,
                f"literal selector {anchor.symbol!r} occurs on {len(matches)} lines in {file} ({candidates}); "
                "occurrence cannot bind the position reliably, pass line_start/line_end instead",
                line=matches[0],
            )
        if anchor.occurrence > 1:
            raise EditError(
                ANCHOR_NOT_FOUND,
                f"literal selector {anchor.symbol!r} occurs on 1 line in {file}; "
                f"occurrence {anchor.occurrence} is out of range",
                line=matches[0],
            )
        return matches[0], matches[0]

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
        elif not anchor.symbol and anchor.line_start is None and anchor.line_end is None:
            raise EditError(
                INVALID_EDIT,
                f"a {anchor.kind} anchor must name a literal symbol or an explicit line range",
            )
        if edit.op == "append_module" and (anchor.kind != "module" or anchor.symbol):
            raise EditError(INVALID_EDIT, "append_module requires a module anchor with an empty symbol")


def _require_text(source: str, file: str) -> None:
    if "\x00" in source:
        raise EditError(UNSUPPORTED_FILE_TYPE, f"{file} looks binary (NUL byte); refusing to edit it as text")
    try:
        source.encode("utf-8")
    except UnicodeEncodeError as exc:
        line = source.count("\n", 0, exc.start) + 1
        column = exc.start - source.rfind("\n", 0, exc.start)
        raise EditError(
            INVALID_EDIT,
            f"{file} contains text that cannot be encoded as UTF-8 at line {line}, column {column}: {exc.reason}",
            line=line,
            column=column,
        ) from exc


def _splice(source: str, lines: list[str], start: int, end: int, edit: SymbolEdit) -> str:
    prefix = "".join(lines[: start - 1])
    suffix = "".join(lines[end:])
    if edit.op == "replace":
        return prefix + edit.new_text + suffix
    if edit.op == "delete":
        return prefix + suffix
    if edit.op == "insert_before":
        return prefix + edit.new_text + "".join(lines[start - 1 :])
    if edit.op == "insert_after":
        return "".join(lines[:end]) + edit.new_text + suffix
    return source + edit.new_text


def _range_text(lines: list[str], start: int, end: int) -> str:
    if not lines:
        return ""
    return "".join(lines[start - 1 : end])


def _suffix(file: str) -> str:
    return PurePath(file).suffix.lower()


def _validate_json(source: str, file: str) -> None:
    try:
        json.loads(source.removeprefix("\ufeff"), parse_constant=_reject_json_constant)
    except json.JSONDecodeError as exc:
        raise EditError(
            INVALID_EDIT,
            f"cannot parse {file} as JSON: {exc.msg}",
            line=exc.lineno,
            column=exc.colno,
        ) from exc
    except ValueError as exc:
        raise EditError(INVALID_EDIT, f"cannot parse {file} as JSON: {exc}") from exc


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"{value} is not valid JSON")


def _validate_yaml(source: str, file: str) -> None:
    try:
        import yaml
    except ImportError as exc:
        raise EditError(INVALID_EDIT, f"cannot validate {file} as YAML: PyYAML is not installed") from exc
    try:
        # Composing only accepts multi-document streams and custom tags without
        # constructing Python objects; construction is what rejects both.
        list(yaml.compose_all(source))
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        problem = getattr(exc, "problem", None) or str(exc)
        raise EditError(
            INVALID_EDIT,
            f"cannot parse {file} as YAML: {problem}",
            line=mark.line + 1 if mark is not None else None,
            column=mark.column + 1 if mark is not None else None,
        ) from exc


def _scan_brace_language(source: str, file: str) -> None:
    suffix = _suffix(file)
    depth = 0
    index = 0
    line = 1
    length = len(source)
    while index < length:
        char = source[index]
        if char == "\n":
            line += 1
            index += 1
        elif char == "/" and index + 1 < length and source[index + 1] == "/":
            newline = source.find("\n", index + 2)
            index = length if newline < 0 else newline
        elif char == "/" and index + 1 < length and source[index + 1] == "*":
            index, line = _skip_block_comment(
                source,
                index,
                line,
                file,
                nested=suffix in _NESTED_COMMENT_EXTENSIONS,
            )
        elif suffix == ".rs" and char in "bcr":
            raw_end = _rust_raw_end(source, index, line, file)
            if raw_end is None:
                index += 1
            else:
                line += source.count("\n", index, raw_end)
                index = raw_end
        elif suffix in _CXX_RAW_STRING_EXTENSIONS and char == "R":
            raw_end = _cxx_raw_end(source, index, line, file)
            if raw_end is None:
                index += 1
            else:
                line += source.count("\n", index, raw_end)
                index = raw_end
        elif char == '"':
            index, line = _skip_quoted(source, index, '"', line, file, "string")
        elif char == "`" and suffix in _BACKTICK_STRING_EXTENSIONS:
            index, line = _skip_quoted(source, index, "`", line, file, "template string")
        elif char == "'" and suffix in _SINGLE_QUOTE_STRING_EXTENSIONS:
            index, line = _skip_quoted(source, index, "'", line, file, "string")
        elif char == "'":
            close = _char_literal_end(source, index)
            index = index + 1 if close is None else close
        elif char == "{":
            depth += 1
            index += 1
        elif char == "}":
            depth -= 1
            if depth < 0:
                raise EditError(
                    INVALID_EDIT,
                    f"cannot validate {file}: unbalanced closing brace at line {line}",
                    line=line,
                )
            index += 1
        else:
            index += 1
    if depth > 0:
        raise EditError(
            INVALID_EDIT,
            f"cannot validate {file}: {depth} unclosed brace(s) at end of file",
            line=line,
        )


class _JSXFallback(Exception):
    """A speculative JSX parse that should be retried as a comparison."""


class _JSScanner:
    """A small state machine for JavaScript, TypeScript and JSX source.

    CODE is the only state that counts ``()[]{}``. Template expressions and JSX
    expressions re-enter CODE through sentinels on the bracket stack; comments,
    strings, templates, regexes, JSX tags and JSX text are skipped. JSX is tried
    speculatively from an expression position and falls back to a comparison
    operator when the source is not JSX, such as a TypeScript generic arrow.
    """

    def __init__(self, source: str, file: str) -> None:
        self.source = source
        self.file = file
        self.index = 0
        self.line = 1
        self.brackets: list[tuple[str, int]] = []
        self.previous = ""
        self.previous_word = ""

    def scan(self) -> None:
        self._scan_code()
        if self.brackets:
            opener, opener_line = self.brackets[-1]
            if opener == "template":
                raise self._error("a template expression is not closed", opener_line)
            if opener == "jsx":
                raise self._error("a JSX expression is not closed", opener_line)
            raise self._error(f"unclosed {opener!r}", opener_line)

    def _error(self, detail: str, line: int | None = None) -> EditError:
        return EditError(INVALID_EDIT, f"cannot validate {self.file}: {detail}", line=line)

    def _scan_code(self) -> None:
        source = self.source
        length = len(source)
        while self.index < length:
            char = source[self.index]
            if char == "\n":
                self.line += 1
                self.index += 1
                continue
            if char in " \t\r\f\v":
                self.index += 1
                continue
            if char == "/" and self.index + 1 < length:
                following = source[self.index + 1]
                if following == "/":
                    newline = source.find("\n", self.index + 2)
                    self.index = length if newline < 0 else newline
                    continue
                if following == "*":
                    self.index, self.line = _skip_block_comment(source, self.index, self.line, self.file, nested=False)
                    continue
            if char == "/":
                if _can_start_expression(self.previous, self.previous_word):
                    end = _regex_end(source, self.index)
                    if end is not None:
                        self.index = end
                        self.previous = "0"
                        self.previous_word = ""
                        continue
                if self.index + 1 < length and source[self.index + 1] == "=":
                    self.index += 2
                    self.previous = "="
                    self.previous_word = ""
                    continue
                self.index += 1
                self.previous = "/"
                self.previous_word = ""
                continue
            if char == "<" and _can_start_expression(self.previous, self.previous_word):
                self._try_jsx()
                continue
            if char in "'\"":
                self._skip_string(char)
                self.previous = char
                self.previous_word = ""
                continue
            if char == "`":
                self._skip_template()
                self.previous = "`"
                self.previous_word = ""
                continue
            if char in "([{":
                self.brackets.append((char, self.line))
                self.previous = char
                self.previous_word = ""
                self.index += 1
                continue
            if char in ")]":
                self._close_bracket(char)
                self.previous = char
                self.previous_word = ""
                self.index += 1
                continue
            if char == "}":
                if self.brackets and self.brackets[-1][0] in {"template", "jsx"}:
                    self.brackets.pop()
                    self.index += 1
                    return
                self._close_bracket(char)
                self.previous = char
                self.previous_word = ""
                self.index += 1
                continue
            if char.isdigit() or (char == "." and self.index + 1 < length and source[self.index + 1].isdigit()):
                self._skip_number()
                self.previous = "0"
                self.previous_word = ""
                continue
            if char.isalpha() or char in "_$":
                self._skip_identifier()
                continue
            if char in "+-" and self.index + 1 < length and source[self.index + 1] == char:
                postfix = _is_operand_end(self.previous)
                self.index += 2
                self.previous = "0" if postfix else char
                self.previous_word = ""
                continue
            if char == "!":
                if self.index + 1 < length and source[self.index + 1] == "=":
                    self.index += 2
                    self.previous = "="
                    self.previous_word = ""
                    continue
                if _is_operand_end(self.previous):
                    # A TypeScript non-null assertion keeps the operand before a slash.
                    self.index += 1
                    self.previous = "0"
                    self.previous_word = ""
                    continue
                self.index += 1
                self.previous = "!"
                self.previous_word = ""
                continue
            self.previous = char
            self.previous_word = ""
            self.index += 1

    def _try_jsx(self) -> None:
        checkpoint = (self.index, self.line, list(self.brackets), self.previous, self.previous_word)
        depth = len(self.brackets)
        try:
            self._scan_jsx_element()
            if len(self.brackets) != depth:
                raise _JSXFallback
        except (_JSXFallback, EditError):
            self.index = checkpoint[0]
            self.line = checkpoint[1]
            self.brackets = list(checkpoint[2])
            self.previous = checkpoint[3]
            self.previous_word = checkpoint[4]
            self.index += 1
            self.previous = "<"
            self.previous_word = ""
            return
        self.previous = "0"
        self.previous_word = ""

    def _close_bracket(self, char: str) -> None:
        expected = {")": "(", "]": "[", "}": "{"}[char]
        if not self.brackets:
            raise self._error(f"unbalanced closing {char!r}", self.line)
        opener, opener_line = self.brackets.pop()
        if opener != expected:
            raise self._error(
                f"{char!r} at line {self.line} closes {opener!r} opened at line {opener_line}",
                self.line,
            )

    def _skip_string(self, quote: str) -> None:
        start_line = self.line
        self.index += 1
        while self.index < len(self.source):
            char = self.source[self.index]
            if char == "\\":
                self.index += 2
                continue
            if char == quote:
                self.index += 1
                return
            if char == "\n":
                self.line += 1
            self.index += 1
        raise self._error(f"a string starting at line {start_line} is not closed", start_line)

    def _skip_template(self) -> None:
        start_line = self.line
        self.index += 1
        while self.index < len(self.source):
            char = self.source[self.index]
            if char == "\\":
                self.index += 2
                continue
            if char == "`":
                self.index += 1
                return
            if char == "$" and self.index + 1 < len(self.source) and self.source[self.index + 1] == "{":
                self.index += 2
                self.brackets.append(("template", self.line))
                previous, previous_word = self.previous, self.previous_word
                self.previous = ""
                self.previous_word = ""
                self._scan_code()
                self.previous, self.previous_word = previous, previous_word
                continue
            if char == "\n":
                self.line += 1
            self.index += 1
        raise self._error(f"a template string starting at line {start_line} is not closed", start_line)

    def _skip_number(self) -> None:
        source = self.source
        length = len(source)
        index = self.index
        if source[index] == "0" and index + 1 < length and source[index + 1] in "xXbBoO":
            index += 2
            while index < length and (source[index].isalnum() or source[index] == "_"):
                index += 1
        else:
            while index < length and (source[index].isdigit() or source[index] == "_"):
                index += 1
            if index < length and source[index] == ".":
                index += 1
                while index < length and (source[index].isdigit() or source[index] == "_"):
                    index += 1
            if index < length and source[index] in "eE":
                exponent = index + 1
                if exponent < length and source[exponent] in "+-":
                    exponent += 1
                digits = exponent
                while exponent < length and source[exponent].isdigit():
                    exponent += 1
                if exponent > digits:
                    index = exponent
        if index < length and source[index] == "n":
            index += 1
        self.index = index

    def _skip_identifier(self) -> None:
        source = self.source
        length = len(source)
        start = self.index
        while self.index < length and (source[self.index].isalnum() or source[self.index] in "_$"):
            self.index += 1
        word = source[start : self.index]
        after_dot = self.previous == "."
        self.previous = source[self.index - 1]
        self.previous_word = "" if after_dot else word

    # --- JSX ---
    def _scan_jsx_element(self) -> None:
        source = self.source
        length = len(source)
        self.index += 1
        if self.index >= length:
            raise _JSXFallback
        if source[self.index] == ">":
            self.index += 1
            self._scan_jsx_children()
            return
        if source[self.index] == "/":
            raise _JSXFallback
        self._read_tag_name(required=True)
        self._scan_jsx_tag_tail()

    def _read_tag_name(self, *, required: bool) -> str:
        source = self.source
        length = len(source)
        start = self.index
        if start >= length or not (source[start].isalpha() or source[start] in "_$"):
            if required:
                raise _JSXFallback
            return ""
        while self.index < length and (source[self.index].isalnum() or source[self.index] in "_$.:-"):
            self.index += 1
        return source[start : self.index]

    def _scan_jsx_tag_tail(self) -> None:
        source = self.source
        length = len(source)
        while self.index < length:
            char = source[self.index]
            if char == "\n":
                self.line += 1
                self.index += 1
                continue
            if char in " \t\r\f\v":
                self.index += 1
                continue
            if char == ">":
                self.index += 1
                self._scan_jsx_children()
                return
            if char == "/" and self.index + 1 < length and source[self.index + 1] == ">":
                self.index += 2
                return
            if char == "{":
                self.index += 1
                self.brackets.append(("jsx", self.line))
                previous, previous_word = self.previous, self.previous_word
                self.previous = ""
                self.previous_word = ""
                self._scan_code()
                self.previous, self.previous_word = previous, previous_word
                continue
            if char in "\"'":
                self._skip_jsx_attribute_string(char)
                continue
            self.index += 1
        raise _JSXFallback

    def _skip_jsx_attribute_string(self, quote: str) -> None:
        # JSX attribute strings have no backslash escapes, so the first matching
        # quote closes them even after a literal backslash.
        self.index += 1
        while self.index < len(self.source):
            char = self.source[self.index]
            if char == quote:
                self.index += 1
                return
            if char == "\n":
                self.line += 1
            self.index += 1
        raise _JSXFallback

    def _scan_jsx_children(self) -> None:
        source = self.source
        length = len(source)
        while self.index < length:
            char = source[self.index]
            if char == "\n":
                self.line += 1
                self.index += 1
                continue
            if char == "{":
                self.index += 1
                self.brackets.append(("jsx", self.line))
                previous, previous_word = self.previous, self.previous_word
                self.previous = ""
                self.previous_word = ""
                self._scan_code()
                self.previous, self.previous_word = previous, previous_word
                continue
            if char == "<":
                if self.index + 1 < length and source[self.index + 1] == "/":
                    self.index += 2
                    self._read_tag_name(required=False)
                    self._skip_jsx_space()
                    if self.index >= length or source[self.index] != ">":
                        raise _JSXFallback
                    self.index += 1
                    return
                self._scan_jsx_element()
                continue
            # JSX text: quotes, comments, URLs and apostrophes are data.
            self.index += 1
        raise _JSXFallback

    def _skip_jsx_space(self) -> None:
        source = self.source
        length = len(source)
        while self.index < length and source[self.index] in " \t\r\n":
            if source[self.index] == "\n":
                self.line += 1
            self.index += 1


def _scan_javascript(source: str, file: str) -> None:
    _JSScanner(source, file).scan()


def _can_start_expression(previous: str, previous_word: str) -> bool:
    if previous_word in _JS_REGEX_KEYWORDS:
        return True
    if not previous:
        return True
    return previous in _JS_REGEX_PRECEDING


def _is_operand_end(previous: str) -> bool:
    if previous in _OPERAND_END_CHARS:
        return True
    if previous == "0":
        return True
    return bool(previous) and (previous.isalnum() or previous in "_$")


def _skip_block_comment(
    source: str,
    start: int,
    line: int,
    file: str,
    *,
    nested: bool,
) -> tuple[int, int]:
    start_line = line
    depth = 1
    index = start + 2
    length = len(source)
    while index < length:
        if nested and source.startswith("/*", index):
            depth += 1
            index += 2
            continue
        if source.startswith("*/", index):
            depth -= 1
            index += 2
            if depth == 0:
                return index, line
            continue
        if source[index] == "\n":
            line += 1
        index += 1
    raise EditError(
        INVALID_EDIT,
        f"cannot validate {file}: block comment starting at line {start_line} is not closed",
        line=start_line,
    )


def _rust_raw_end(source: str, start: int, line: int, file: str) -> int | None:
    index = start
    if source[index] in "bc":
        index += 1
        if index >= len(source) or source[index] != "r":
            return None
    if source[index] != "r":
        return None
    index += 1
    hashes = 0
    while index < len(source) and source[index] == "#":
        hashes += 1
        index += 1
    if index >= len(source) or source[index] != '"':
        return None
    delimiter = '"' + "#" * hashes
    end = source.find(delimiter, index + 1)
    if end < 0:
        raise EditError(
            INVALID_EDIT,
            f"cannot validate {file}: raw string starting at line {line} is not closed",
            line=line,
        )
    return end + len(delimiter)


def _cxx_raw_end(source: str, start: int, line: int, file: str) -> int | None:
    if not source.startswith('R"', start):
        return None
    index = start + 2
    delimiter_start = index
    length = len(source)
    while index < length and source[index] != "(":
        if source[index] in " \t\r\n\\()" or index - delimiter_start >= 16:
            raise EditError(
                INVALID_EDIT,
                f"cannot validate {file}: malformed C++ raw string at line {line}",
                line=line,
            )
        index += 1
    if index >= length:
        raise EditError(
            INVALID_EDIT,
            f"cannot validate {file}: malformed C++ raw string at line {line}",
            line=line,
        )
    delimiter = source[delimiter_start:index]
    closing = ")" + delimiter + '"'
    end = source.find(closing, index + 1)
    if end < 0:
        raise EditError(
            INVALID_EDIT,
            f"cannot validate {file}: C++ raw string starting at line {line} is not closed",
            line=line,
        )
    return end + len(closing)


def _regex_end(source: str, start: int) -> int | None:
    index = start + 1
    in_class = False
    length = len(source)
    while index < length:
        char = source[index]
        if char == "\\":
            index += 2
            continue
        if char == "\n":
            return None
        if char == "[":
            in_class = True
        elif char == "]":
            in_class = False
        elif char == "/" and not in_class:
            return index + 1
        index += 1
    return None


def _skip_quoted(source: str, start: int, quote: str, line: int, file: str, kind: str) -> tuple[int, int]:
    start_line = line
    index = start + 1
    length = len(source)
    while index < length:
        char = source[index]
        if char == "\\":
            index += 2
            continue
        if char == quote:
            return index + 1, line
        if char == "\n":
            line += 1
        index += 1
    raise EditError(
        INVALID_EDIT,
        f"cannot validate {file}: {kind} starting at line {start_line} is not closed",
        line=start_line,
    )


def _char_literal_end(source: str, start: int) -> int | None:
    # A single quote also introduces a lifetime in languages such as Rust; only a
    # short, same-line literal is treated as quoted text.
    limit = min(len(source), start + 13)
    index = start + 1
    while index < limit:
        char = source[index]
        if char == "\\":
            index += 2
            continue
        if char == "'":
            return index + 1
        if char == "\n":
            return None
        index += 1
    return None


def _validate_indentation(source: str, file: str) -> None:
    levels = [""]
    depth = 0
    triple = ""
    continued = False
    first_code_line = True
    for line_number, raw in enumerate(split_lines(source), start=1):
        line = raw.removesuffix("\n").removesuffix("\r")
        in_string_tail = False
        if triple:
            close = line.find(triple)
            if close < 0:
                continue
            triple = ""
            line = line[close + 3 :]
            in_string_tail = True
        if depth == 0 and not continued and not in_string_tail:
            stripped = line.strip()
            if stripped and not stripped.startswith("#"):
                _check_indent(line, line_number, levels, file, at_start=first_code_line)
                first_code_line = False
        depth, triple, continued = _scan_python_line(line, depth, triple)
    if triple:
        raise EditError(INVALID_EDIT, f"cannot validate {file}: a triple-quoted string is not closed")


def _check_indent(line: str, line_number: int, levels: list[str], file: str, *, at_start: bool) -> None:
    indent = _indent_of(line)
    if " " in indent and "\t" in indent:
        raise EditError(
            INVALID_EDIT,
            f"cannot validate {file}: line {line_number} mixes tabs and spaces in its indentation",
            line=line_number,
            column=1,
        )
    if at_start and indent:
        raise EditError(
            INVALID_EDIT,
            f"cannot validate {file}: line {line_number} has unexpected indentation at the module level",
            line=line_number,
            column=1,
        )
    if indent == levels[-1]:
        return
    if indent.startswith(levels[-1]) and len(indent) > len(levels[-1]):
        levels.append(indent)
        return
    while len(levels) > 1 and len(levels[-1]) > len(indent):
        levels.pop()
    if levels[-1] != indent:
        raise EditError(
            INVALID_EDIT,
            f"cannot validate {file}: line {line_number} dedents to a level that was never opened",
            line=line_number,
            column=1,
        )


def _indent_of(line: str) -> str:
    return line[: len(line) - len(line.lstrip(" \t"))]


def _scan_python_line(line: str, depth: int, triple: str) -> tuple[int, str, bool]:
    index = 0
    length = len(line)
    while index < length:
        if triple:
            close = line.find(triple, index)
            if close < 0:
                return depth, triple, False
            triple = ""
            index = close + 3
            continue
        char = line[index]
        if char == "#":
            break
        if char in "\"'":
            delimiter = char * 3
            if line.startswith(delimiter, index):
                triple = delimiter
                index += 3
                continue
            index += 1
            while index < length:
                if line[index] == "\\":
                    index += 2
                    continue
                if line[index] == char:
                    index += 1
                    break
                index += 1
            continue
        if char in "([{":
            depth += 1
        elif char in ")]}":
            depth = max(0, depth - 1)
        index += 1
    return depth, triple, line.endswith("\\")
