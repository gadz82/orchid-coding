"""The memory_promotion decision adapter, rubric config and call accounting."""

from __future__ import annotations

from collections.abc import Sequence

import pytest
from orchid_ai.core.decision import (
    OrchidDecisionAnswer,
    OrchidDecisionModel,
    OrchidDecisionQuestion,
    OrchidDecisionResult,
    OrchidDecisionState,
)
from orchid_ai.decision import StubDecisionModel

from orchid_coding.config.schema import CodingConfig, MemoryConfig, PromotionConfig, PromotionRubricConfig
from orchid_coding.memory.evaluator import (
    MemoryEvaluationError,
    MemoryPromotionEvaluator,
    PromotionRubric,
    build_promotion_state,
    promotion_questions,
    rubric_from_config,
)
from orchid_coding.memory.proposal import EvidenceRef, PromotionProposal


class FakeDecisionModel(OrchidDecisionModel):
    def __init__(self, result: OrchidDecisionResult | Exception) -> None:
        self.result = result
        self.calls: list[tuple[OrchidDecisionState, Sequence[OrchidDecisionQuestion]]] = []

    async def decide(
        self,
        state: OrchidDecisionState,
        questions: Sequence[OrchidDecisionQuestion],
        *,
        timeout: float | None = None,
    ) -> OrchidDecisionResult:
        del timeout
        self.calls.append((state, questions))
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def _proposal() -> PromotionProposal:
    return PromotionProposal(
        kind="convention",
        statement="The repository builds with make -C workspace-py.",
        evidence=(EvidenceRef("path", "Makefile"),),
        source_scope="run",
        proposed_scope="tenant",
        confidence=0.9,
    )


def _result(
    *,
    score: float = 3.0,
    scope: str = "tenant",
    refusal: str | None = None,
) -> OrchidDecisionResult:
    score_answer = OrchidDecisionAnswer(
        name="memory_promotion",
        kind="score",
        value=None if refusal else score,
        confidence=0.9,
        refusal=refusal,
    )
    scope_answer = OrchidDecisionAnswer(
        name="promotion_scope",
        kind="choice",
        value=None if refusal else scope,
        confidence=0.9,
        refusal=refusal,
    )
    return OrchidDecisionResult(
        answers={"memory_promotion": score_answer, "promotion_scope": scope_answer},
        provider="fake",
        model="bulk-model",
        usage={"calls": 1, "prompt_tokens": 12},
        latency_ms=3,
    )


@pytest.mark.asyncio
async def test_evaluation_returns_score_scope_rationale_and_usage() -> None:
    model = FakeDecisionModel(_result())
    evaluator = MemoryPromotionEvaluator(
        model,
        rubric=PromotionRubric(
            durability=0.4, generality=0.2, non_obviousness=0.2, evidence_strength=0.1, cost_of_being_wrong=0.1
        ),
    )

    evaluation = await evaluator.evaluate(_proposal())

    assert evaluation.score == pytest.approx(0.75)
    assert evaluation.scope == "tenant"
    assert "evidence=1" in evaluation.rationale
    assert evaluation.model == "bulk-model"
    assert evaluation.provider == "fake"
    assert evaluation.usage == {"calls": 1, "prompt_tokens": 12}
    assert evaluation.latency_ms == 3
    assert evaluation.meets_threshold(0.7) is True
    assert evaluation.meets_threshold(0.8) is False


@pytest.mark.asyncio
async def test_the_decision_state_contains_the_proposal_and_rubric() -> None:
    model = FakeDecisionModel(_result())
    evaluator = MemoryPromotionEvaluator(model)

    await evaluator.evaluate(_proposal())

    state, questions = model.calls[0]
    assert state.text == "The repository builds with make -C workspace-py."
    assert state.payload["proposal"]["kind"] == "convention"
    assert state.payload["rubric"]["durability"] == 0.3
    assert [question.name for question in questions] == ["memory_promotion", "promotion_scope"]
    assert questions[1].options == ("run", "tenant", "global")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result", [_result(score=5.0), _result(scope="planet"), _result(refusal="not enough evidence")]
)
async def test_unusable_decision_answers_are_typed_errors(result: OrchidDecisionResult) -> None:
    with pytest.raises(MemoryEvaluationError):
        await MemoryPromotionEvaluator(FakeDecisionModel(result)).evaluate(_proposal())


@pytest.mark.asyncio
async def test_a_stub_provider_score_index_normalises() -> None:
    model = StubDecisionModel(
        answers={
            "memory_promotion": {"score": 3.0},
            "promotion_scope": {"choice": "tenant"},
        }
    )

    evaluation = await MemoryPromotionEvaluator(model).evaluate(_proposal())

    assert evaluation.score == pytest.approx(0.75)
    assert evaluation.scope == "tenant"


@pytest.mark.asyncio
async def test_a_missing_answer_is_a_typed_error() -> None:
    result = _result()
    incomplete = OrchidDecisionResult(
        answers={"memory_promotion": result.answers["memory_promotion"]},
        provider="fake",
        model="bulk-model",
    )

    with pytest.raises(MemoryEvaluationError):
        await MemoryPromotionEvaluator(FakeDecisionModel(incomplete)).evaluate(_proposal())


def test_the_rubric_and_questions_are_configuration_data() -> None:
    config = PromotionConfig()
    rubric = rubric_from_config(config)

    assert rubric == PromotionRubric.from_config(config.rubric)
    assert [question.kind for question in promotion_questions()] == ["score", "choice"]
    state = build_promotion_state(_proposal(), rubric)
    assert state.payload["rubric"]["evidence_strength"] == 0.15


def test_memory_config_is_optional_and_strict() -> None:
    assert CodingConfig(enabled=False).memory is None
    config = CodingConfig(
        enabled=False,
        memory=MemoryConfig(promotion=PromotionConfig(enabled=True, expiry_days=30)),
    )

    assert config.memory is not None
    assert config.memory.promotion.expiry_days == 30


def test_rubric_weights_must_sum_to_one() -> None:
    with pytest.raises(ValueError, match="sum to 1.0"):
        PromotionRubricConfig(durability=0.5, generality=0.5, non_obviousness=0.5)
    with pytest.raises(ValueError, match="sum to 1.0"):
        PromotionRubric(durability=0.5, generality=0.5, non_obviousness=0.5)
    with pytest.raises(ValueError, match="finite"):
        PromotionRubric(
            durability=-0.1, generality=0.4, non_obviousness=0.3, evidence_strength=0.2, cost_of_being_wrong=0.2
        )


@pytest.mark.parametrize("field", ["auto_approve_confidence", "dedup_threshold"])
def test_promotion_thresholds_are_bounded(field: str) -> None:
    with pytest.raises(ValueError):
        PromotionConfig(**{field: 1.2})


def test_no_model_is_called_until_evaluate_is_explicitly_invoked() -> None:
    model = FakeDecisionModel(_result())
    evaluator = MemoryPromotionEvaluator(model)

    assert model.calls == []
    assert evaluator is not None
