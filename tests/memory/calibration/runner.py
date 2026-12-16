"""Run the fixed promotion calibration set and render a publishable report.

The runner never imports a live provider at module import; tests inject a fake decision
model through ``MemoryPromotionEvaluator``. The CLI builds ``LLMDecisionModel`` only for
an explicit operator run with ``ORCHID_PROMOTION_MODEL`` (or ``ORCHID_BENCHMARK_MODEL``).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Literal

from orchid_ai.core.decision import OrchidDecisionError, OrchidDecisionModel

from orchid_coding.config.schema import PromotionConfig
from orchid_coding.memory.evaluator import MemoryEvaluationError, MemoryPromotionEvaluator, PromotionRubric

from .cases import CALIBRATION_CASES_V1, CalibrationCase
from .dataset_v2 import (
    CALIBRATION_CASES_V2,
    DATASET_VERSION,
)
from .dataset_v2 import (
    dataset_hash as compute_dataset_hash,
)

__all__ = [
    "CALIBRATION_CASES_V1",
    "CALIBRATION_CASES_V2",
    "DATASET_VERSION",
    "ENV_PROMOTION_MODEL",
    "CalibrationOutcome",
    "CalibrationReport",
    "ThresholdResult",
    "evaluate_threshold_sweep",
    "main",
    "render_summary",
    "run_calibration",
    "run_candidate_sweep",
    "select_default_decision",
    "summarize_audit_rows",
]

ENV_PROMOTION_MODEL = "ORCHID_PROMOTION_MODEL"
DEFAULT_MIN_MATCH_IMPROVEMENT = 0.10
ActualDisposition = Literal["run", "auto", "human", "error"]


@dataclass(frozen=True, slots=True)
class CalibrationOutcome:
    """One proposal's expected label and the model's evaluation."""

    case_id: str
    statement: str
    expected_scope: str
    expected_disposition: str
    proposed_scope: str
    confidence: float
    score: float | None
    scope: str
    disposition: ActualDisposition
    scope_match: bool
    disposition_match: bool
    false_positive: bool
    false_negative: bool
    rationale: str
    model: str
    provider: str
    latency_ms: float
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "statement": self.statement,
            "expected_scope": self.expected_scope,
            "expected_disposition": self.expected_disposition,
            "proposed_scope": self.proposed_scope,
            "confidence": self.confidence,
            "score": self.score,
            "scope": self.scope,
            "disposition": self.disposition,
            "scope_match": self.scope_match,
            "disposition_match": self.disposition_match,
            "false_positive": self.false_positive,
            "false_negative": self.false_negative,
            "rationale": self.rationale,
            "model": self.model,
            "provider": self.provider,
            "latency_ms": self.latency_ms,
            "error": self.error,
        }


@dataclass(frozen=True, slots=True)
class CalibrationReport:
    """Aggregate calibration evidence for one decision model and threshold."""

    model: str
    provider: str
    auto_approve_confidence: float
    rubric: dict[str, float]
    outcomes: tuple[CalibrationOutcome, ...]
    dataset_version: str | None = None
    dataset_hash: str | None = None
    breakdowns: Mapping[str, Any] | None = None
    audit: Mapping[str, Any] | None = None

    @property
    def cases(self) -> int:
        return len(self.outcomes)

    @property
    def scope_matches(self) -> int:
        return sum(1 for item in self.outcomes if item.scope_match)

    @property
    def disposition_matches(self) -> int:
        return sum(1 for item in self.outcomes if item.disposition_match)

    @property
    def false_positives(self) -> int:
        return sum(1 for item in self.outcomes if item.false_positive)

    @property
    def false_negatives(self) -> int:
        return sum(1 for item in self.outcomes if item.false_negative)

    @property
    def errors(self) -> int:
        return sum(1 for item in self.outcomes if item.disposition == "error")

    @property
    def mean_score(self) -> float:
        scores = [item.score for item in self.outcomes if item.score is not None]
        return sum(scores) / len(scores) if scores else 0.0

    def summary_dict(self) -> dict[str, Any]:
        total = self.cases
        return {
            "cases": total,
            "scope_matches": self.scope_matches,
            "scope_accuracy": self.scope_matches / total if total else 0.0,
            "disposition_matches": self.disposition_matches,
            "disposition_accuracy": self.disposition_matches / total if total else 0.0,
            "false_positives": self.false_positives,
            "false_negatives": self.false_negatives,
            "errors": self.errors,
            "mean_score": self.mean_score,
        }

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.model,
            "provider": self.provider,
            "auto_approve_confidence": self.auto_approve_confidence,
            "rubric": dict(self.rubric),
            "summary": self.summary_dict(),
            "cases": [item.to_dict() for item in self.outcomes],
        }
        if self.dataset_version is not None:
            payload["dataset_version"] = self.dataset_version
        if self.dataset_hash is not None:
            payload["dataset_hash"] = self.dataset_hash
        if self.breakdowns is not None:
            payload["breakdowns"] = dict(self.breakdowns)
        if self.audit is not None:
            payload["audit"] = dict(self.audit)
        return payload


@dataclass(frozen=True, slots=True)
class ThresholdResult:
    """Metrics after re-applying the deterministic gate distribution at one threshold."""

    threshold: float
    cases: int
    disposition_matches: int
    disposition_accuracy: float
    false_positives: int
    false_negatives: int
    errors: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "threshold": self.threshold,
            "cases": self.cases,
            "disposition_matches": self.disposition_matches,
            "disposition_accuracy": self.disposition_accuracy,
            "false_positives": self.false_positives,
            "false_negatives": self.false_negatives,
            "errors": self.errors,
        }


def _distribution(scope: str, confidence: float, auto_approve_confidence: float) -> ActualDisposition:
    if scope == "run":
        return "run"
    if scope == "global":
        return "human"
    if scope == "tenant":
        return "auto" if confidence >= auto_approve_confidence else "human"
    return "error"


def _empty_bucket() -> dict[str, int]:
    return {
        "cases": 0,
        "scope_matches": 0,
        "disposition_matches": 0,
        "false_positives": 0,
        "false_negatives": 0,
        "errors": 0,
    }


def _add_to_bucket(bucket: dict[str, int], outcome: CalibrationOutcome) -> None:
    bucket["cases"] += 1
    bucket["scope_matches"] += int(outcome.scope_match)
    bucket["disposition_matches"] += int(outcome.disposition_match)
    bucket["false_positives"] += int(outcome.false_positive)
    bucket["false_negatives"] += int(outcome.false_negative)
    bucket["errors"] += int(outcome.disposition == "error")


def _breakdowns(
    cases: Sequence[CalibrationCase],
    outcomes: Sequence[CalibrationOutcome],
    auto_approve_confidence: float,
) -> dict[str, Any]:
    by_id = {case.id: case for case in cases}
    groups = {
        "by_kind": {},
        "by_model_tier": {},
        "by_model": {},
        "by_confidence": {},
    }
    for outcome in outcomes:
        case = by_id.get(outcome.case_id)
        kind = case.proposal.kind if case is not None else "unknown"
        tier = case.model_tier if case is not None else "unknown"
        model = outcome.model or "(error)"
        confidence_bucket = (
            "at_or_above_threshold" if outcome.confidence >= auto_approve_confidence else "below_threshold"
        )
        for group_name, key in (
            ("by_kind", kind),
            ("by_model_tier", tier),
            ("by_model", model),
            ("by_confidence", confidence_bucket),
        ):
            bucket = groups[group_name].setdefault(str(key), _empty_bucket())
            _add_to_bucket(bucket, outcome)
    return {name: dict(sorted(buckets.items())) for name, buckets in groups.items()}


def summarize_audit_rows(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Count structural outcomes of auto-promoted rows without copying content.

    Each caller-supplied row is a structural projection with keys
    ``auto_promoted`` (bool), ``status`` (``active|stale|rejected|conflicted``)
    and optional ``human_overridden`` (bool). Unknown status labels collapse to
    ``other`` and no statement/content is copied.
    """

    status_buckets = ("active", "stale", "rejected", "conflicted", "other")
    status_counts: Counter[str] = Counter()
    auto_promoted = 0
    human_overridden = 0
    for row in rows:
        if not isinstance(row, Mapping):
            raise TypeError("audit rows must be mappings")
        if row.get("auto_promoted") is not True:
            continue
        auto_promoted += 1
        raw_status = row.get("status")
        status = raw_status.strip().lower() if isinstance(raw_status, str) else ""
        status_counts[status if status in status_buckets else "other"] += 1
        if row.get("human_overridden") is True:
            human_overridden += 1
    return {
        "total_rows": len(rows),
        "auto_promoted": auto_promoted,
        "auto_promoted_later_stale": status_counts.get("stale", 0),
        "auto_promoted_later_rejected": status_counts.get("rejected", 0),
        "auto_promoted_later_conflicted": status_counts.get("conflicted", 0),
        "human_overridden": human_overridden,
        "by_status": {name: status_counts.get(name, 0) for name in status_buckets},
    }


