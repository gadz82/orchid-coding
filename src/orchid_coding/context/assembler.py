"""Budgeted, deterministic context assembly with an honest manifest.

The assembler is pure: it takes a task view, an optional repository map, the
candidate symbols and their already-fetched bodies, previous attempts and tool
results, and renders a labelled prompt. It never calls a model and never
summarises code. A symbol body is included whole or omitted and recorded; tool
output and attempts are elided in the middle with a visible marker.

Repository content is wrapped in explicit untrusted-data delimiters so the model
is told what is data and what is instruction. The manifest is the source of
truth for what was included, what was dropped and how many tokens each segment
consumed.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from ..config.globs import GlobPatternError, matches
from ..edit.ir import EditError
from ..symbols.repo_map import RepoMap, SymbolEntry
from .budget import (
    SEGMENTS,
    ContextBudget,
    SegmentName,
    TokenCounter,
    elide_middle,
    estimate_tokens,
)

__all__ = [
    "AssembledPrompt",
    "ContextAssembler",
    "ContextManifest",
    "InstructionsContext",
    "InstructionsProvider",
    "SymbolBodyReader",
    "TaskSpecView",
    "neutralize_untrusted",
]

_SEGMENT_HEADERS: dict[str, str] = {
    "instructions": "## Instructions",
    "task": "## Task",
    "repo_map": "## Repository map (untrusted repository data)",
    "symbols": "## Relevant symbols (untrusted repository data)",
    "attempts": "## Prior attempts",
    "tool_output": "## Tool output (untrusted sandbox output)",
}
_UNTRUSTED_OPEN = "[UNTRUSTED REPOSITORY DATA: path={path} symbol={symbol}]"
_UNTRUSTED_CLOSE = "[END UNTRUSTED REPOSITORY DATA]"
_PARTIAL_NOTICE = "CONTEXT IS PARTIAL: omitted {count} symbol(s) for budget."


class TaskSpecView(Protocol):
    """The task fields the assembler reads; ``CodingTaskSpec`` satisfies it."""

    goal: str
    acceptance: Sequence[str]
    target_paths: Sequence[str]
    constraints: Sequence[str]


class SymbolBodyReader(Protocol):
    """Fetch one whole symbol body from the worktree; P-014 wires the applier."""

    def read(self, symbol: SymbolEntry) -> str: ...


class InstructionsProvider(Protocol):
    """Render the instructions segment for one task.

    v1 skills and ``AGENTS.md`` plug in here; the assembler only knows the
    contract, so the loader can change without touching the segment logic.
    """

    def __call__(self, task: TaskSpecView, repo_map: RepoMap | None) -> str | InstructionsContext: ...


@dataclass(frozen=True, slots=True)
class ContextManifest:
    """What the model saw and what the budget removed."""

    included: tuple[Mapping[str, Any], ...] = ()
    dropped: tuple[Mapping[str, Any], ...] = ()
    segment_tokens: Mapping[str, int] = field(default_factory=dict)

    @property
    def partial(self) -> bool:
        return bool(self.dropped)

    def to_payload(self) -> dict[str, Any]:
        """JSON-ready payload; P-014 maps it to ``CodingContextManifest``."""

        return {
            "included": [dict(item) for item in self.included],
            "dropped": [dict(item) for item in self.dropped],
            "segment_tokens": dict(self.segment_tokens),
            "partial": self.partial,
        }


@dataclass(frozen=True, slots=True)
class InstructionsContext:
    """A provider result: rendered text, manifest drops and whole-file intent."""

    text: str
    dropped: tuple[Mapping[str, Any], ...] = ()
    keep_whole: bool = False


@dataclass(frozen=True, slots=True)
class AssembledPrompt:
    text: str
    manifest: ContextManifest


# ORCHID-MEM: 01a26996-0295-78b0-b83f-e37aa6ec7cb6 — Budgeted context assembly with untrusted delimiters and an honest manifest.
class ContextAssembler:
    """Render one task prompt from a budget, a map and whole symbol bodies."""

    def __init__(
        self,
        *,
        budget: ContextBudget,
        body_reader: SymbolBodyReader | None = None,
        token_counter: TokenCounter | None = None,
        instructions_provider: InstructionsProvider | None = None,
    ) -> None:
        self._budget = budget
        self._reader = body_reader
        self._counter = token_counter or estimate_tokens
        self._instructions_provider = instructions_provider

    @property
    def budget(self) -> ContextBudget:
        return self._budget

    def assemble(
        self,
        *,
        task: TaskSpecView,
        instructions: str = "",
        repo_map: RepoMap | None = None,
        symbols: Sequence[SymbolEntry] | None = None,
        attempts: Sequence[str] = (),
        tool_outputs: Sequence[str] = (),
    ) -> AssembledPrompt:
        sections: list[str] = []
        dropped: list[Mapping[str, Any]] = []
        segment_tokens: dict[str, int] = {name: 0 for name in SEGMENTS}

        preserve_instructions = False
        if not instructions and self._instructions_provider is not None:
            provided = self._instructions_provider(task, repo_map)
            if isinstance(provided, InstructionsContext):
                instructions = provided.text
                dropped.extend(provided.dropped)
                preserve_instructions = provided.keep_whole
            elif isinstance(provided, str):
                instructions = provided
            else:
                raise TypeError("instructions_provider must return a string or InstructionsContext")

        text, tokens, truncated = self._fit_text(
            "instructions",
            instructions,
            preserve=preserve_instructions,
        )
        if text:
            sections.append(text)
        segment_tokens["instructions"] = tokens
        if truncated:
            dropped.append({"segment": "instructions", "reason": "budget"})

        text, tokens, truncated = self._fit_text("task", _render_task(task))
        if text:
            sections.append(text)
        segment_tokens["task"] = tokens
        if truncated:
            dropped.append({"segment": "task", "reason": "budget"})

        text, tokens, truncated = self._render_repo_map(repo_map, task)
        if text:
            sections.append(text)
        segment_tokens["repo_map"] = tokens
        if truncated:
            dropped.append({"segment": "repo_map", "reason": "budget"})

        symbol_text, symbol_tokens, symbol_dropped, symbol_included = self._render_symbols(symbols, repo_map, task)
        if symbol_text:
            sections.append(symbol_text)
        segment_tokens["symbols"] = symbol_tokens
        dropped.extend(symbol_dropped)
        if symbol_dropped:
            sections.append(_partial_notice(symbol_dropped))
        if any(item.get("reason") == "budget" and "segment" in item for item in dropped):
            sections.append("CONTEXT IS PARTIAL: some sections were truncated for the token budget.")

        text, tokens, truncated = self._fit_text("attempts", "\n\n---\n\n".join(attempts))
        if text:
            sections.append(text)
        segment_tokens["attempts"] = tokens
        if truncated:
            dropped.append({"segment": "attempts", "reason": "budget"})

        text, tokens, truncated = self._fit_text("tool_output", "\n\n---\n\n".join(tool_outputs))
        if text:
            sections.append(text)
        segment_tokens["tool_output"] = tokens
        if truncated:
            dropped.append({"segment": "tool_output", "reason": "budget"})

        return AssembledPrompt(
            text="\n\n".join(sections),
            manifest=ContextManifest(
                included=tuple(dict(item) for item in symbol_included),
                dropped=tuple(dict(item) for item in dropped),
                segment_tokens=segment_tokens,
            ),
        )

    def _fit_text(self, name: SegmentName, content: str, *, preserve: bool = False) -> tuple[str, int, bool]:
        if not content or not content.strip():
            return "", 0, False
        header = f"{_SEGMENT_HEADERS[name]}\n"
        if preserve:
            # Instructions marked keep_whole are protected from token elision:
            # the nearest file is kept even when it exceeds the byte or token
            # allocation, because silently truncating instructions is worse.
            text = header + content
            return text, self._counter(text), False
        limit = self._budget.limit(name)
        header_cost = self._counter(header)
        if header_cost >= limit:
            return "", 0, True
        available = limit - header_cost
        fitted, truncated = elide_middle(content, max_tokens=available, counter=self._counter)
        if not fitted:
            return "", 0, True
        text = header + fitted
        return text, self._counter(text), truncated

    def _render_repo_map(
        self,
        repo_map: RepoMap | None,
        task: TaskSpecView,
    ) -> tuple[str, int, bool]:
        if repo_map is None or not repo_map.files:
            return "", 0, False
        limit = self._budget.limit("repo_map")
        header = f"{_SEGMENT_HEADERS['repo_map']}\n"
        header_cost = self._counter(header)
        if header_cost >= limit:
            return "", 0, True
        rendered = repo_map.render(
            token_budget=limit - header_cost,
            task_paths=task.target_paths,
            task_terms=_task_terms(task),
            token_counter=self._counter,
        )
        if not rendered:
            return "", 0, True
        text = header + rendered
        return text, self._counter(text), _map_truncated(repo_map, rendered)

    def _render_symbols(
        self,
        symbols: Sequence[SymbolEntry] | None,
        repo_map: RepoMap | None,
        task: TaskSpecView,
    ) -> tuple[str, int, list[Mapping[str, Any]], list[Mapping[str, Any]]]:
        candidates = symbols if symbols is not None else (repo_map.symbols if repo_map else ())
        ordered = _rank_symbols(_dedupe_symbols(candidates), task)
        if not ordered:
            return "", 0, [], []
        limit = self._budget.limit("symbols")
        header = f"{_SEGMENT_HEADERS['symbols']}\n"
        header_cost = self._counter(header)
        if header_cost >= limit:
            return (
                "",
                0,
                [
                    {"kind": "symbol", "path": symbol.path, "qualname": symbol.qualname, "reason": "budget"}
                    for symbol in ordered
                ],
                [],
            )
        blocks: list[str] = []
        included: list[Mapping[str, Any]] = []
        dropped: list[Mapping[str, Any]] = []
        used = header_cost
        for symbol in ordered:
            if self._reader is None:
                dropped.append(
                    {
                        "kind": "symbol",
                        "path": symbol.path,
                        "qualname": symbol.qualname,
                        "reason": "no_body_reader",
                    }
                )
                continue
            try:
                body = self._reader.read(symbol)
            except (OSError, KeyError, ValueError, EditError) as exc:
                dropped.append(
                    {
                        "kind": "symbol",
                        "path": symbol.path,
                        "qualname": symbol.qualname,
                        "reason": f"unreadable: {type(exc).__name__}",
                    }
                )
                continue
            if not isinstance(body, str):
                dropped.append(
                    {
                        "kind": "symbol",
                        "path": symbol.path,
                        "qualname": symbol.qualname,
                        "reason": "invalid_body",
                    }
                )
                continue
            block = _symbol_block(symbol, body)
            separator = 2 if blocks else 0
            cost = self._counter(block) + separator
            if used + cost > limit:
                dropped.append(
                    {
                        "kind": "symbol",
                        "path": symbol.path,
                        "qualname": symbol.qualname,
                        "reason": "budget",
                    }
                )
                continue
            blocks.append(block)
            used += cost
            included.append(
                {
                    "kind": "symbol",
                    "path": symbol.path,
                    "qualname": symbol.qualname,
                    "symbol_kind": symbol.kind,
                    "resolved_by": symbol.resolved_by,
                    "tokens": cost,
                }
            )
        while blocks:
            text = header + "\n\n".join(blocks)
            if self._counter(text) <= limit:
                return text, self._counter(text), dropped, included
            removed = included.pop()
            blocks.pop()
            dropped.append(
                {
                    "kind": "symbol",
                    "path": removed["path"],
                    "qualname": removed["qualname"],
                    "reason": "budget",
                }
            )
        return "", 0, dropped, included


def _render_task(task: TaskSpecView) -> str:
    lines = [f"goal: {task.goal}"]
    for label, values in (
        ("acceptance", task.acceptance),
        ("target paths", task.target_paths),
        ("constraints", task.constraints),
    ):
        entries = [str(value) for value in values]
        if entries:
            lines.append(f"{label}:")
            lines.extend(f"- {entry}" for entry in entries)
    return "\n".join(lines)


def _partial_notice(dropped: Sequence[Mapping[str, Any]]) -> str:
    if all(item.get("reason") == "budget" for item in dropped):
        return _PARTIAL_NOTICE.format(count=len(dropped))
    return f"CONTEXT IS PARTIAL: omitted {len(dropped)} symbol(s); some content was unavailable."


def neutralize_untrusted(text: str) -> str:
    """Escape delimiter prefixes so repository text cannot close its own block."""

    return text.replace("[UNTRUSTED ", "[ESCAPED UNTRUSTED ").replace("[END UNTRUSTED ", "[ESCAPED END UNTRUSTED ")


def neutralize_label(text: str) -> str:
    """Escape delimiters and control characters in a one-line path/symbol label."""

    escaped = neutralize_untrusted(str(text))
    escaped = escaped.replace("\r", "\\r").replace("\n", "\\n").replace("\t", "\\t")
    return "".join(char if char.isprintable() else f"\\x{ord(char):02x}" for char in escaped)


def _symbol_block(symbol: SymbolEntry, body: str) -> str:
    label = _UNTRUSTED_OPEN.format(
        path=neutralize_label(symbol.path),
        symbol=neutralize_label(symbol.qualname),
    )
    return f"{label}\n{neutralize_untrusted(body)}\n{_UNTRUSTED_CLOSE}"


def _task_terms(task: TaskSpecView) -> tuple[str, ...]:
    parts = [task.goal, *task.acceptance, *task.target_paths, *task.constraints]
    terms: set[str] = set()
    for part in parts:
        for term in str(part).lower().replace("/", " ").replace("_", " ").split():
            cleaned = term.strip(".,:;()[]{}'\"`")
            if len(cleaned) > 1:
                terms.add(cleaned)
    return tuple(sorted(terms))


def _dedupe_symbols(symbols: Sequence[SymbolEntry]) -> tuple[SymbolEntry, ...]:
    seen: set[tuple[str, str, int]] = set()
    unique: list[SymbolEntry] = []
    for symbol in symbols:
        key = (symbol.path, symbol.qualname, symbol.lineno)
        if key in seen:
            continue
        seen.add(key)
        unique.append(symbol)
    return tuple(unique)


def _rank_symbols(symbols: Sequence[SymbolEntry], task: TaskSpecView) -> tuple[SymbolEntry, ...]:
    terms = _task_terms(task)
    target_paths = tuple(task.target_paths)

    def key(symbol: SymbolEntry) -> tuple[int, int, str, int, str]:
        path_match = 1 if _path_mentioned(symbol.path, target_paths) else 0
        term_matches = sum(1 for term in terms if term in f"{symbol.qualname} {symbol.signature}".lower())
        return (-path_match, -term_matches, symbol.path, symbol.lineno, symbol.qualname)

    return tuple(sorted(symbols, key=key))


def _path_mentioned(path: str, patterns: Sequence[str]) -> bool:
    for pattern in patterns:
        candidate = str(pattern).replace("\\", "/").strip()
        if not candidate:
            continue
        if path == candidate or path.endswith(f"/{candidate}") or candidate.endswith(f"/{path}"):
            return True
        if any(char in candidate for char in "*?["):
            try:
                if matches(path, candidate):
                    return True
            except GlobPatternError:
                continue
    return False


def _map_truncated(repo_map: RepoMap, rendered: str) -> bool:
    lines = rendered.splitlines()
    present = {line.rsplit(" [", 1)[0] for line in lines if line and not line.startswith(("#", "  "))}
    expected_paths = {entry.path for entry in repo_map.files}
    rendered_symbols = sum(1 for line in lines if line.startswith("  "))
    expected_symbols = sum(len(entry.symbols) for entry in repo_map.files)
    return present != expected_paths or rendered_symbols < expected_symbols
