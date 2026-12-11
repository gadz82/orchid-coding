"""Repository symbol map: a deterministic, token-budgeted signature index.

Python files are parsed with the standard-library ``ast`` so a symbol appears
with its real signature and no body. Every other text file goes through a
lexical fallback that finds top-level definitions by keyword and indentation or
brace heuristics; it is intentionally conservative and never emits a body. A
file the map cannot parse is skipped rather than guessed.

The map is rebuilt per task from the store-backed cache (``symbols/cache.py``),
never from a file inside the worktree, so the map never appears in ``git
status``. Ranking is deterministic: task-mentioned paths, current task
dependency paths, symbol-name matches, then import fan-in, with the path as the
final tie-breaker.
"""

from __future__ import annotations

import ast
import hashlib
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Protocol

from ..config.globs import matches
from ..edit.ir import SymbolKind

__all__ = [
    "FileEntry",
    "RepoMap",
    "RepoMapBuilder",
    "SymbolCachePort",
    "SymbolEntry",
    "estimate_tokens",
]

_RESOLVED_PYTHON = "python"
_RESOLVED_TEXT = "text"
_PYTHON_SUFFIXES = frozenset({".py", ".pyi", ".pyw"})
_BINARY_PROBE_BYTES = 8192
_DEFAULT_INCLUDE: tuple[str, ...] = ("**/*",)
_DEFAULT_EXCLUDE: tuple[str, ...] = (
    "**/.git/**",
    "**/.venv/**",
    "**/__pycache__/**",
    "**/node_modules/**",
    "**/dist/**",
    "**/build/**",
    "**/vendor/**",
    "**/*.pyc",
)
_COMMENT_PREFIXES = ("///", "//!", "//", "#", "/*", "*", "*/")
_ATTRIBUTE_PREFIXES = ("@", "#[", "#!")
_KEYWORDS = frozenset(
    {
        "if",
        "for",
        "while",
        "switch",
        "catch",
        "else",
        "return",
        "do",
        "try",
        "match",
        "when",
        "loop",
    }
)

_PATTERNS: tuple[tuple[re.Pattern[str], SymbolKind], ...] = (
    (re.compile(r"^(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)\s*\("), "function"),
    (re.compile(r"^(?:export\s+)?(?:default\s+)?class\s+([A-Za-z_$][\w$]*)"), "type"),
    (re.compile(r"^(?:export\s+)?(?:interface|enum)\s+([A-Za-z_$][\w$]*)"), "type"),
    (re.compile(r"^(?:export\s+)?type\s+([A-Za-z_$][\w$]*)\s*="), "type"),
    (
        re.compile(
            r"^(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?"
            r"(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*=>"
        ),
        "function",
    ),
    (re.compile(r"^(?:pub\s+)?(?:async\s+)?fn\s+([A-Za-z_][\w]*)"), "function"),
    (re.compile(r"^(?:pub\s+)?(?:suspend\s+)?fun\s+([A-Za-z_][\w]*)"), "function"),
    (re.compile(r"^def\s+([A-Za-z_][\w!?=]*)"), "function"),
    (re.compile(r"^module\s+([A-Za-z_][\w:]*)"), "module"),
    (re.compile(r"^([A-Za-z_]\w*)\s*\(\)\s*\{"), "function"),
    (re.compile(r"^(?:pub\s+)?(?:struct|enum|trait|type)\s+([A-Za-z_][\w]*)"), "type"),
    (re.compile(r"^(?:pub\s+)?(?:impl|mod|module)\s+([A-Za-z_][\w]*)"), "module"),
    (re.compile(r"^(?:pub\s+)?(?:const|static)\s+([A-Za-z_][\w]*)"), "module"),
    (re.compile(r"^func\s+(?:\([^)]*\)\s*)?([A-Za-z_][\w]*)\s*\("), "function"),
    (re.compile(r"^type\s+([A-Za-z_][\w]*)\s+(?:struct|interface)\b"), "type"),
    (re.compile(r"^(?:async\s+)?def\s+([A-Za-z_][\w]*)\s*\("), "function"),
    (re.compile(r"^class\s+([A-Za-z_][\w]*)"), "type"),
    (
        re.compile(
            r"^(?:(?:public|private|protected|static|final|abstract|sealed|open|data|internal|"
            r"virtual|override|suspend|inline|operator|export)\s+)*"
            r"(?:class|interface|enum|struct|record|object|trait)\s+([A-Za-z_][\w]*)"
        ),
        "type",
    ),
)
_GENERIC_FUNCTION = re.compile(
    r"^(?!(?:if|for|while|switch|catch|else|return|do|try|match|when|loop)\b)"
    r"(?:[\w:<>\[\]\*&,\s]+\s+)([A-Za-z_]\w*)\s*\([^;{}]*\)\s*(?:const\s*)?[;{]?\s*$"
)
_IMPORT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^import\s+([\w.]+)"),
    re.compile(r"^from\s+([\w.]+)\s+import\b"),
    re.compile(r"^use\s+([\w:]+)"),
    re.compile(r"^import\s+[`\"]([^`\"]+)[`\"]"),
    re.compile(r"^import\s+.*?\s+from\s+[`\"]([^`\"]+)[`\"]"),
    re.compile(r"require\s*\(\s*[`\"]([^`\"]+)[`\"]\s*\)"),
    re.compile(r"^#include\s*[<\"]([^>\"]+)[>\"]"),
)