async def run_calibration(
    decision_model: OrchidDecisionModel,
    *,
    cases: Sequence[CalibrationCase] = CALIBRATION_CASES_V2,
    auto_approve_confidence: float = 0.8,
    rubric: PromotionRubric | None = None,
    timeout: float | None = 120.0,
    dataset_version: str | None = None,
    dataset_hash: str | None = None,
    audit_rows: Sequence[Mapping[str, Any]] | None = None,
) -> CalibrationReport:
    """Evaluate each labeled proposal and compare scope/gate disposition."""

    if not 0.0 <= auto_approve_confidence <= 1.0:
        raise ValueError("auto_approve_confidence must be a fraction between 0 and 1")
    if dataset_version is None and dataset_hash is None and cases is CALIBRATION_CASES_V2:
        dataset_version = DATASET_VERSION
        dataset_hash = compute_dataset_hash(cases)
    effective_rubric = rubric or PromotionRubric()
    evaluator = MemoryPromotionEvaluator(decision_model, rubric=effective_rubric)
    outcomes: list[CalibrationOutcome] = []
    for case in cases:
        proposal = case.proposal
        try:
            evaluation = await evaluator.evaluate(proposal, timeout=timeout)
        except (MemoryEvaluationError, OrchidDecisionError) as exc:
            # A typed decision/provider failure is calibration evidence, not a crash.
            outcomes.append(
                CalibrationOutcome(
                    case_id=case.id,
                    statement=proposal.statement,
                    expected_scope=case.expected_scope,
                    expected_disposition=case.expected_disposition,
                    proposed_scope=proposal.proposed_scope,
                    confidence=proposal.confidence,
                    score=None,
                    scope="",
                    disposition="error",
                    scope_match=False,
                    disposition_match=False,
                    false_positive=False,
                    false_negative=False,
                    rationale="",
                    model="",
                    provider="",
                    latency_ms=0.0,
                    error=f"{type(exc).__name__}: {exc}",
                )
            )
            continue
        disposition = _distribution(evaluation.scope, proposal.confidence, auto_approve_confidence)
        scope_match = evaluation.scope == case.expected_scope
        disposition_match = disposition == case.expected_disposition
        outcomes.append(
            CalibrationOutcome(
                case_id=case.id,
                statement=proposal.statement,
                expected_scope=case.expected_scope,
                expected_disposition=case.expected_disposition,
                proposed_scope=proposal.proposed_scope,
                confidence=proposal.confidence,
                score=evaluation.score,
                scope=evaluation.scope,
                disposition=disposition,
                scope_match=scope_match,
                disposition_match=disposition_match,
                false_positive=disposition == "auto" and case.expected_disposition != "auto",
                false_negative=disposition != "auto" and case.expected_disposition == "auto",
                rationale=evaluation.rationale,
                model=evaluation.model,
                provider=evaluation.provider,
                latency_ms=evaluation.latency_ms,
            )
        )
    model = next((item.model for item in outcomes if item.model), "")
    provider = next((item.provider for item in outcomes if item.provider), "")
    breakdowns = _breakdowns(cases, outcomes, auto_approve_confidence) if dataset_version is not None else None
    audit = summarize_audit_rows(audit_rows) if audit_rows is not None else None
    return CalibrationReport(
        model=model,
        provider=provider,
        auto_approve_confidence=auto_approve_confidence,
        rubric=effective_rubric.as_dict(),
        outcomes=tuple(outcomes),
        dataset_version=dataset_version,
        dataset_hash=dataset_hash,
        breakdowns=breakdowns,
        audit=audit,
    )


