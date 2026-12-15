"""Explicit memory promotion: proposals, evaluator and value objects."""

from __future__ import annotations

from .evaluator import (
    MemoryEvaluationError,
    MemoryPromotionEvaluator,
    PromotionEvaluation,
    PromotionRubric,
    build_promotion_state,
    promotion_questions,
    rubric_from_config,
)
from .gates import (
    MemoryAction,
    MemoryDecision,
    MemoryGate,
    MemoryGateError,
    demote_if_stale,
    is_stale,
    statements_conflict,
)
from .proposal import (
    EvidenceKind,
    EvidenceRef,
    PromotionKind,
    PromotionProposal,
    PromotionScope,
    ProposalError,
    promotion_scope_allowed,
)
from .service import MemoryDecisionError, MemoryPromotionService, PromotionOutcome

__all__ = [
    "EvidenceKind",
    "EvidenceRef",
    "MemoryAction",
    "MemoryDecision",
    "MemoryDecisionError",
    "MemoryEvaluationError",
    "MemoryGate",
    "MemoryGateError",
    "MemoryPromotionEvaluator",
    "MemoryPromotionService",
    "PromotionEvaluation",
    "PromotionKind",
    "PromotionOutcome",
    "PromotionProposal",
    "PromotionRubric",
    "PromotionScope",
    "ProposalError",
    "build_promotion_state",
    "demote_if_stale",
    "is_stale",
    "promotion_questions",
    "promotion_scope_allowed",
    "rubric_from_config",
    "statements_conflict",
]
