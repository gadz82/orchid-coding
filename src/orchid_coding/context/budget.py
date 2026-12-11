"""Token budget allocation and middle elision for context assembly.

The budget is expressed in tokens and split by the configured shares. A segment
never silently overruns its share: text that does not fit is elided in the
middle with a visible marker, and the assembler records the omission. Counters
are injectable; the default is the documented character heuristic used when a
model tokenizer is unavailable.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from math import ceil
from typing import Literal

from ..config.schema import ContextConfig

__all__ = [
    "SEGMENTS",
    "ContextBudget",
    "SegmentBudget",
    "SegmentName",
    "TokenCounter",
    "elide_middle",
    "estimate_tokens",
]

SegmentName = Literal[
    "instructions",
    "task",
    "repo_map",
    "symbols",
    "attempts",
    "tool_output",
]
SEGMENTS: tuple[SegmentName, ...] = (
    "instructions",
    "task",
    "repo_map",
    "symbols",
    "attempts",
    "tool_output",
)
TokenCounter = Callable[[str], int]
DEFAULT_ELISION_MARKER = "\n... [middle elided] ...\n"


def estimate_tokens(text: str) -> int:
    """The documented character heuristic: four characters per token, rounded up."""

    return ceil(len(text) / 4) if text else 0


def _prefix_within(text: str, max_tokens: int, counter: TokenCounter) -> str:
    if max_tokens <= 0:
        return ""
    low, high = 0, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        if counter(text[:middle]) <= max_tokens:
            low = middle
        else:
            high = middle - 1
    return text[:low]


def _suffix_within(text: str, max_tokens: int, counter: TokenCounter) -> str:
    if max_tokens <= 0:
        return ""
    low, high = 0, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        if counter(text[len(text) - middle :]) <= max_tokens:
            low = middle
        else:
            high = middle - 1
    return text[len(text) - low :] if low else ""


def elide_middle(
    text: str,
    *,
    max_tokens: int,
    counter: TokenCounter = estimate_tokens,
    marker: str = DEFAULT_ELISION_MARKER,
) -> tuple[str, bool]:
    """Fit text to ``max_tokens`` by eliding its middle, or return it unchanged."""

    if max_tokens <= 0:
        return "", bool(text)
    if counter(text) <= max_tokens:
        return text, False
    marker_cost = counter(marker)
    if max_tokens <= marker_cost:
        return marker if marker_cost <= max_tokens else "", True
    budget = max_tokens - marker_cost
    head_budget = budget // 2
    tail_budget = budget - head_budget
    head = _prefix_within(text, head_budget, counter)
    tail = _suffix_within(text, tail_budget, counter)
    if len(head) + len(tail) > len(text):
        head = head[: max(0, len(text) - len(tail))]
    head_limit, tail_limit = len(head), len(tail)
    result = f"{head}{marker}{tail}"
    if counter(result) > max_tokens:
        # A tokenizer need not be additive: the independently fitted head and
        # tail can still exceed the cap together. Find the largest combined
        # prefix/suffix that the counter accepts.
        low, high = 0, head_limit + tail_limit
        while low < high:
            middle = (low + high + 1) // 2
            candidate = _split_elision(text, marker, middle, head_limit, tail_limit)
            if counter(candidate) <= max_tokens:
                low = middle
            else:
                high = middle - 1
        result = _split_elision(text, marker, low, head_limit, tail_limit)
    return result, True


def _split_elision(text: str, marker: str, keep: int, head_limit: int, tail_limit: int) -> str:
    head_len = min(head_limit, keep // 2)
    tail_len = min(tail_limit, keep - head_len)
    tail = text[len(text) - tail_len :] if tail_len else ""
    return f"{text[:head_len]}{marker}{tail}"


@dataclass(frozen=True, slots=True)
class SegmentBudget:
    """The token allowance for one prompt segment."""

    name: SegmentName
    tokens: int

    def __post_init__(self) -> None:
        if self.tokens < 0:
            raise ValueError("a segment budget must not be negative")


@dataclass(frozen=True, slots=True)
class ContextBudget:
    """The total token budget and its per-segment shares."""

    total_tokens: int
    shares: Mapping[str, float]

    def __post_init__(self) -> None:
        if self.total_tokens <= 0:
            raise ValueError("context.total_tokens must be positive")
        missing = [name for name in SEGMENTS if name not in self.shares]
        if missing:
            raise ValueError(f"context.shares is missing segment(s): {', '.join(missing)}")
        unknown = sorted(set(self.shares) - set(SEGMENTS))
        if unknown:
            raise ValueError(f"context.shares has unknown segment(s): {', '.join(unknown)}")
        for name in SEGMENTS:
            if self.shares[name] < 0:
                raise ValueError(f"context.shares.{name} must not be negative")
        total = sum(self.shares[name] for name in SEGMENTS)
        if abs(total - 1.0) > 1e-9:
            raise ValueError(f"context.shares must sum to 1.0 (got {total:.6f})")

    @classmethod
    def from_config(cls, config: ContextConfig) -> ContextBudget:
        return cls(total_tokens=config.total_tokens, shares=config.shares.model_dump())

    def limit(self, name: SegmentName | str) -> int:
        if name not in SEGMENTS:
            raise ValueError(f"unknown context segment {name!r}")
        return int(self.total_tokens * self.shares[name])

    def segment(self, name: SegmentName | str) -> SegmentBudget:
        return SegmentBudget(name=name, tokens=self.limit(name))  # type: ignore[arg-type]

    def segments(self) -> tuple[SegmentBudget, ...]:
        return tuple(self.segment(name) for name in SEGMENTS)