def evaluate_threshold_sweep(
    report: CalibrationReport,
    thresholds: Sequence[float],
) -> list[ThresholdResult]:
    """Recompute gate dispositions for thresholds without any model call."""

    results: list[ThresholdResult] = []
    for threshold in thresholds:
        if isinstance(threshold, bool) or not isinstance(threshold, (int, float)):
            raise TypeError("threshold must be a number between 0 and 1")
        value = float(threshold)
        if not 0.0 <= value <= 1.0:
            raise ValueError("threshold must be a fraction between 0 and 1")
        matches = false_positives = false_negatives = errors = 0
        for outcome in report.outcomes:
            if outcome.disposition == "error":
                errors += 1
                continue
            predicted = _distribution(outcome.scope, outcome.confidence, value)
            matches += int(predicted == outcome.expected_disposition)
            false_positives += int(predicted == "auto" and outcome.expected_disposition != "auto")
            false_negatives += int(predicted != "auto" and outcome.expected_disposition == "auto")
        total = len(report.outcomes)
        results.append(
            ThresholdResult(
                threshold=value,
                cases=total,
                disposition_matches=matches,
                disposition_accuracy=matches / total if total else 0.0,
                false_positives=false_positives,
                false_negatives=false_negatives,
                errors=errors,
            )
        )
    return results