class SymbolCachePort(Protocol):
    """The cache slice the builder needs; ``symbols/cache.py`` implements it."""

    async def get(self, path: str, sha256: str) -> FileEntry | None: ...

    async def put(self, path: str, sha256: str, entry: FileEntry) -> None: ...


@dataclass(frozen=True, slots=True)
class SymbolEntry:
    """One signature-only symbol; never a body."""

    path: str
    qualname: str
    kind: SymbolKind
    lineno: int
    end_lineno: int
    signature: str
    doc_first_line: str = ""
    resolved_by: str = ""

    def to_payload(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "qualname": self.qualname,
            "kind": self.kind,
            "lineno": self.lineno,
            "end_lineno": self.end_lineno,
            "signature": self.signature,
            "doc_first_line": self.doc_first_line,
            "resolved_by": self.resolved_by,
        }

    @classmethod
    def from_payload(cls, data: Mapping[str, Any]) -> SymbolEntry:
        return cls(
            path=str(data["path"]),
            qualname=str(data["qualname"]),
            kind=_as_kind(data.get("kind")),
            lineno=int(data["lineno"]),
            end_lineno=int(data["end_lineno"]),
            signature=str(data["signature"]),
            doc_first_line=str(data.get("doc_first_line", "")),
            resolved_by=str(data.get("resolved_by", "")),
        )


@dataclass(frozen=True, slots=True)
class FileEntry:
    """One parsed file, with the parser that produced it."""

    path: str
    module_doc: str
    imports: tuple[str, ...]
    symbols: tuple[SymbolEntry, ...]
    resolved_by: str

    def to_payload(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "module_doc": self.module_doc,
            "imports": list(self.imports),
            "symbols": [symbol.to_payload() for symbol in self.symbols],
            "resolved_by": self.resolved_by,
        }

    @classmethod
    def from_payload(cls, data: Mapping[str, Any]) -> FileEntry:
        symbols = data.get("symbols", ())
        if isinstance(symbols, (str, bytes)) or not isinstance(symbols, Sequence):
            symbols = ()
        return cls(
            path=str(data["path"]),
            module_doc=str(data.get("module_doc", "")),
            imports=tuple(str(value) for value in data.get("imports", ())),
            symbols=tuple(SymbolEntry.from_payload(symbol) for symbol in symbols if isinstance(symbol, Mapping)),
            resolved_by=str(data.get("resolved_by", "")),
        )


@dataclass(frozen=True, slots=True)
class RepoMap:
    """The built map; rendering is deterministic and signature-only."""

    root: Path
    files: tuple[FileEntry, ...]

    @property
    def symbols(self) -> tuple[SymbolEntry, ...]:
        return tuple(symbol for entry in self.files for symbol in entry.symbols)

    def render(
        self,
        *,
        token_budget: int,
        task_paths: Sequence[str] = (),
        dependency_paths: Sequence[str] = (),
        task_terms: Sequence[str] = (),
        token_counter: Callable[[str], int] | None = None,
    ) -> str:
        """Render signatures until the budget is exhausted; never split a line."""

        if token_budget <= 0:
            return ""
        counter = token_counter or estimate_tokens
        terms = {term.lower() for term in task_terms if term.strip()}
        fan_in = _fan_in(self.files)
        ranked = sorted(
            self.files,
            key=lambda entry: _rank_key(
                entry,
                task_paths=task_paths,
                dependency_paths=dependency_paths,
                terms=terms,
                fan_in=fan_in,
            ),
        )
        lines = ["# repo map (signatures only; bodies excluded)"]
        used = counter(lines[0])
        if used > token_budget:
            return ""
        for entry in ranked:
            header = f"{entry.path} [{entry.resolved_by}]"
            if used + counter(header) + 1 > token_budget:
                break
            lines.append(header)
            used += counter(header) + 1
            for symbol in entry.symbols:
                line = f"  {symbol.signature}"
                cost = counter(line) + 1
                if used + cost > token_budget:
                    return "\n".join(lines)
                lines.append(line)
                used += cost
        return "\n".join(lines)

    def query(self, text: str, *, limit: int | None = None) -> tuple[SymbolEntry, ...]:
        """Lexical search over qualnames and signatures; see ``symbols/query.py``."""

        from .query import search

        return search(self, text, limit=limit)


