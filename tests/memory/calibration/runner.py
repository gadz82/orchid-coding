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
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

from orchid_ai.core.decision import OrchidDecisionError, OrchidDecisionModel

from orchid_coding.config.schema import PromotionConfig
from orchid_coding.memory.evaluator import MemoryEvaluationError, MemoryPromotionEvaluator, PromotionRubric

from .cases import CALIBRATION_CASES, CalibrationCase

__all__ = [
    "ENV_PROMOTION_MODEL",
    "CalibrationOutcome",
    "CalibrationReport",
    "main",
    "render_summary",
    "run_calibration",
]

ENV_PROMOTION_MODEL = "ORCHID_PROMOTION_MODEL"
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
        return {
            "model": self.model,
            "provider": self.provider,
            "auto_approve_confidence": self.auto_approve_confidence,
            "rubric": dict(self.rubric),
            "summary": self.summary_dict(),
            "cases": [item.to_dict() for item in self.outcomes],
        }


def _distribution(scope: str, confidence: float, auto_approve_confidence: float) -> ActualDisposition:
    if scope == "run":
        return "run"
    if scope == "global":
        return "human"
    if scope == "tenant":
        return "auto" if confidence >= auto_approve_confidence else "human"
    return "error"


async def run_calibration(
    decision_model: OrchidDecisionModel,
    *,
    cases: Sequence[CalibrationCase] = CALIBRATION_CASES,
    auto_approve_confidence: float = 0.8,
    rubric: PromotionRubric | None = None,
    timeout: float | None = 120.0,
) -> CalibrationReport:
    """Evaluate each labeled proposal and compare scope/gate disposition."""

    if not 0.0 <= auto_approve_confidence <= 1.0:
        raise ValueError("auto_approve_confidence must be a fraction between 0 and 1")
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
    return CalibrationReport(
        model=model,
        provider=provider,
        auto_approve_confidence=auto_approve_confidence,
        rubric=effective_rubric.as_dict(),
        outcomes=tuple(outcomes),
    )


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
    for name, value in sorted(report.rubric.items()):
        lines.append(f"| `{name}` | {value:.2f} |")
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
    report = asyncio.run(
        run_calibration(
            decision_model,
            auto_approve_confidence=args.auto_approve_confidence,
            timeout=args.timeout,
        )
    )
    text = json.dumps(report.to_dict(), indent=2, sort_keys=True) + "\n"
    if args.output:
        with open(args.output, "w", encoding="utf-8") as handle:
            handle.write(text)
    if args.summary:
        with open(args.summary, "w", encoding="utf-8") as handle:
            handle.write(render_summary(report))
    print(text, end="")
    if report.errors:
        print(f"calibration: {report.errors} evaluation error(s)", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
