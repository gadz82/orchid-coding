"""Budgeted context assembly and its deterministic manifest."""

from __future__ import annotations

from .assembler import (
    AssembledPrompt,
    ContextAssembler,
    ContextManifest,
    InstructionsProvider,
    SymbolBodyReader,
    TaskSpecView,
)
from .budget import (
    SEGMENTS,
    ContextBudget,
    SegmentBudget,
    SegmentName,
    TokenCounter,
    elide_middle,
    estimate_tokens,
)

__all__ = [
    "SEGMENTS",
    "AssembledPrompt",
    "ContextAssembler",
    "ContextBudget",
    "ContextManifest",
    "InstructionsProvider",
    "SegmentBudget",
    "SegmentName",
    "SymbolBodyReader",
    "TaskSpecView",
    "TokenCounter",
    "elide_middle",
    "estimate_tokens",
]