class RepoMapBuilder:
    """Walk, parse and cache a worktree; the cache is injected and optional."""

    def __init__(
        self,
        root: str | Path,
        *,
        include: Sequence[str] = _DEFAULT_INCLUDE,
        exclude: Sequence[str] = _DEFAULT_EXCLUDE,
        max_file_bytes: int = 1_000_000,
    ) -> None:
        self._root = Path(root).expanduser().resolve()
        if not self._root.is_dir():
            raise ValueError(f"repository root {self._root} is not a directory")
        self._include = tuple(include)
        self._exclude = tuple(exclude)
        self._max_file_bytes = max_file_bytes
        self.parsed: list[str] = []

    async def build(self, *, cache: SymbolCachePort | None = None) -> RepoMap:
        files: list[FileEntry] = []
        for candidate in sorted(self._root.rglob("*")):
            if not candidate.is_file() or candidate.is_symlink():
                continue
            relative = candidate.relative_to(self._root).as_posix()
            if not any(matches(relative, pattern) for pattern in self._include):
                continue
            if any(matches(relative, pattern) for pattern in self._exclude):
                continue
            try:
                size = candidate.stat().st_size
            except OSError:
                continue
            if size > self._max_file_bytes:
                continue
            try:
                raw = candidate.read_bytes()
            except OSError:
                continue
            if b"\x00" in raw[:_BINARY_PROBE_BYTES]:
                continue
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                continue
            digest = hashlib.sha256(raw).hexdigest()
            cached = await cache.get(relative, digest) if cache is not None else None
            if cached is not None:
                files.append(cached)
                continue
            entry = _parse_file(relative, text)
            self.parsed.append(relative)
            if cache is not None:
                await cache.put(relative, digest, entry)
            files.append(entry)
        return RepoMap(root=self._root, files=tuple(sorted(files, key=lambda entry: entry.path)))


def _parse_file(path: str, text: str) -> FileEntry:
    suffix = PurePosixPath(path).suffix.lower()
    if suffix in _PYTHON_SUFFIXES:
        try:
            return _parse_python(path, text)
        except SyntaxError:
            return _parse_lexical(path, text)
    return _parse_lexical(path, text)


def _parse_python(path: str, text: str) -> FileEntry:
    tree = ast.parse(text, filename=path)
    module_doc = _first_line(ast.get_docstring(tree) or "")
    imports = _python_imports(tree, path)
    symbols: list[SymbolEntry] = []
    _collect_python_symbols(path, tree.body, prefix="", in_class=False, symbols=symbols)
    symbols.sort(key=lambda symbol: (symbol.lineno, symbol.qualname))
    return FileEntry(
        path=path,
        module_doc=module_doc,
        imports=imports,
        symbols=tuple(symbols),
        resolved_by=_RESOLVED_PYTHON,
    )


