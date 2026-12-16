"""Tests for the fixed promotion rubric calibration set and runner."""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path

import pytest
from orchid_ai.core.decision import (
    OrchidDecisionAnswer,
    OrchidDecisionModel,
    OrchidDecisionQuestion,
    OrchidDecisionResult,
    OrchidDecisionState,
)

from orchid_coding.config.schema import PromotionConfig
from orchid_coding.memory.evaluator import MemoryEvaluationError
from orchid_coding.memory.proposal import PromotionProposal
from tests.memory.calibration import (
    CALIBRATION_CASES,
    ENV_PROMOTION_MODEL,
    CalibrationOutcome,
    CalibrationReport,
    main,
    render_summary,
    run_calibration,
)

EVIDENCE_DIR = Path(__file__).resolve().parent / "evidence"
EVIDENCE_BASENAME = "2026-12-16-qwen2.5-coder-7b-calibration"


class CalibrationDecisionModel(OrchidDecisionModel):
    """Return fixed score/scope answers keyed by the proposal statement."""

    def __init__(self, results: dict[str, tuple[float, str]]) -> None:
        self.results = results
        self.calls: list[str] = []

    async def decide(
        self,
        state: OrchidDecisionState,
        questions: Sequence[OrchidDecisionQuestion],
        *,
        timeout: float | None = None,
    ) -> OrchidDecisionResult:
        del timeout
        self.calls.append(state.text)
        score_index, scope = self.results[state.text]
        answers = {
            "memory_promotion": OrchidDecisionAnswer(
                name="memory_promotion", kind="score", value=score_index, confidence=0.9
            ),
            "promotion_scope": OrchidDecisionAnswer(name="promotion_scope", kind="choice", value=scope, confidence=0.9),
        }
        return OrchidDecisionResult(
            answers=answers,
            provider="fake",
            model="fake/calibration-model",
            latency_ms=1.0,
        )


def _default_results() -> dict[str, tuple[float, str]]:
    results: dict[str, tuple[float, str]] = {}
    for case in CALIBRATION_CASES:
        if case.expected_disposition == "auto":
            results[case.proposal.statement] = (3.6, "tenant")
        elif case.expected_scope == "global":
            results[case.proposal.statement] = (3.0, "global")
        elif case.id == "tenant_low_confidence":
            results[case.proposal.statement] = (3.0, "tenant")
        else:
            results[case.proposal.statement] = (1.0, "run")
    return results


def _model(results: dict[str, tuple[float, str]]) -> CalibrationDecisionModel:
    return CalibrationDecisionModel(results)


def test_calibration_set_is_fixed_labeled_and_valid() -> None:
    assert len(CALIBRATION_CASES) == 8
    assert len({case.id for case in CALIBRATION_CASES}) == 8
    assert {case.expected_disposition for case in CALIBRATION_CASES} == {"auto", "run", "human"}
    assert {case.expected_scope for case in CALIBRATION_CASES} == {"run", "tenant", "global"}
    for case in CALIBRATION_CASES:
        assert isinstance(case.proposal, PromotionProposal)
        assert case.proposal.evidence
        assert case.rationale.strip()
    assert sum(1 for case in CALIBRATION_CASES if case.expected_disposition == "auto") == 3


@pytest.mark.asyncio
async def test_the_calibration_runner_reports_matches_and_publishable_summary() -> None:
    report = await run_calibration(_model(_default_results()))

    assert report.cases == 8
    assert report.model == "fake/calibration-model"
    assert report.provider == "fake"
    assert report.scope_matches == 8
    assert report.disposition_matches == 8
    assert report.false_positives == 0
    assert report.false_negatives == 0
    assert report.errors == 0
    assert report.mean_score == pytest.approx(0.61875)
    assert report.to_dict()["summary"]["cases"] == 8
    assert report.rubric == {
        "durability": 0.30,
        "generality": 0.25,
        "non_obviousness": 0.20,
        "evidence_strength": 0.15,
        "cost_of_being_wrong": 0.10,
    }
    text = render_summary(report)
    assert "# Promotion rubric calibration report" in text
    assert "Model: `fake/calibration-model`" in text
    assert "Scope accuracy: 8/8 (100%)" in text
    assert "False positives: 0" in text
    assert "| `tenant_build_convention` | `tenant` | `auto`" in text
    assert "| `run_one_off_docker_race` | `run` | `run`" in text
    assert "| `global_cross_repo_claim` | `global` | `human`" in text


@pytest.mark.asyncio
async def test_the_calibration_runner_counts_false_positives_and_false_negatives() -> None:
    results = _default_results()
    results[CALIBRATION_CASES[3].proposal.statement] = (3.0, "tenant")
    results[CALIBRATION_CASES[0].proposal.statement] = (1.0, "run")

    report = await run_calibration(_model(results))

    assert report.false_positives == 1
    assert report.false_negatives == 1
    assert report.scope_matches == 6
    assert report.disposition_matches == 6
    by_id = {outcome.case_id: outcome for outcome in report.outcomes}
    assert by_id["run_one_off_docker_race"].false_positive is True
    assert by_id["run_one_off_docker_race"].disposition == "auto"
    assert by_id["tenant_build_convention"].false_negative is True
    assert by_id["tenant_build_convention"].disposition == "run"


@pytest.mark.asyncio
async def test_a_provider_failure_is_recorded_as_calibration_error() -> None:
    class RaisingDecisionModel(OrchidDecisionModel):
        async def decide(
            self,
            state: OrchidDecisionState,
            questions: Sequence[OrchidDecisionQuestion],
            *,
            timeout: float | None = None,
        ) -> OrchidDecisionResult:
            del state, questions, timeout
            raise MemoryEvaluationError("provider unavailable")

    report = await run_calibration(RaisingDecisionModel(), cases=(CALIBRATION_CASES[0],))

    assert report.cases == 1
    assert report.errors == 1
    assert report.outcomes[0].disposition == "error"
    assert "provider unavailable" in report.outcomes[0].error
    assert "Errors: 1" in render_summary(report)


