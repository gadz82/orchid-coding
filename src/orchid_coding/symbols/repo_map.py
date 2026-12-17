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
import os
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Protocol

from ..config.globs import GlobPatternError, matches
from ..edit.ir import EditError, SymbolKind
from ..edit.registry import backend_for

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
_TREE_SITTER_PREFIX = "tree_sitter:"
_PYTHON_SUFFIXES = frozenset({".py", ".pyi", ".pyw"})
_BINARY_PROBE_BYTES = 8192
_DEFAULT_INCLUDE: tuple[str, ...] = ("**/*",)
_DEFAULT_EXCLUDE: tuple[str, ...] = (
    ".git",
    "**/.git",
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
_SHARP_DIRECTIVE = re.compile(r"^#(?:include|ifndef|define|endif|ifdef|pragma|if|else|elif|undef|error|warning)\b")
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
_CONTROL_FLOW_NODES = (
    ast.If,
    ast.Try,
    ast.With,
    ast.AsyncWith,
    ast.For,
    ast.AsyncFor,
    ast.While,
    ast.Match,
    getattr(ast, "TryStar", ast.Try),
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
    r"(?:[\w:<>\[\]\*&,\s]+\s+)([A-Za-z_]\w*)\s*\([^;{}]*\)\s*(?:const\s*)?(?:[;{]|\{.*\})?\s*$"
)
_PY_FROM = re.compile(r"^from\s+([\w.]+)\s+import\b")
_JS_FROM = re.compile(r"^import\s+.*?\s+from\s+[`\"]([^`\"]+)[`\"]")
_BARE_IMPORT = re.compile(r"^import\s+([\w.]+)")
_GO_IMPORT = re.compile(r"^import\s+[`\"]([^`\"]+)[`\"]")
_USE_IMPORT = re.compile(r"^use\s+([\w:]+)")
_REQUIRE_IMPORT = re.compile(r"require\s*\(\s*[`\"]([^`\"]+)[`\"]\s*\)")
_INCLUDE = re.compile(r"^#include\s*[<\"]([^>\"]+)[>\"]")
_GROUPED_IMPORT = re.compile(r"^(?:(?:[\w.]+|\_|\.)\s+)?[\"`]([^\"`]+)[\"`]")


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
        if not isinstance(data, Mapping):
            raise TypeError("a cached symbol must be a mapping")
        path = data.get("path")
        qualname = data.get("qualname")
        signature = data.get("signature")
        if not isinstance(path, str):
            raise TypeError("a cached symbol path must be text")
        if not path:
            raise ValueError("a cached symbol needs a path")
        if not isinstance(qualname, str):
            raise TypeError("a cached symbol qualname must be text")
        if not isinstance(signature, str):
            raise TypeError("a cached symbol signature must be text")
        if not signature:
            raise ValueError("a cached symbol needs a signature")
        lineno = _positive_int(data.get("lineno"), "lineno")
        end_lineno = _positive_int(data.get("end_lineno"), "end_lineno")
        if end_lineno < lineno:
            raise ValueError("a cached symbol ends before it starts")
        doc = data.get("doc_first_line", "")
        resolved_by = data.get("resolved_by", "")
        if not isinstance(doc, str) or not isinstance(resolved_by, str):
            raise TypeError("a cached symbol doc and parser name must be text")
        if not resolved_by:
            raise ValueError("a cached symbol needs a parser name")
        return cls(
            path=path,
            qualname=qualname,
            kind=_as_kind(data.get("kind")),
            lineno=lineno,
            end_lineno=end_lineno,
            signature=signature,
            doc_first_line=doc,
            resolved_by=resolved_by,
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
        if not isinstance(data, Mapping):
            raise TypeError("a cached file entry must be a mapping")
        path = data.get("path")
        module_doc = data.get("module_doc", "")
        resolved_by = data.get("resolved_by", "")
        if not isinstance(path, str):
            raise TypeError("a cached file entry path must be text")
        if not path:
            raise ValueError("a cached file entry needs a path")
        if not isinstance(module_doc, str):
            raise TypeError("a cached file entry module_doc must be text")
        if not isinstance(resolved_by, str):
            raise TypeError("a cached file entry parser name must be text")
        if not resolved_by:
            raise ValueError("a cached file entry needs a parser name")
        imports_data = data.get("imports", ())
        if isinstance(imports_data, (str, bytes)) or not isinstance(imports_data, Sequence):
            raise TypeError("a cached file entry imports must be a sequence")
        if any(not isinstance(value, str) for value in imports_data):
            raise TypeError("a cached file entry has a non-string import")
        if "symbols" not in data:
            raise ValueError("a cached file entry needs a symbols list")
        symbols_data = data.get("symbols")
        if isinstance(symbols_data, (str, bytes)) or not isinstance(symbols_data, Sequence):
            raise TypeError("a cached file entry symbols must be a sequence")
        symbols: list[SymbolEntry] = []
        for symbol in symbols_data:
            if not isinstance(symbol, Mapping):
                raise TypeError("a cached file entry has a non-mapping symbol")
            parsed = SymbolEntry.from_payload(symbol)
            if parsed.path != path:
                raise ValueError("a cached symbol path does not match its file entry")
            symbols.append(parsed)
        return cls(
            path=path,
            module_doc=module_doc,
            imports=tuple(imports_data),
            symbols=tuple(symbols),
            resolved_by=resolved_by,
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


# ORCHID-MEM: 01a26996-02e1-7062-acf2-cc2635976fb8 — Deterministic signature-only repository map with a content-hash cache.
class RepoMapBuilder:
    """Walk, parse and cache a worktree; the cache is injected and optional."""

    def __init__(
        self,
        root: str | Path,
        *,
        include: Sequence[str] = _DEFAULT_INCLUDE,
        exclude: Sequence[str] = _DEFAULT_EXCLUDE,
        max_file_bytes: int = 1_000_000,
        backend_version: str | None = None,
    ) -> None:
        self._root = Path(root).expanduser().resolve()
        if not self._root.is_dir():
            raise ValueError(f"repository root {self._root} is not a directory")
        self._include = tuple(include)
        self._exclude = tuple(exclude)
        self._max_file_bytes = max_file_bytes
        self._backend_version = backend_version
        self.parsed: list[str] = []
        self.last_stats: dict[str, int] = {}

    async def build(
        self,
        *,
        cache: SymbolCachePort | None = None,
        refresh: str = "auto",
        max_entries: int | None = None,
    ) -> RepoMap:
        if refresh not in {"auto", "full"}:
            raise ValueError("refresh must be 'auto' or 'full'")
        if cache is not None and refresh == "auto" and _supports_incremental_cache(cache):
            from .incremental import IncrementalRepoMapRefresher

            refresher = IncrementalRepoMapRefresher(
                self._root,
                include=self._include,
                exclude=self._exclude,
                max_file_bytes=self._max_file_bytes,
                backend_version=self._backend_version,
                parsed=self.parsed,
            )
            repo_map, stats = await refresher.refresh(cache, max_entries=max_entries)
            self.last_stats = dict(stats)
            return repo_map
        return await self._build_full(cache=cache)

    async def build_with_cache(
        self,
        *,
        cache: SymbolCachePort | None = None,
        refresh: str = "auto",
        max_entries: int | None = None,
    ) -> tuple[RepoMap, dict[str, int]]:
        """Build and return the map plus per-refresh cache/parse stats."""

        repo_map = await self.build(cache=cache, refresh=refresh, max_entries=max_entries)
        return repo_map, dict(self.last_stats)

    async def _build_full(self, *, cache: SymbolCachePort | None) -> RepoMap:
        files: list[FileEntry] = []
        parsed_before = len(self.parsed)
        for relative, text, digest, head in _scan_target_files(
            self._root,
            self._include,
            self._exclude,
            self._max_file_bytes,
        ):
            cached = await cache.get(relative, digest) if cache is not None else None
            if cached is not None and cached.path == relative:
                files.append(cached)
                continue
            entry = _parse_file(relative, text, head)
            self.parsed.append(relative)
            if cache is not None:
                await cache.put(relative, digest, entry)
            files.append(entry)
        self.last_stats = {
            "hits": 0,
            "misses": 0,
            "parsed": max(0, len(self.parsed) - parsed_before),
            "deleted": 0,
            "evicted": 0,
            "reused": 0,
            "entries": len(files),
        }
        return RepoMap(root=self._root, files=tuple(sorted(files, key=lambda entry: entry.path)))


def _supports_incremental_cache(cache: Any) -> bool:
    return all(
        callable(getattr(cache, name, None))
        for name in ("list_entries", "delete", "get", "put", "stats", "configure_key")
    )


def _excluded_directory(relative: Path, exclude: Sequence[str]) -> bool:
    text = relative.as_posix()
    for pattern in exclude:
        if pattern in {".git", "**/.git"} and text == ".git":
            return True
        if pattern.endswith("/**"):
            base = pattern[:-3]
            if matches(text, base) or matches(f"{text}/__dir__", pattern):
                return True
    return False


def _scan_target_files(
    root: Path,
    include: Sequence[str],
    exclude: Sequence[str],
    max_file_bytes: int,
) -> list[tuple[str, str, str, bytes]]:
    """Walk target files with the exact full-builder skip and hash rules."""

    results: list[tuple[str, str, str, bytes]] = []
    for dirpath, dirnames, filenames in os.walk(root):
        current = Path(dirpath)
        relative_dir = current.relative_to(root)
        dirnames[:] = sorted(name for name in dirnames if not _excluded_directory(relative_dir / name, exclude))
        for name in sorted(filenames):
            candidate = current / name
            if candidate.is_symlink() or not candidate.is_file():
                continue
            relative = (relative_dir / name).as_posix()
            if not any(matches(relative, pattern) for pattern in include):
                continue
            if any(matches(relative, pattern) for pattern in exclude):
                continue
            try:
                size = candidate.stat().st_size
            except OSError:
                continue
            if size > max_file_bytes:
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
            results.append((relative, text, digest, raw[:_BINARY_PROBE_BYTES]))
    return results


def _parse_file(path: str, text: str, head: bytes) -> FileEntry:
    try:
        backend = backend_for(path, head=head)
    except EditError:
        return _parse_lexical(path, text, resolved_by=_RESOLVED_TEXT)
    resolved_by = backend.name or _RESOLVED_TEXT
    suffix = PurePosixPath(path).suffix.lower()
    if resolved_by.startswith(_TREE_SITTER_PREFIX):
        try:
            symbols = backend.symbols(text, path)  # type: ignore[attr-defined]
        except (EditError, ValueError, RuntimeError):
            return _parse_lexical(path, text, resolved_by=_RESOLVED_TEXT)
        lexical = _parse_lexical(path, text, resolved_by=resolved_by)
        return FileEntry(
            path=path,
            module_doc=lexical.module_doc,
            imports=lexical.imports,
            symbols=tuple(symbols),
            resolved_by=resolved_by,
        )
    if resolved_by == _RESOLVED_PYTHON or suffix in _PYTHON_SUFFIXES:
        try:
            return _parse_python(path, text, resolved_by=resolved_by)
        except SyntaxError:
            return _parse_lexical(path, text, resolved_by=_RESOLVED_TEXT)
    return _parse_lexical(path, text, resolved_by=resolved_by)


def _parse_python(path: str, text: str, *, resolved_by: str = _RESOLVED_PYTHON) -> FileEntry:
    tree = ast.parse(text, filename=path)
    module_doc = (ast.get_docstring(tree) or "").strip()
    imports = _python_imports(tree, path)
    symbols: list[SymbolEntry] = []
    _collect_python_symbols(path, tree.body, prefix="", in_class=False, symbols=symbols, resolved_by=resolved_by)
    symbols.sort(key=lambda symbol: (symbol.lineno, symbol.qualname))
    return FileEntry(
        path=path,
        module_doc=module_doc,
        imports=imports,
        symbols=tuple(symbols),
        resolved_by=resolved_by,
    )


def _collect_python_symbols(
    path: str,
    nodes: Sequence[ast.AST],
    *,
    prefix: str,
    in_class: bool,
    symbols: list[SymbolEntry],
    resolved_by: str = _RESOLVED_PYTHON,
) -> None:
    for node in nodes:
        if isinstance(node, ast.ClassDef):
            qualname = f"{prefix}{node.name}"
            symbols.append(
                SymbolEntry(
                    path=path,
                    qualname=qualname,
                    kind="type",
                    lineno=_python_start_line(node),
                    end_lineno=node.end_lineno or node.lineno,
                    signature=_python_class_signature(node),
                    doc_first_line=_first_line(ast.get_docstring(node, clean=True) or ""),
                    resolved_by=resolved_by,
                )
            )
            _collect_python_symbols(
                path,
                node.body,
                prefix=f"{qualname}.",
                in_class=True,
                symbols=symbols,
                resolved_by=resolved_by,
            )
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            qualname = f"{prefix}{node.name}"
            is_async = isinstance(node, ast.AsyncFunctionDef)
            symbols.append(
                SymbolEntry(
                    path=path,
                    qualname=qualname,
                    kind="method" if in_class else "function",
                    lineno=_python_start_line(node),
                    end_lineno=node.end_lineno or node.lineno,
                    signature=_python_function_signature(node, is_async=is_async),
                    doc_first_line=_first_line(ast.get_docstring(node, clean=True) or ""),
                    resolved_by=resolved_by,
                )
            )
            _collect_python_symbols(
                path,
                node.body,
                prefix=f"{qualname}.",
                in_class=False,
                symbols=symbols,
                resolved_by=resolved_by,
            )
        elif isinstance(node, _CONTROL_FLOW_NODES):
            bodies: list[ast.AST] = []
            bodies.extend(getattr(node, "body", ()))
            bodies.extend(getattr(node, "orelse", ()))
            bodies.extend(getattr(node, "finalbody", ()))
            for handler in getattr(node, "handlers", ()):
                bodies.extend(handler.body)
            for case in getattr(node, "cases", ()):
                bodies.extend(case.body)
            _collect_python_symbols(
                path,
                bodies,
                prefix=prefix,
                in_class=in_class,
                symbols=symbols,
                resolved_by=resolved_by,
            )


def _python_start_line(node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    decorators = getattr(node, "decorator_list", ())
    return min([node.lineno, *(decorator.lineno for decorator in decorators)])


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


def _parse_lexical(path: str, text: str, *, resolved_by: str = _RESOLVED_TEXT) -> FileEntry:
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
                resolved_by=resolved_by,
            )
        )
    symbols.sort(key=lambda symbol: (symbol.lineno, symbol.qualname))
    return FileEntry(
        path=path,
        module_doc=module_doc,
        imports=imports,
        symbols=tuple(symbols),
        resolved_by=resolved_by,
    )


def _match_definition(stripped: str) -> tuple[str, SymbolKind] | None:
    for pattern, kind in _PATTERNS:
        match = pattern.match(stripped)
        if match is not None:
            return match.group(1), kind
    generic = _GENERIC_FUNCTION.match(stripped)
    if generic is not None and generic.group(1) not in _KEYWORDS:
        return generic.group(1), "function"
    return None


def _signature_from_line(stripped: str) -> str:
    line = stripped
    if line.startswith(("def ", "async def ", "class ")):
        colon = _top_level_colon(line)
        if colon != -1:
            return line[: colon + 1].rstrip()
    cut = line.find("{")
    if cut != -1:
        line = line[:cut].rstrip()
    cut = line.find("=>")
    if cut != -1:
        return f"{line[:cut].rstrip()}=>"
    cut = line.find(";")
    if cut != -1:
        line = line[:cut].rstrip()
    if line.startswith(("fun ", "def ")):
        equals = _top_level_equals(line)
        if equals != -1:
            return f"{line[:equals].rstrip()} ="
    return line


def _top_level_colon(line: str) -> int:
    return _scan_top_level(line, ":")


def _top_level_equals(line: str) -> int:
    return _scan_top_level(line, "=")


def _scan_top_level(line: str, target: str) -> int:
    depth = 0
    quote: str | None = None
    escaped = False
    for index, char in enumerate(line):
        if quote is not None:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = None
            continue
        if char in "'\"":
            quote = char
            continue
        if char in "([{":
            depth += 1
        elif char in ")]}":
            depth = max(0, depth - 1)
        elif char == target and depth == 0:
            return index
    return -1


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
    in_group = False
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        if _INCLUDE.match(stripped):
            imports.add(_INCLUDE.match(stripped).group(1))  # type: ignore[union-attr]
            continue
        if in_group:
            if stripped.startswith(")"):
                in_group = False
                continue
            grouped = _GROUPED_IMPORT.match(stripped)
            if grouped is not None:
                imports.add(grouped.group(1))
            continue
        if stripped.startswith("import ("):
            in_group = True
            continue
        if _is_comment(stripped):
            continue
        for pattern in (_PY_FROM, _JS_FROM, _GO_IMPORT, _USE_IMPORT, _REQUIRE_IMPORT):
            match = pattern.search(stripped)
            if match is not None:
                value = match.group(1).replace("::", ".")
                if value:
                    imports.add(value)
                break
        else:
            if " from " in stripped:
                continue
            match = _BARE_IMPORT.match(stripped)
            if match is not None:
                imports.add(match.group(1))
    return tuple(sorted(imports))


def _module_doc(lines: Sequence[str]) -> str:
    comments: list[str] = []
    for line in lines:
        stripped = line.strip()
        if not stripped:
            if comments:
                break
            continue
        if _SHARP_DIRECTIVE.match(stripped):
            if comments:
                break
            continue
        if _is_comment(stripped):
            comments.append(_clean_comment(stripped))
            continue
        break
    return "\n".join(comment for comment in comments if comment).strip()


def _doc_above(lines: Sequence[str], index: int) -> str:
    comments: list[str] = []
    cursor = index - 1
    while cursor >= 0:
        stripped = lines[cursor].strip()
        if not stripped or stripped.startswith(_ATTRIBUTE_PREFIXES):
            cursor -= 1
            continue
        if _SHARP_DIRECTIVE.match(stripped):
            break
        if _is_comment(stripped):
            comments.append(_clean_comment(stripped))
            cursor -= 1
            continue
        break
    return next((comment for comment in reversed(comments) if comment), "")


def _is_comment(stripped: str) -> bool:
    return stripped.startswith(_COMMENT_PREFIXES)


def _clean_comment(stripped: str) -> str:
    value = stripped.strip()
    if value in {"*/", "/"}:
        return ""
    for prefix in _COMMENT_PREFIXES:
        if value.startswith(prefix):
            value = value[len(prefix) :]
            break
    value = value.removesuffix("*/").strip()
    return value.lstrip("*").strip()


def _first_line(value: str) -> str:
    for line in value.splitlines():
        if line.strip():
            return line.strip()
    return ""


def _as_kind(value: Any) -> SymbolKind:
    if value in {"module", "type", "function", "method"}:
        return value  # type: ignore[return-value]
    raise ValueError(f"unknown cached symbol kind {value!r}")


def _positive_int(value: Any, field: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ValueError(f"a cached symbol needs a positive {field}")
    return value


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
        # An exact or component-suffix match wins before glob interpretation: a
        # literal path that happens to contain '[' or '*' must still rank itself.
        if path == candidate or path.endswith(f"/{candidate}") or candidate.endswith(f"/{path}"):
            return True
        if any(char in candidate for char in "*?["):
            try:
                if matches(path, candidate):
                    return True
            except GlobPatternError:
                # A task path is advisory ranking input; a malformed glob must not
                # fail the context render that imports this map.
                continue
    return False


def _symbol_matches(symbol: SymbolEntry, terms: set[str]) -> bool:
    if not terms:
        return False
    haystack = f"{symbol.qualname} {symbol.signature}".lower()
    return any(term in haystack for term in terms)


def estimate_tokens(text: str) -> int:
    """The documented character heuristic; no tokenizer dependency in the map."""

    return max(1, len(text) // 4) if text else 0