def _collect_python_symbols(
    path: str,
    nodes: Sequence[ast.AST],
    *,
    prefix: str,
    in_class: bool,
    symbols: list[SymbolEntry],
) -> None:
    for node in nodes:
        if isinstance(node, ast.ClassDef):
            qualname = f"{prefix}{node.name}"
            symbols.append(
                SymbolEntry(
                    path=path,
                    qualname=qualname,
                    kind="type",
                    lineno=node.lineno,
                    end_lineno=node.end_lineno or node.lineno,
                    signature=_python_class_signature(node),
                    doc_first_line=_first_line(ast.get_docstring(node, clean=True) or ""),
                    resolved_by=_RESOLVED_PYTHON,
                )
            )
            _collect_python_symbols(path, node.body, prefix=f"{qualname}.", in_class=True, symbols=symbols)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            qualname = f"{prefix}{node.name}"
            is_async = isinstance(node, ast.AsyncFunctionDef)
            symbols.append(
                SymbolEntry(
                    path=path,
                    qualname=qualname,
                    kind="method" if in_class else "function",
                    lineno=node.lineno,
                    end_lineno=node.end_lineno or node.lineno,
                    signature=_python_function_signature(node, is_async=is_async),
                    doc_first_line=_first_line(ast.get_docstring(node, clean=True) or ""),
                    resolved_by=_RESOLVED_PYTHON,
                )
            )
            _collect_python_symbols(path, node.body, prefix=f"{qualname}.", in_class=False, symbols=symbols)


def _python_function_signature(node: ast.FunctionDef | ast.AsyncFunctionDef, *, is_async: bool) -> str:
    prefix = "async def" if is_async else "def"
    arguments = ast.unparse(node.args).strip()
    signature = f"{prefix} {node.name}({arguments})"
    if node.returns is not None:
        signature += f" -> {ast.unparse(node.returns)}"
    return signature


def _python_class_signature(node: ast.ClassDef) -> str:
    bases = ", ".join(ast.unparse(base) for base in node.bases)
    keywords = ", ".join(f"{keyword.arg}={ast.unparse(keyword.value)}" for keyword in node.keywords)
    parts = [part for part in (bases, keywords) if part]
    return f"class {node.name}({', '.join(parts)})" if parts else f"class {node.name}"


def _python_imports(tree: ast.Module, path: str) -> tuple[str, ...]:
    imports: set[str] = set()
    package = _package_path(path)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            prefix = _relative_prefix(package, node.level)
            qualified = ".".join(part for part in (prefix, module) if part)
            if qualified:
                imports.add(qualified)
            for alias in node.names:
                imports.add(f"{qualified}.{alias.name}" if qualified else alias.name)
    return tuple(sorted(imports))


def _package_path(path: str) -> str:
    pure = PurePosixPath(path)
    return ".".join(pure.parent.parts) if pure.parent.parts else ""


def _relative_prefix(package: str, level: int) -> str:
    if level <= 0:
        return ""
    parts = [part for part in package.split(".") if part]
    if level > 1:
        parts = parts[: -(level - 1)] if level - 1 <= len(parts) else []
    return ".".join(parts)


def _parse_lexical(path: str, text: str) -> FileEntry:
    lines = text.splitlines()
    imports = _lexical_imports(lines)
    module_doc = _module_doc(lines)
    symbols: list[SymbolEntry] = []
    for index, line in enumerate(lines):
        if not line or line[0].isspace():
            continue
        stripped = line.strip()
        if not stripped or _is_comment(stripped) or stripped.startswith(_ATTRIBUTE_PREFIXES):
            continue
        match = _match_definition(stripped)
        if match is None:
            continue
        qualname, kind = match
        if qualname in _KEYWORDS:
            continue
        signature = _signature_from_line(stripped)
        symbols.append(
            SymbolEntry(
                path=path,
                qualname=qualname,
                kind=kind,
                lineno=index + 1,
                end_lineno=_lexical_end(lines, index, stripped),
                signature=signature,
                doc_first_line=_doc_above(lines, index),
                resolved_by=_RESOLVED_TEXT,
            )
        )
    symbols.sort(key=lambda symbol: (symbol.lineno, symbol.qualname))
    return FileEntry(
        path=path,
        module_doc=module_doc,
        imports=imports,
        symbols=tuple(symbols),
        resolved_by=_RESOLVED_TEXT,
    )


def _match_definition(stripped: str) -> tuple[str, SymbolKind] | None:
    for pattern, kind in _PATTERNS:
        match = pattern.match(stripped)
        if match is not None:
            return match.group(1), kind
    generic = _GENERIC_FUNCTION.match(stripped)
    if generic is not None:
        return generic.group(1), "function"
    return None


def _signature_from_line(stripped: str) -> str:
    line = stripped
    for marker in ("{",):
        cut = line.find(marker)
        if cut != -1:
            line = line[:cut].rstrip()
    cut = line.find("=>")
    if cut != -1:
        return f"{line[:cut].rstrip()}=>"
    cut = line.find(";")
    if cut != -1:
        line = line[:cut].rstrip()
    return line