def test_the_calibration_cli_writes_evidence_from_an_injected_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FakeDecisionModel(CalibrationDecisionModel):
        def __init__(self, **kwargs: object) -> None:
            del kwargs
            super().__init__(_default_results())

    monkeypatch.setenv(ENV_PROMOTION_MODEL, "fake/cli-model")
    monkeypatch.setattr("orchid_ai.llm_factory.build_chat_model", lambda *_args, **_kwargs: object())
    monkeypatch.setattr("orchid_ai.decision.llm.LLMDecisionModel", FakeDecisionModel)
    output = tmp_path / "calibration.json"
    summary = tmp_path / "calibration.md"

    exit_code = main(["--output", str(output), "--summary", str(summary)])

    assert exit_code == 0
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["summary"]["cases"] == 8
    assert payload["summary"]["errors"] == 0
    assert payload["summary"]["scope_accuracy"] == 1.0
    text = summary.read_text(encoding="utf-8")
    assert "Model: `fake/calibration-model`" in text
    assert "False positives: 0" in text


def test_the_calibration_cli_returns_one_when_model_calls_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class RaisingDecisionModel(OrchidDecisionModel):
        def __init__(self, **kwargs: object) -> None:
            del kwargs

        async def decide(
            self,
            state: OrchidDecisionState,
            questions: Sequence[OrchidDecisionQuestion],
            *,
            timeout: float | None = None,
        ) -> OrchidDecisionResult:
            del state, questions, timeout
            raise MemoryEvaluationError("provider unavailable")

    monkeypatch.setenv(ENV_PROMOTION_MODEL, "fake/cli-model")
    monkeypatch.setattr("orchid_ai.llm_factory.build_chat_model", lambda *_args, **_kwargs: object())
    monkeypatch.setattr("orchid_ai.decision.llm.LLMDecisionModel", RaisingDecisionModel)
    output = tmp_path / "calibration-errors.json"

    exit_code = main(["--output", str(output)])

    assert exit_code == 1
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["summary"]["errors"] == 8
    assert all(item["disposition"] == "error" for item in payload["cases"])


def test_the_calibration_cli_rejects_out_of_range_confidence(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV_PROMOTION_MODEL, "fake/model")

    with pytest.raises(SystemExit) as exc_info:
        main(["--auto-approve-confidence", "1.5"])

    assert exc_info.value.code == 2


def test_committed_calibration_evidence_is_consistent_and_defaults_are_retained() -> None:
    payload = json.loads((EVIDENCE_DIR / f"{EVIDENCE_BASENAME}.json").read_text(encoding="utf-8"))
    summary = (EVIDENCE_DIR / f"{EVIDENCE_BASENAME}.md").read_text(encoding="utf-8")
    outcomes = tuple(CalibrationOutcome(**item) for item in payload["cases"])
    report = CalibrationReport(
        model=payload["model"],
        provider=payload["provider"],
        auto_approve_confidence=payload["auto_approve_confidence"],
        rubric=payload["rubric"],
        outcomes=outcomes,
    )

    assert report.to_dict() == payload
    assert render_summary(report) == summary
    assert report.model == "ollama_chat/qwen2.5-coder:7b"
    by_case = {case.id: case for case in CALIBRATION_CASES}
    assert [item["case_id"] for item in payload["cases"]] == [case.id for case in CALIBRATION_CASES]
    for item in payload["cases"]:
        case = by_case[item["case_id"]]
        assert item["statement"] == case.proposal.statement
        assert item["expected_scope"] == case.expected_scope
        assert item["expected_disposition"] == case.expected_disposition
        assert item["proposed_scope"] == case.proposal.proposed_scope
        assert item["confidence"] == case.proposal.confidence
        if item["scope"] == "run":
            disposition = "run"
        elif item["scope"] == "global":
            disposition = "human"
        elif item["scope"] == "tenant":
            disposition = "auto" if item["confidence"] >= payload["auto_approve_confidence"] else "human"
        else:
            disposition = "error"
        assert item["disposition"] == disposition
        assert item["scope_match"] is (item["scope"] == case.expected_scope)
        assert item["disposition_match"] is (disposition == case.expected_disposition)
        assert item["false_positive"] is (disposition == "auto" and case.expected_disposition != "auto")
        assert item["false_negative"] is (disposition != "auto" and case.expected_disposition == "auto")
    assert report.cases == 8
    assert report.scope_matches == 3
    assert report.disposition_matches == 3
    assert report.false_positives == 0
    assert report.false_negatives == 3
    assert report.errors == 0
    assert "False negatives: 3" in summary

    defaults = PromotionConfig()
    assert defaults.auto_approve_confidence == 0.8 == payload["auto_approve_confidence"]
    assert defaults.rubric.model_dump() == {
        "durability": 0.30,
        "generality": 0.25,
        "non_obviousness": 0.20,
        "evidence_strength": 0.15,
        "cost_of_being_wrong": 0.10,
    }
    assert defaults.rubric.model_dump() == payload["rubric"]


def test_the_calibration_cli_requires_a_model_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(ENV_PROMOTION_MODEL, raising=False)
    monkeypatch.delenv("ORCHID_BENCHMARK_MODEL", raising=False)

    with pytest.raises(SystemExit) as exc_info:
        main([])

    assert exc_info.value.code == 2
