"""Tests for the fixed promotion rubric calibration set and runner."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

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
from orchid_coding.memory.proposal import EvidenceRef, PromotionProposal
from tests.memory.calibration import (
    CALIBRATION_CASES,
    CALIBRATION_CASES_V1,
    DATASET_VERSION,
    ENV_PROMOTION_MODEL,
    CalibrationOutcome,
    CalibrationReport,
    ThresholdResult,
    assert_valid_dataset,
    dataset_hash,
    dataset_payload,
    evaluate_threshold_sweep,
    main,
    render_summary,
    render_threshold_sweep,
    run_calibration,
    run_candidate_sweep,
    select_default_decision,
    summarize_audit_rows,
    validate_dataset,
)

EVIDENCE_DIR = Path(__file__).resolve().parent / "evidence"
EVIDENCE_BASENAME = "2026-12-16-qwen2.5-coder-7b-calibration"
OFFLINE_EVIDENCE_BASENAME = "2026-12-16-dataset-v2-offline-sweep"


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


def _default_results(cases: Sequence[Any] = CALIBRATION_CASES) -> dict[str, tuple[float, str]]:
    results: dict[str, tuple[float, str]] = {}
    for case in cases:
        if case.expected_disposition == "auto":
            results[case.proposal.statement] = (3.6, "tenant")
        elif case.expected_scope == "global":
            results[case.proposal.statement] = (3.0, "global")
        elif case.expected_scope == "tenant":
            results[case.proposal.statement] = (3.0, "tenant")
        else:
            results[case.proposal.statement] = (1.0, "run")
    return results


def _model(results: dict[str, tuple[float, str]]) -> CalibrationDecisionModel:
    return CalibrationDecisionModel(results)


def test_calibration_set_is_versioned_labeled_and_valid() -> None:
    assert DATASET_VERSION == "2"
    assert len(CALIBRATION_CASES) >= 40
    assert len({case.id for case in CALIBRATION_CASES}) == len(CALIBRATION_CASES)
    assert {case.expected_disposition for case in CALIBRATION_CASES} == {"auto", "run", "human"}
    assert {case.expected_scope for case in CALIBRATION_CASES} == {"run", "tenant", "global"}
    for case in CALIBRATION_CASES:
        assert isinstance(case.proposal, PromotionProposal)
        assert case.proposal.evidence
        assert case.rationale.strip()
    assert validate_dataset(CALIBRATION_CASES) == ()
    assert_valid_dataset(CALIBRATION_CASES)
    with pytest.raises(ValueError):
        assert_valid_dataset(CALIBRATION_CASES[:-1])
    payload = dataset_payload(CALIBRATION_CASES)
    assert len(payload) == len(CALIBRATION_CASES)
    assert len(dataset_hash(CALIBRATION_CASES)) == 64
    assert dataset_hash(CALIBRATION_CASES) == dataset_hash(tuple(CALIBRATION_CASES))
    too_small = validate_dataset(CALIBRATION_CASES[:-1])
    assert any("at least 40" in error for error in too_small)
    original_ids = {case.id for case in CALIBRATION_CASES_V1}
    assert original_ids <= {case.id for case in CALIBRATION_CASES}
    kinds = {case.proposal.kind for case in CALIBRATION_CASES}
    assert kinds == {"convention", "gotcha", "repo_fact", "failure_pattern", "skill_refinement"}
    tiers = {case.model_tier for case in CALIBRATION_CASES}
    assert len(tiers) >= 2
    assert any(case.proposal.confidence == 0.8 for case in CALIBRATION_CASES)
    assert any(case.proposal.confidence < 0.8 for case in CALIBRATION_CASES)
    tags = {tag for case in CALIBRATION_CASES for tag in case.tags}
    assert {"durable", "run_only", "speculative", "overbroad", "global", "conflict", "expired", "stale"} <= tags


def test_dataset_validation_rejects_duplicates_secrets_and_raw_content() -> None:
    duplicate = (CALIBRATION_CASES[0], CALIBRATION_CASES[0])
    assert any("duplicate case id" in error for error in validate_dataset(duplicate))
    base = CALIBRATION_CASES[0]
    leaky = replace(
        base,
        proposal=replace(base.proposal, statement="Use api_key=sk-1234567890abcdef1234567890"),
    )
    assert any("secret-like" in error for error in validate_dataset((*CALIBRATION_CASES, leaky)))
    leaky_evidence = replace(
        base,
        proposal=replace(
            base.proposal,
            evidence=(EvidenceRef("path", "token=ghp_abcdefghijklmnopqrstuvwxyz0123456789"),),
        ),
    )
    assert any("secret-like" in error for error in validate_dataset((*CALIBRATION_CASES, leaky_evidence)))
    leaky_tag = replace(base, tags=("sk-1234567890abcdef1234567890",))
    assert any("secret-like" in error for error in validate_dataset((*CALIBRATION_CASES, leaky_tag)))
    raw_content = replace(
        base,
        proposal=replace(base.proposal, statement="def main():\n    return 1"),
    )
    assert any("raw repository content" in error for error in validate_dataset((*CALIBRATION_CASES, raw_content)))
    oversized = replace(base, rationale="x" * 400)
    assert any("oversized text" in error for error in validate_dataset((*CALIBRATION_CASES, oversized)))

    invalid_meta = [
        replace(base, expected_scope="other"),
        replace(base, expected_disposition="maybe"),
        replace(base, rationale=" "),
        replace(base, model_tier=" "),
    ]
    for broken in invalid_meta:
        errors = validate_dataset((*CALIBRATION_CASES, broken))
        assert errors
    narrow = tuple(
        replace(
            base,
            id=f"narrow_{index}",
            proposal=replace(base.proposal, statement=f"Narrow synthetic statement {index}."),
            expected_scope="tenant",
            expected_disposition="auto",
        )
        for index in range(40)
    )
    errors = validate_dataset(narrow)
    assert any("missing coverage for proposal kind" in error for error in errors)
    assert any("missing coverage for scope" in error for error in errors)
    assert any("missing coverage for disposition" in error for error in errors)
    assert any("at least two model tiers" in error for error in errors)


@pytest.mark.asyncio
async def test_the_calibration_runner_reports_matches_and_publishable_summary() -> None:
    report = await run_calibration(_model(_default_results()))
    total = len(CALIBRATION_CASES)

    assert report.cases == total
    assert report.model == "fake/calibration-model"
    assert report.provider == "fake"
    assert report.scope_matches == total
    assert report.disposition_matches == total
    assert report.false_positives == 0
    assert report.false_negatives == 0
    assert report.errors == 0
    assert report.mean_score == pytest.approx(
        sum(item.score for item in report.outcomes if item.score is not None) / total
    )
    assert report.dataset_version == DATASET_VERSION
    assert report.dataset_hash == dataset_hash(CALIBRATION_CASES)
    assert report.breakdowns is not None
    assert set(report.breakdowns) == {"by_kind", "by_model_tier", "by_model", "by_confidence"}
    assert report.breakdowns["by_kind"]["convention"]["cases"] > 0
    assert report.to_dict()["summary"]["cases"] == total
    assert report.to_dict()["dataset_version"] == "2"
    assert report.to_dict()["dataset_hash"] == report.dataset_hash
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
    assert f"Dataset: v2 (`{report.dataset_hash}`)" in text
    assert f"Scope accuracy: {total}/{total} (100%)" in text
    assert "False positives: 0" in text
    assert "## Breakdowns" in text
    assert "| `tenant_build_convention` | `tenant` | `auto`" in text
    assert "| `run_one_off_docker_race` | `run` | `run`" in text
    assert "| `global_cross_repo_claim` | `global` | `human`" in text


@pytest.mark.asyncio
async def test_the_calibration_runner_counts_false_positives_and_false_negatives() -> None:
    results = _default_results()
    results[CALIBRATION_CASES[3].proposal.statement] = (3.0, "tenant")
    results[CALIBRATION_CASES[0].proposal.statement] = (1.0, "run")

    report = await run_calibration(_model(results))
    total = len(CALIBRATION_CASES)

    assert report.false_positives == 1
    assert report.false_negatives == 1
    assert report.scope_matches == total - 2
    assert report.disposition_matches == total - 2
    by_id = {outcome.case_id: outcome for outcome in report.outcomes}
    assert by_id["run_one_off_docker_race"].false_positive is True
    assert by_id["run_one_off_docker_race"].disposition == "auto"
    assert by_id["tenant_build_convention"].false_negative is True
    assert by_id["tenant_build_convention"].disposition == "run"


@pytest.mark.asyncio
async def test_threshold_sweep_reproduces_baseline_and_boundary() -> None:
    report = await run_calibration(_model(_default_results()))

    sweep = evaluate_threshold_sweep(report, [0.8, 0.79, 0.81])

    assert [item.threshold for item in sweep] == [0.8, 0.79, 0.81]
    assert sweep[0].disposition_matches == report.disposition_matches
    assert sweep[0].false_positives == report.false_positives
    assert sweep[0].false_negatives == report.false_negatives
    assert sweep[1].disposition_matches <= report.disposition_matches
    assert sweep[1].false_positives >= 0
    assert sweep[2].disposition_matches < report.disposition_matches
    assert sweep[2].false_negatives > report.false_negatives
    assert "## Threshold sweep" in render_threshold_sweep(sweep)
    with pytest.raises(ValueError):
        evaluate_threshold_sweep(report, [1.5])


def test_audit_metrics_are_counts_only() -> None:
    summary = summarize_audit_rows(
        [
            {"status": "active", "auto_promoted": True},
            {"status": "stale", "auto_promoted": True},
            {"status": "rejected", "auto_promoted": True, "human_overridden": True},
            {"status": "conflicted", "auto_promoted": True},
            {"status": "active", "auto_promoted": False},
            {"status": "stale", "auto_promoted": False, "human_overridden": True},
            {"status": "active", "auto_promoted": False, "human_overridden": True},
            {"status": "stale"},
        ]
    )

    assert summary == {
        "total_rows": 8,
        "auto_promoted": 4,
        "auto_promoted_later_stale": 1,
        "auto_promoted_later_rejected": 1,
        "auto_promoted_later_conflicted": 1,
        "human_overridden": 1,
        "by_status": {"active": 1, "stale": 1, "rejected": 1, "conflicted": 1, "other": 0},
    }
    with pytest.raises(TypeError):
        summarize_audit_rows(["not-a-row"])  # type: ignore[list-item]


@pytest.mark.asyncio
async def test_candidate_sweep_selects_only_without_false_positive_regression() -> None:
    model = _model(_default_results())

    def _report(outcomes: Sequence[CalibrationOutcome], *, name: str = "fake") -> CalibrationReport:
        return CalibrationReport(
            model=name,
            provider="fake",
            auto_approve_confidence=0.8,
            rubric={
                "durability": 0.3,
                "generality": 0.25,
                "non_obviousness": 0.2,
                "evidence_strength": 0.15,
                "cost_of_being_wrong": 0.1,
            },
            outcomes=tuple(outcomes),
        )

    def _outcome(*, matches: bool, fp: bool = False, fn: bool = False) -> CalibrationOutcome:
        disposition = "auto" if fp else ("run" if fn else "human")
        return CalibrationOutcome(
            case_id="case",
            statement="statement",
            expected_scope="tenant",
            expected_disposition="auto" if fn else "run",
            proposed_scope="tenant",
            confidence=0.9,
            score=0.9,
            scope="tenant",
            disposition=disposition,
            scope_match=disposition == "auto" or matches,
            disposition_match=matches,
            false_positive=fp,
            false_negative=fn,
            rationale="fake",
            model="fake",
            provider="fake",
            latency_ms=1.0,
        )

    baseline = _report([_outcome(matches=False), _outcome(matches=False)])
    improved = _report([_outcome(matches=True), _outcome(matches=True)])
    with_fp = _report([_outcome(matches=True), _outcome(matches=True, fp=True)])

    retain = select_default_decision(baseline, [{"name": "with_fp", "report": with_fp}])
    assert retain["decision"] == "retain"
    assert retain["selected"] is None

    small_gain = select_default_decision(
        baseline,
        [{"name": "same", "report": baseline}],
        min_match_improvement=0.10,
    )
    assert small_gain["decision"] == "retain"

    change = select_default_decision(baseline, [{"name": "better", "report": improved}])
    assert change["decision"] == "change"
    assert change["selected"] == "better"

    sweep = await run_candidate_sweep(
        model,
        [
            {"name": "baseline", "baseline": True},
            {"name": "high_threshold", "auto_approve_confidence": 0.99},
        ],
        cases=CALIBRATION_CASES_V1,
    )
    assert sweep["baseline"]["name"] == "baseline"
    assert len(sweep["candidates"]) == 2
    assert sweep["decision"]["decision"] == "retain"
    assert len(model.calls) == len(CALIBRATION_CASES_V1)
    calls_before_weighted = len(model.calls)
    high_report = sweep["candidates"][1]["report"]
    assert high_report["summary"]["false_negatives"] > 0

    weighted = await run_candidate_sweep(
        model,
        [
            {"name": "baseline", "baseline": True},
            {
                "name": "durability_heavy",
                "rubric": {
                    "durability": 0.5,
                    "generality": 0.15,
                    "non_obviousness": 0.15,
                    "evidence_strength": 0.1,
                    "cost_of_being_wrong": 0.1,
                },
            },
        ],
        cases=CALIBRATION_CASES_V1,
    )
    assert weighted["decision"]["decision"] in {"change", "retain"}
    assert len(model.calls) - calls_before_weighted == 2 * len(CALIBRATION_CASES_V1)
    assert weighted["candidates"][1]["report"]["rubric"]["durability"] == 0.5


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

    total = len(CALIBRATION_CASES)
    assert exit_code == 0
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["summary"]["cases"] == total
    assert payload["summary"]["errors"] == 0
    assert payload["summary"]["scope_accuracy"] == 1.0
    assert payload["dataset_version"] == DATASET_VERSION
    assert payload["dataset_hash"] == dataset_hash(CALIBRATION_CASES)
    assert "breakdowns" in payload
    text = summary.read_text(encoding="utf-8")
    assert "Model: `fake/calibration-model`" in text
    assert "False positives: 0" in text


def test_the_calibration_cli_supports_thresholds_and_v1_dataset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FakeDecisionModel(CalibrationDecisionModel):
        def __init__(self, **kwargs: object) -> None:
            del kwargs
            super().__init__(_default_results(CALIBRATION_CASES_V1))

    monkeypatch.setenv(ENV_PROMOTION_MODEL, "fake/cli-model")
    monkeypatch.setattr("orchid_ai.llm_factory.build_chat_model", lambda *_args, **_kwargs: object())
    monkeypatch.setattr("orchid_ai.decision.llm.LLMDecisionModel", FakeDecisionModel)
    output = tmp_path / "calibration.json"
    summary = tmp_path / "calibration.md"

    exit_code = main(
        [
            "--dataset",
            "v1",
            "--thresholds",
            "0.7,0.8,0.9",
            "--output",
            str(output),
            "--summary",
            str(summary),
        ]
    )

    assert exit_code == 0
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["dataset_version"] == "1"
    assert payload["summary"]["cases"] == len(CALIBRATION_CASES_V1)
    assert [item["threshold"] for item in payload["threshold_sweep"]] == [0.7, 0.8, 0.9]
    assert "## Threshold sweep" in summary.read_text(encoding="utf-8")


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
    assert payload["summary"]["errors"] == len(CALIBRATION_CASES)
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
    by_case = {case.id: case for case in CALIBRATION_CASES_V1}
    assert [item["case_id"] for item in payload["cases"]] == [case.id for case in CALIBRATION_CASES_V1]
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
    assert defaults.rubric.model_dump() == PromotionConfig().rubric.model_dump()


@pytest.mark.asyncio
async def test_offline_dataset_v2_sweep_evidence_is_reproducible() -> None:
    payload = json.loads((EVIDENCE_DIR / f"{OFFLINE_EVIDENCE_BASENAME}.json").read_text(encoding="utf-8"))
    summary = (EVIDENCE_DIR / f"{OFFLINE_EVIDENCE_BASENAME}.md").read_text(encoding="utf-8")

    assert payload["kind"] == "offline-fake-model-calibration-sweep"
    assert payload["dataset_version"] == DATASET_VERSION
    assert payload["dataset_hash"] == dataset_hash(CALIBRATION_CASES)
    report_payload = payload["report"]
    outcomes = tuple(CalibrationOutcome(**item) for item in report_payload["cases"])
    report = CalibrationReport(
        model=report_payload["model"],
        provider=report_payload["provider"],
        auto_approve_confidence=report_payload["auto_approve_confidence"],
        rubric=report_payload["rubric"],
        outcomes=outcomes,
        dataset_version=report_payload["dataset_version"],
        dataset_hash=report_payload["dataset_hash"],
        breakdowns=report_payload["breakdowns"],
    )
    assert report.to_dict() == report_payload
    assert report.dataset_hash == dataset_hash(CALIBRATION_CASES)
    assert payload["summary"] == report.summary_dict()
    sweep = tuple(ThresholdResult(**item) for item in payload["threshold_sweep"])
    assert sweep == tuple(evaluate_threshold_sweep(report, [0.8, 0.9]))
    recomputed = await run_candidate_sweep(
        _model(_default_results()),
        [
            {"name": "defaults", "baseline": True},
            {"name": "threshold_0.9", "auto_approve_confidence": 0.9},
        ],
    )
    assert payload["decision"] == recomputed["decision"]
    assert payload["defaults_decision"] == recomputed["decision"]["decision"] == "retain"
    assert payload["decision_rationale"] == recomputed["decision"]["rationale"]
    assert recomputed["baseline"]["report"] == report_payload
    expected_md = (
        render_summary(report)
        + "\n"
        + render_threshold_sweep(sweep)
        + "\n> Offline fake-model calibration sweep; not a live model measurement. Shipped defaults are retained.\n"
    )
    assert summary == expected_md
    assert PromotionConfig().auto_approve_confidence == 0.8


def test_the_calibration_cli_requires_a_model_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(ENV_PROMOTION_MODEL, raising=False)
    monkeypatch.delenv("ORCHID_BENCHMARK_MODEL", raising=False)

    with pytest.raises(SystemExit) as exc_info:
        main([])

    assert exc_info.value.code == 2