def select_default_decision(
    baseline: CalibrationReport,
    candidates: Sequence[Mapping[str, Any]],
    *,
    min_match_improvement: float = DEFAULT_MIN_MATCH_IMPROVEMENT,
) -> dict[str, Any]:
    """Choose a candidate only with no FP regression and a measured match margin."""

    if not 0.0 <= min_match_improvement <= 1.0:
        raise ValueError("min_match_improvement must be a fraction between 0 and 1")
    baseline_total = baseline.cases
    baseline_accuracy = baseline.disposition_matches / baseline_total if baseline_total else 0.0
    evaluations: list[dict[str, Any]] = []
    selected: dict[str, Any] | None = None
    for index, candidate in enumerate(candidates):
        name = str(candidate.get("name") or f"candidate_{index}")
        report = candidate.get("report")
        if not isinstance(report, CalibrationReport):
            raise TypeError("each candidate needs a CalibrationReport under 'report'")
        total = report.cases
        accuracy = report.disposition_matches / total if total else 0.0
        improvement = accuracy - baseline_accuracy
        qualifies = (
            report.false_positives <= baseline.false_positives
            and report.disposition_matches > baseline.disposition_matches
            and improvement >= min_match_improvement - 1e-12
        )
        entry = {
            "name": name,
            "auto_approve_confidence": report.auto_approve_confidence,
            "rubric": dict(report.rubric),
            "disposition_matches": report.disposition_matches,
            "disposition_accuracy": accuracy,
            "match_improvement": improvement,
            "false_positives": report.false_positives,
            "false_negatives": report.false_negatives,
            "errors": report.errors,
            "qualifies": qualifies,
        }
        evaluations.append(entry)
        if qualifies and (
            selected is None
            or (entry["disposition_matches"], -entry["false_positives"], total)
            > (
                selected["disposition_matches"],
                -selected["false_positives"],
                selected["cases"],
            )
        ):
            selected = {**entry, "cases": total}
    if selected is None:
        return {
            "decision": "retain",
            "selected": None,
            "baseline": {
                "disposition_matches": baseline.disposition_matches,
                "disposition_accuracy": baseline_accuracy,
                "false_positives": baseline.false_positives,
                "false_negatives": baseline.false_negatives,
                "cases": baseline_total,
            },
            "min_match_improvement": min_match_improvement,
            "candidates": evaluations,
            "rationale": (
                "No candidate improved disposition matches by the required margin without regressing "
                "false positives; published defaults are retained."
            ),
        }
    return {
        "decision": "change",
        "selected": selected["name"],
        "baseline": {
            "disposition_matches": baseline.disposition_matches,
            "disposition_accuracy": baseline_accuracy,
            "false_positives": baseline.false_positives,
            "false_negatives": baseline.false_negatives,
            "cases": baseline_total,
        },
        "min_match_improvement": min_match_improvement,
        "candidates": evaluations,
        "rationale": (
            f"Candidate {selected['name']!r} improved disposition matches by {selected['match_improvement']:.2%} "
            "without increasing false positives."
        ),
    }