def _lexical_end(lines: Sequence[str], index: int, raw_line: str) -> int:
    if raw_line.rstrip().endswith("{"):
        depth = 1
        for cursor in range(index + 1, len(lines)):
            depth += lines[cursor].count("{") - lines[cursor].count("}")
            if depth <= 0:
                return cursor + 1
        return len(lines)
    if raw_line.rstrip().endswith(":"):
        end = index + 1
        for cursor in range(index + 1, len(lines)):
            if not lines[cursor].strip():
                continue
            if lines[cursor][0].isspace():
                end = cursor + 1
                continue
            break
        return end
    return index + 1


def _lexical_imports(lines: Sequence[str]) -> tuple[str, ...]:
    imports: set[str] = set()
    for line in lines:
        stripped = line.strip()
        if not stripped or _is_comment(stripped):
            continue
        for pattern in _IMPORT_PATTERNS:
            match = pattern.search(stripped)
            if match is not None:
                value = match.group(1).replace("::", ".")
                if value:
                    imports.add(value)
    return tuple(sorted(imports))


def _module_doc(lines: Sequence[str]) -> str:
    comments: list[str] = []
    for line in lines:
        stripped = line.strip()
        if not stripped:
            if comments:
                break
            continue
        if _is_comment(stripped):
            comments.append(_clean_comment(stripped))
            continue
        break
    return comments[0] if comments else ""


def _doc_above(lines: Sequence[str], index: int) -> str:
    comments: list[str] = []
    cursor = index - 1
    while cursor >= 0:
        stripped = lines[cursor].strip()
        if not stripped or stripped.startswith(_ATTRIBUTE_PREFIXES):
            cursor -= 1
            continue
        if _is_comment(stripped):
            comments.append(_clean_comment(stripped))
            cursor -= 1
            continue
        break
    return comments[-1] if comments else ""


def _is_comment(stripped: str) -> bool:
    return stripped.startswith(_COMMENT_PREFIXES)


def _clean_comment(stripped: str) -> str:
    for prefix in _COMMENT_PREFIXES:
        if stripped.startswith(prefix):
            return stripped[len(prefix) :].strip()
    return stripped.strip()


def _first_line(value: str) -> str:
    for line in value.splitlines():
        if line.strip():
            return line.strip()
    return ""


def _as_kind(value: Any) -> SymbolKind:
    if value in {"module", "type", "function", "method"}:
        return value  # type: ignore[return-value]
    return "module"


def _fan_in(files: Sequence[FileEntry]) -> dict[str, int]:
    counts: dict[str, int] = {}
    modules = {_module_path(entry.path): entry.path for entry in files}
    for entry in files:
        for imported in entry.imports:
            target = modules.get(imported)
            if target is not None and target != entry.path:
                counts[target] = counts.get(target, 0) + 1
    return counts


def _module_path(path: str) -> str:
    pure = PurePosixPath(path)
    stem = str(pure.with_suffix("")) if pure.suffix else str(pure)
    return stem.replace("/", ".")


def _rank_key(
    entry: FileEntry,
    *,
    task_paths: Sequence[str],
    dependency_paths: Sequence[str],
    terms: set[str],
    fan_in: Mapping[str, int],
) -> tuple[int, int, int, int, str]:
    mentioned = 1 if _path_mentioned(entry.path, task_paths) else 0
    dependency = 1 if _path_mentioned(entry.path, dependency_paths) else 0
    symbol_matches = sum(1 for symbol in entry.symbols if _symbol_matches(symbol, terms))
    return (-mentioned, -dependency, -symbol_matches, -fan_in.get(entry.path, 0), entry.path)


def _path_mentioned(path: str, patterns: Sequence[str]) -> bool:
    for pattern in patterns:
        candidate = pattern.replace("\\", "/").strip()
        if not candidate:
            continue
        if any(char in candidate for char in "*?["):
            if matches(path, candidate):
                return True
        elif path == candidate or path.endswith(f"/{candidate}") or candidate.endswith(f"/{path}"):
            return True
    return False


def _symbol_matches(symbol: SymbolEntry, terms: set[str]) -> bool:
    if not terms:
        return False
    haystack = f"{symbol.qualname} {symbol.signature}".lower()
    return any(term in haystack for term in terms)


def estimate_tokens(text: str) -> int:
    """The documented character heuristic; no tokenizer dependency in the map."""

    return max(1, len(text) // 4) if text else 0
