"""The ``memory_promotion`` decision-point adapter and deterministic rubric."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import ClassVar

from orchid_ai import (
    OrchidDecisionAnswer,
    OrchidDecisionModel,
    OrchidDecisionQuestion,
    OrchidDecisionResult,
    OrchidDecisionState,
)

from ..config.schema import PromotionConfig, PromotionRubricConfig
from .proposal import PromotionProposal, PromotionScope

__all__ = [
    "MemoryEvaluationError",
    "MemoryPromotionEvaluator",
    "PromotionEvaluation",
    "PromotionRubric",
    "build_promotion_state",
    "promotion_questions",
    "rubric_from_config",
]

_SCOPES = ("run", "tenant", "global")
_SCORE_RUBRIC = (
    "0.0 — no durable value",
    "0.25 — weak or narrow",
    "0.5 — plausible but situational",
    "0.75 — useful and likely durable",
    "1.0 — clearly durable, general and evidenced",
)


class MemoryEvaluationError(RuntimeError):
    """The promotion decision point returned no usable answer."""

    code: ClassVar[str] = "promotion_invalid"


@dataclass(frozen=True, slots=True)
class PromotionRubric:
    """Weights and labels sent to the decision point; configuration is data."""

    durability: float = 0.30
    generality: float = 0.25
    non_obviousness: float = 0.20
    evidence_strength: float = 0.15
    cost_of_being_wrong: float = 0.10

    @classmethod
    def from_config(cls, config: PromotionRubricConfig) -> PromotionRubric:
        return cls(
            durability=config.durability,
            generality=config.generality,
            non_obviousness=config.non_obviousness,
            evidence_strength=config.evidence_strength,
            cost_of_being_wrong=config.cost_of_being_wrong,
        )

    def __post_init__(self) -> None:
        for name in ("durability", "generality", "non_obviousness", "evidence_strength", "cost_of_being_wrong"):
            value = getattr(self, name)
            if not math.isfinite(value) or not 0.0 <= value <= 1.0:
                raise ValueError(f"promotion rubric weight {name} must be finite and within [0, 1]")
        total = (
            self.durability + self.generality + self.non_obviousness + self.evidence_strength + self.cost_of_being_wrong
        )
        if abs(total - 1.0) > 1e-6:
            raise ValueError(f"promotion rubric weights must sum to 1.0 (got {total:.6f})")

    def as_dict(self) -> dict[str, float]:
        return {
            "durability": self.durability,
            "generality": self.generality,
            "non_obviousness": self.non_obviousness,
            "evidence_strength": self.evidence_strength,
            "cost_of_being_wrong": self.cost_of_being_wrong,
        }


@dataclass(frozen=True, slots=True)
class PromotionEvaluation:
    """A score, rationale, recommended scope and the decision call metadata."""

    score: float
    rationale: str
    scope: PromotionScope
    model: str
    provider: str
    usage: Mapping[str, int]
    latency_ms: float = 0.0

    def meets_threshold(self, threshold: float) -> bool:
        return self.score >= threshold


def build_promotion_state(proposal: PromotionProposal, rubric: PromotionRubric) -> OrchidDecisionState:
    """Distil the proposal into JSON-safe state; no ambient repository read."""

    return OrchidDecisionState(
        text=proposal.statement,
        payload={
            "proposal": proposal.as_dict(),
            "rubric": rubric.as_dict(),
            "scope_options": list(_SCOPES),
        },
    )


def promotion_questions() -> tuple[OrchidDecisionQuestion, ...]:
    """The two named questions that make the decision auditable."""

    return (
        OrchidDecisionQuestion(
            name="memory_promotion",
            kind="score",
            instructions="Score how strongly this explicit proposal deserves promotion.",
            rubric=_SCORE_RUBRIC,
        ),
        OrchidDecisionQuestion(
            name="promotion_scope",
            kind="choice",
            instructions="Recommend the narrowest scope the evidence supports.",
            options=_SCOPES,
        ),
    )


# ORCHID-MEM: 01a274fd-15f5-7576-99de-f0ea8354cf4e — memory_promotion decision-point adapter: typed score/scope answer plus visible call metadata.
class MemoryPromotionEvaluator:
    """Adapter from a proposal to the framework's typed decision model."""

    def __init__(self, model: OrchidDecisionModel, *, rubric: PromotionRubric | None = None) -> None:
        self._model = model
        self._rubric = rubric or PromotionRubric()

    async def evaluate(
        self,
        proposal: PromotionProposal,
        *,
        timeout: float | None = None,
    ) -> PromotionEvaluation:
        state = build_promotion_state(proposal, self._rubric)
        result = await self._model.decide(state, promotion_questions(), timeout=timeout)
        score_answer = _answer(result, "memory_promotion")
        scope_answer = _answer(result, "promotion_scope")
        score = _score(score_answer)
        scope = _scope(scope_answer)
        return PromotionEvaluation(
            score=score,
            rationale=_rationale(proposal, score, scope, result),
            scope=scope,
            model=result.model,
            provider=result.provider,
            usage=dict(result.usage),
            latency_ms=result.latency_ms,
        )


def _answer(result: OrchidDecisionResult, name: str) -> OrchidDecisionAnswer:
    answer = result.answers.get(name)
    if answer is None:
        raise MemoryEvaluationError(f"decision result has no {name!r} answer")
    if answer.refusal:
        raise MemoryEvaluationError(f"{name} was refused: {answer.refusal}")
    return answer


def _score(answer: OrchidDecisionAnswer) -> float:
    if isinstance(answer.value, bool) or not isinstance(answer.value, (int, float)):
        raise MemoryEvaluationError("memory_promotion answer must be numeric")
    value = float(answer.value)
    upper = float(len(_SCORE_RUBRIC) - 1)
    if not 0.0 <= value <= upper:
        raise MemoryEvaluationError(f"memory_promotion score index must be within [0, {upper:g}]")
    return value / upper


def _scope(answer: OrchidDecisionAnswer) -> PromotionScope:
    if not isinstance(answer.value, str) or answer.value not in _SCOPES:
        raise MemoryEvaluationError(f"promotion_scope must be one of {', '.join(_SCOPES)}")
    return answer.value  # type: ignore[return-value]


def _rationale(
    proposal: PromotionProposal,
    score: float,
    scope: PromotionScope,
    result: OrchidDecisionResult,
) -> str:
    return (
        f"score={score:.3f}; scope={scope}; source={proposal.source_scope}; "
        f"evidence={len(proposal.evidence)}; confidence={proposal.confidence:.3f}; "
        f"model={result.model}"
    )


def rubric_from_config(config: PromotionConfig) -> PromotionRubric:
    """Convenience for composition roots; keeps config out of the value object."""

    return PromotionRubric.from_config(config.rubric)