def _redistribute_report(
    report: CalibrationReport,
    outcomes: Sequence[CalibrationOutcome],
    threshold: float,
    cases: Sequence[CalibrationCase],
) -> CalibrationReport:
    """Rebuild a report at another threshold from the same model outcomes (no calls)."""

    redistributed: list[CalibrationOutcome] = []
    for item in outcomes:
        if item.disposition == "error":
            redistributed.append(item)
            continue
        disposition = _distribution(item.scope, item.confidence, threshold)
        redistributed.append(
            replace(
                item,
                disposition=disposition,
                disposition_match=disposition == item.expected_disposition,
                false_positive=disposition == "auto" and item.expected_disposition != "auto",
                false_negative=disposition != "auto" and item.expected_disposition == "auto",
            )
        )
    outcome_tuple = tuple(redistributed)
    breakdowns = _breakdowns(cases, outcome_tuple, threshold) if report.dataset_version is not None else None
    return replace(
        report,
        auto_approve_confidence=threshold,
        outcomes=outcome_tuple,
        breakdowns=breakdowns,
    )


async def run_candidate_sweep(
    decision_model: OrchidDecisionModel,
    candidates: Sequence[Mapping[str, Any]],
    *,
    cases: Sequence[CalibrationCase] = CALIBRATION_CASES_V2,
    timeout: float | None = 120.0,
    min_match_improvement: float = DEFAULT_MIN_MATCH_IMPROVEMENT,
) -> dict[str, Any]:
    """Evaluate candidate rubric/threshold configs and select a decision.

    Each candidate mapping has ``name``, optional ``auto_approve_confidence`` and
    optional ``rubric`` mapping, plus optional ``baseline: True`` to identify the
    reference. The model is called once per unique rubric over the dataset;
    threshold-only candidates reuse those outcomes via deterministic
    redistribution and make no additional model calls.
    """

    if not candidates:
        raise ValueError("candidate sweep needs at least one candidate")
    parsed: list[dict[str, Any]] = []
    for index, candidate in enumerate(candidates):
        name = str(candidate.get("name") or f"candidate_{index}")
        threshold = float(candidate.get("auto_approve_confidence", PromotionConfig().auto_approve_confidence))
        if not 0.0 <= threshold <= 1.0:
            raise ValueError("auto_approve_confidence must be a fraction between 0 and 1")
        raw_rubric = candidate.get("rubric")
        rubric = PromotionRubric(**dict(raw_rubric)) if isinstance(raw_rubric, Mapping) else PromotionRubric()
        rubric_key = tuple(sorted(rubric.as_dict().items()))
        parsed.append(
            {
                "name": name,
                "threshold": threshold,
                "rubric": rubric,
                "rubric_key": rubric_key,
                "baseline": candidate.get("baseline") is True,
            }
        )
    baseline_entry = next((entry for entry in parsed if entry["baseline"]), parsed[0])
    baseline_name = baseline_entry["name"]
    rubric_reports: dict[tuple[tuple[str, float], ...], CalibrationReport] = {}
    reports: list[tuple[str, CalibrationReport]] = []
    for entry in parsed:
        key = entry["rubric_key"]
        base_report = rubric_reports.get(key)
        if base_report is None:
            base_report = await run_calibration(
                decision_model,
                cases=cases,
                auto_approve_confidence=baseline_entry["threshold"],
                rubric=entry["rubric"],
                timeout=timeout,
            )
            rubric_reports[key] = base_report
        if entry["threshold"] == base_report.auto_approve_confidence:
            report = base_report
        else:
            report = _redistribute_report(base_report, base_report.outcomes, entry["threshold"], cases)
        reports.append((entry["name"], report))
    baseline_report = dict(reports)[baseline_name]
    others = [{"name": name, "report": report} for name, report in reports if name != baseline_name]
    decision = select_default_decision(
        baseline_report,
        others,
        min_match_improvement=min_match_improvement,
    )
    return {
        "baseline": {
            "name": baseline_name,
            "report": baseline_report.to_dict(),
        },
        "candidates": [{"name": name, "report": report.to_dict()} for name, report in reports],
        "decision": decision,
    }


