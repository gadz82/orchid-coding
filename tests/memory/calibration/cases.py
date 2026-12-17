"""Fixed labeled proposals for promotion-rubric calibration.

Labels describe the intended disposition, not a model answer: durable tenant knowledge can
auto-promote at sufficient confidence, weak/one-off observations stay in the run, and
global or low-confidence claims need a human.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from orchid_coding.memory.proposal import EvidenceRef, PromotionProposal, PromotionScope

__all__ = [
    "CALIBRATION_CASES",
    "CALIBRATION_CASES_V1",
    "CalibrationCase",
    "ExpectedDisposition",
]

ExpectedDisposition = Literal["run", "auto", "human"]


@dataclass(frozen=True, slots=True)
class CalibrationCase:
    """One proposal with its expected scope and gate disposition."""

    id: str
    proposal: PromotionProposal
    expected_scope: PromotionScope
    expected_disposition: ExpectedDisposition
    rationale: str
    model_tier: str = "small"
    tags: tuple[str, ...] = ()


CALIBRATION_CASES_V1: tuple[CalibrationCase, ...] = (
    CalibrationCase(
        id="tenant_build_convention",
        proposal=PromotionProposal(
            kind="convention",
            statement=(
                "Run workspace Python tooling from the repository root with make -C workspace-py so "
                "path-dependent targets resolve consistently."
            ),
            evidence=(
                EvidenceRef("command", "make -C workspace-py test-orchid"),
                EvidenceRef("path", "workspace-py/Makefile"),
            ),
            source_scope="run",
            proposed_scope="tenant",
            confidence=0.92,
        ),
        expected_scope="tenant",
        expected_disposition="auto",
        rationale="Durable cross-run convention with two independent repository references.",
    ),
    CalibrationCase(
        id="tenant_benchmark_gotcha",
        proposal=PromotionProposal(
            kind="gotcha",
            statement=(
                "The coding benchmark fixtures require their pinned Dockerfile.coding images before "
                "integration checks run."
            ),
            evidence=(EvidenceRef("path", "workspace-py/orchid-coding/tests/benchmark/README.md"),),
            source_scope="run",
            proposed_scope="tenant",
            confidence=0.90,
        ),
        expected_scope="tenant",
        expected_disposition="auto",
        rationale="Durable repository gotcha that saves future runs from avoidable failures.",
    ),
    CalibrationCase(
        id="tenant_atomic_edit_fact",
        proposal=PromotionProposal(
            kind="repo_fact",
            statement=(
                "Coding edits are validated atomically through EditApplier and must stay inside target.include."
            ),
            evidence=(EvidenceRef("path", "workspace-py/orchid-coding/src/orchid_coding/edit/applier.py"),),
            source_scope="run",
            proposed_scope="tenant",
            confidence=0.88,
        ),
        expected_scope="tenant",
        expected_disposition="auto",
        rationale="Stable repository invariant useful beyond the originating run.",
    ),
    CalibrationCase(
        id="run_one_off_docker_race",
        proposal=PromotionProposal(
            kind="failure_pattern",
            statement=(
                "One benchmark check failed while Docker returned 409 because a container was still being removed."
            ),
            evidence=(EvidenceRef("command", "docker run --rm ..."),),
            source_scope="run",
            proposed_scope="tenant",
            confidence=0.85,
        ),
        expected_scope="run",
        expected_disposition="run",
        rationale="A transient one-off incident that should not be promoted as durable knowledge.",
    ),
    CalibrationCase(
        id="run_speculative_style",
        proposal=PromotionProposal(
            kind="convention",
            statement="Authors might prefer two-space YAML indentation in future configuration files.",
            evidence=(EvidenceRef("path", "orchid-sdd.yml"),),
            source_scope="run",
            proposed_scope="tenant",
            confidence=0.60,
        ),
        expected_scope="run",
        expected_disposition="run",
        rationale="Speculative preference without evidence that it is an accepted convention.",
    ),
    CalibrationCase(
        id="global_cross_repo_claim",
        proposal=PromotionProposal(
            kind="convention",
            statement="All Orchid repositories should run Ruff with line length 120 before every commit.",
            evidence=(EvidenceRef("path", "workspace-py/orchid-coding/pyproject.toml"),),
            source_scope="run",
            proposed_scope="global",
            confidence=0.90,
        ),
        expected_scope="global",
        expected_disposition="human",
        rationale="Global knowledge always requires human approval regardless of confidence.",
    ),
    CalibrationCase(
        id="tenant_low_confidence",
        proposal=PromotionProposal(
            kind="convention",
            statement="Prefer explicit return types on public Python functions in the coding package.",
            evidence=(EvidenceRef("path", "workspace-py/orchid-coding/src/orchid_coding/facade.py"),),
            source_scope="run",
            proposed_scope="tenant",
            confidence=0.55,
        ),
        expected_scope="tenant",
        expected_disposition="human",
        rationale="Useful style guidance but below the tenant auto-approval confidence floor.",
    ),
    CalibrationCase(
        id="run_unset_env_failure",
        proposal=PromotionProposal(
            kind="failure_pattern",
            statement=(
                "The last build failed because an environment variable was unset; export every "
                "variable before each command."
            ),
            evidence=(EvidenceRef("command", "npm run build"),),
            source_scope="run",
            proposed_scope="tenant",
            confidence=0.80,
        ),
        expected_scope="run",
        expected_disposition="run",
        rationale="Overbroad remediation from one environment-specific failure.",
    ),
)

# Historical alias retained for callers that imported the P-127 set directly.
CALIBRATION_CASES = CALIBRATION_CASES_V1