def _confidence(value: str) -> float:
    try:
        number = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a number between 0 and 1") from exc
    if not 0.0 <= number <= 1.0:
        raise argparse.ArgumentTypeError("must be within [0, 1]")
    return number


def _score_text(score: float | None) -> str:
    return "—" if score is None else f"{score:.3f}"


def render_summary(report: CalibrationReport) -> str:
    """Render deterministic Markdown for the calibration evidence."""

    summary = report.summary_dict()
    lines = [
        "# Promotion rubric calibration report",
        "",
        f"- Model: `{report.model}`",
        f"- Provider: `{report.provider}`",
        f"- Auto-approve confidence: `{report.auto_approve_confidence:.2f}`",
    ]
    if report.dataset_version is not None:
        lines.append(f"- Dataset: v{report.dataset_version} (`{report.dataset_hash or 'unhashed'}`)")
    lines.extend(
        [
            f"- Cases: {report.cases}",
            f"- Scope accuracy: {report.scope_matches}/{report.cases} ({summary['scope_accuracy']:.0%})",
            (
                f"- Disposition accuracy: {report.disposition_matches}/{report.cases} "
                f"({summary['disposition_accuracy']:.0%})"
            ),
            f"- False positives: {report.false_positives}",
            f"- False negatives: {report.false_negatives}",
            f"- Errors: {report.errors}",
            f"- Mean score: {report.mean_score:.3f}",
            "",
            "## Rubric weights",
            "",
            "| Weight | Value |",
            "|---|---:|",
        ]
    )
    for name, value in sorted(report.rubric.items()):
        lines.append(f"| `{name}` | {value:.2f} |")
    if report.breakdowns is not None:
        lines.extend(
            [
                "",
                "## Breakdowns",
                "",
                "| Group | Key | Cases | Scope matches | Disposition matches | FP | FN | Errors |",
                "|---|---|---:|---:|---:|---:|---:|---:|",
            ]
        )
        for group_name in sorted(report.breakdowns):
            buckets = report.breakdowns[group_name]
            if not isinstance(buckets, Mapping):
                continue
            for key in sorted(buckets):
                bucket = buckets[key]
                lines.append(
                    f"| `{group_name}` | `{key}` | {bucket.get('cases', 0)} | {bucket.get('scope_matches', 0)} "
                    f"| {bucket.get('disposition_matches', 0)} | {bucket.get('false_positives', 0)} "
                    f"| {bucket.get('false_negatives', 0)} | {bucket.get('errors', 0)} |"
                )
    if report.audit is not None:
        lines.extend(
            [
                "",
                "## Audit metrics (read-only counts)",
                "",
                f"- Total rows: {report.audit.get('total_rows', 0)}",
                f"- Auto-promoted: {report.audit.get('auto_promoted', 0)}",
                f"- Later stale: {report.audit.get('auto_promoted_later_stale', 0)}",
                f"- Later rejected: {report.audit.get('auto_promoted_later_rejected', 0)}",
                f"- Later conflicted: {report.audit.get('auto_promoted_later_conflicted', 0)}",
                f"- Human overridden: {report.audit.get('human_overridden', 0)}",
            ]
        )
    lines.extend(
        [
            "",
            "## Cases",
            "",
            (
                "| Case | Expected scope | Expected disposition | Proposed scope | Confidence | Score "
                "| Model scope | Actual disposition | Scope match | Disposition match | FP | FN | Latency ms |"
            ),
            "|---|---|---|---|---:|---:|---|---|:---:|:---:|:---:|:---:|---:|",
        ]
    )
    for item in report.outcomes:
        lines.append(
            f"| `{item.case_id}` | `{item.expected_scope}` | `{item.expected_disposition}` "
            f"| `{item.proposed_scope}` | {item.confidence:.2f} | {_score_text(item.score)} "
            f"| `{item.scope or 'error'}` | `{item.disposition}` "
            f"| {'yes' if item.scope_match else 'no'} | {'yes' if item.disposition_match else 'no'} "
            f"| {1 if item.false_positive else 0} | {1 if item.false_negative else 0} | {item.latency_ms:.1f} |"
        )
    if report.errors:
        lines.extend(["", "## Errors", ""])
        for item in report.outcomes:
            if item.error:
                lines.append(f"- `{item.case_id}`: {item.error}")
    lines.append("")
    return "\n".join(lines)


def render_threshold_sweep(results: Sequence[ThresholdResult]) -> str:
    """Render threshold sweep metrics deterministically."""

    lines = [
        "## Threshold sweep",
        "",
        "| Threshold | Cases | Disposition matches | Accuracy | FP | FN | Errors |",
        "|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for result in results:
        lines.append(
            f"| {result.threshold:.2f} | {result.cases} | {result.disposition_matches} "
            f"| {result.disposition_accuracy:.0%} | {result.false_positives} "
            f"| {result.false_negatives} | {result.errors} |"
        )
    lines.append("")
    return "\n".join(lines)


def _threshold_list(value: str) -> list[float]:
    values: list[float] = []
    for item in value.split(","):
        text = item.strip()
        if not text:
            continue
        try:
            number = float(text)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"threshold {text!r} must be a number between 0 and 1") from exc
        if not 0.0 <= number <= 1.0:
            raise argparse.ArgumentTypeError(f"threshold {text!r} must be within [0, 1]")
        values.append(number)
    if not values:
        raise argparse.ArgumentTypeError("--thresholds needs at least one value")
    return values


def main(argv: Sequence[str] | None = None) -> int:
    """Run the calibration set against a real model selected by environment variable."""

    parser = argparse.ArgumentParser(description="Run the promotion rubric calibration set.")
    parser.add_argument(
        "--model",
        default=os.environ.get(ENV_PROMOTION_MODEL, os.environ.get("ORCHID_BENCHMARK_MODEL", "")),
        help=f"LiteLLM-style model id (default: {ENV_PROMOTION_MODEL} or ORCHID_BENCHMARK_MODEL)",
    )
    parser.add_argument("--output", type=os.path.abspath, help="write JSON calibration evidence")
    parser.add_argument("--summary", type=os.path.abspath, help="write Markdown summary")
    parser.add_argument(
        "--dataset",
        choices=["v1", "v2"],
        default="v2",
        help="calibration dataset version (default: v2)",
    )
    parser.add_argument(
        "--thresholds",
        type=_threshold_list,
        default=None,
        help="optional comma-separated auto_approve_confidence thresholds for a no-call sweep",
    )
    parser.add_argument(
        "--auto-approve-confidence",
        type=_confidence,
        default=PromotionConfig().auto_approve_confidence,
    )
    parser.add_argument("--timeout", type=float, default=120.0, help="per-decision timeout in seconds")
    args = parser.parse_args(argv)
    model_name = str(args.model).strip()
    if not model_name:
        parser.error(f"set {ENV_PROMOTION_MODEL} or ORCHID_BENCHMARK_MODEL to a real model id")

    from orchid_ai.decision.llm import LLMDecisionModel
    from orchid_ai.llm_factory import build_chat_model

    chat_model = build_chat_model(model_name, temperature=0.0)
    provider = model_name.split("/", 1)[0] if "/" in model_name else "unknown"
    decision_model = LLMDecisionModel(
        chat_model=chat_model,
        model=model_name,
        provider=provider,
        timeout=args.timeout,
    )
    cases = CALIBRATION_CASES_V1 if args.dataset == "v1" else CALIBRATION_CASES_V2
    dataset_version = "1" if args.dataset == "v1" else DATASET_VERSION
    report = asyncio.run(
        run_calibration(
            decision_model,
            cases=cases,
            auto_approve_confidence=args.auto_approve_confidence,
            timeout=args.timeout,
            dataset_version=dataset_version,
            dataset_hash=compute_dataset_hash(cases),
        )
    )
    sweep = evaluate_threshold_sweep(report, args.thresholds) if args.thresholds else []
    payload = report.to_dict()
    if sweep:
        payload["threshold_sweep"] = [result.to_dict() for result in sweep]
    text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    if args.output:
        with open(args.output, "w", encoding="utf-8") as handle:
            handle.write(text)
    if args.summary:
        summary_text = render_summary(report)
        if sweep:
            summary_text += "\n" + render_threshold_sweep(sweep)
        with open(args.summary, "w", encoding="utf-8") as handle:
            handle.write(summary_text)
    print(text, end="")
    if report.errors:
        print(f"calibration: {report.errors} evaluation error(s)", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
