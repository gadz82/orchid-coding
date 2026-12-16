"""Council pipeline contract validation and compilation over public pipeline APIs.

The operator authors a named ``pipelines.definitions`` entry using the existing
runtime's ``map`` and ``decision`` jobs; this module validates the locked
contract before compiling it with ``compile_pipeline``. It never imports
``orchid_ai.core`` and never executes the pipeline.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from orchid_ai.config.schema_pipeline import (
    OrchidPipelineDecisionJobConfig,
    OrchidPipelineDeterministicJobConfig,
    OrchidPipelineMapJobConfig,
    OrchidPipelinesConfig,
)
from orchid_ai.pipeline.definition import CompiledPipeline, compile_pipeline
from pydantic import ValidationError

from ..config.schema import CouncilConfig
from .agents import CouncilConfigError, CouncilRoles

__all__ = [
    "COUNCIL_JUDGE_DECISION_MODEL",
    "COUNCIL_JUDGE_JOB",
    "COUNCIL_JUDGE_LABEL",
    "COUNCIL_PROPOSE_JOB",
    "COUNCIL_PROPOSE_STEP",
    "COUNCIL_PROPOSE_TEMPLATE",
    "CompiledCouncil",
    "CouncilBudget",
    "CouncilPipelineError",
    "compile_council_pipeline",
    "council_expected_labels",
]

COUNCIL_JUDGE_DECISION_MODEL = "council_judge"
COUNCIL_JUDGE_JOB = "judge"
COUNCIL_JUDGE_LABEL = "no_valid"
COUNCIL_PROPOSE_JOB = "propose"
COUNCIL_PROPOSE_STEP = "orchid_coding.council.steps.propose_candidate"
COUNCIL_PROPOSE_TEMPLATE = "propose_one"


class CouncilPipelineError(CouncilConfigError):
    """The configured council pipeline violates the locked contract."""

    code = "config_invalid"


@dataclass(frozen=True, slots=True)
class CouncilBudget:
    """Council budgets carried alongside the compiled pipeline."""

    max_concurrency: int
    timeout_seconds: float
    max_calls: int
    max_tokens_per_task: int


@dataclass(frozen=True, slots=True)
class CompiledCouncil:
    """Compiled council pipeline, resolved roles, labels and budgets."""

    pipeline: CompiledPipeline
    roles: CouncilRoles
    config: CouncilConfig
    budget: CouncilBudget
    labels: tuple[str, ...]


def council_expected_labels(proposer_count: int) -> tuple[str, ...]:
    """Return the exact label list for ``proposer_count`` proposals."""

    if proposer_count < 2:
        raise CouncilPipelineError("council requires at least two proposers")
    return tuple(f"proposal_{index}" for index in range(proposer_count)) + (COUNCIL_JUDGE_LABEL,)


def _load_pipelines(
    document: Mapping[str, Any],
    pipelines: OrchidPipelinesConfig | None,
) -> OrchidPipelinesConfig:
    if pipelines is not None:
        return pipelines
    raw = document.get("pipelines") if isinstance(document, Mapping) else None
    if raw is None:
        raise CouncilPipelineError(
            "coding.council requires a top-level 'pipelines:' block with the configured council definition"
        )
    if not isinstance(raw, Mapping):
        raise CouncilPipelineError("the top-level 'pipelines:' block must be a mapping")
    try:
        return OrchidPipelinesConfig.model_validate(dict(raw))
    except ValidationError as exc:
        raise CouncilPipelineError(f"invalid pipelines configuration: {exc}") from exc


def _validate_jobs(definition: Any, council: CouncilConfig, roles: CouncilRoles) -> tuple[Any, tuple[str, ...]]:
    jobs = getattr(definition, "jobs", None)
    if not isinstance(jobs, Mapping):
        raise CouncilPipelineError("council pipeline definition has no jobs")
    propose = jobs.get(COUNCIL_PROPOSE_JOB)
    if not isinstance(propose, OrchidPipelineMapJobConfig):
        raise CouncilPipelineError(f"council pipeline must define map job {COUNCIL_PROPOSE_JOB!r} (assembled by 'map')")
    if propose.job != COUNCIL_PROPOSE_TEMPLATE:
        raise CouncilPipelineError(
            f"council map job {COUNCIL_PROPOSE_JOB!r} must use template job {COUNCIL_PROPOSE_TEMPLATE!r}"
        )
    if propose.over != "input.proposers":
        raise CouncilPipelineError(f"council map job {COUNCIL_PROPOSE_JOB!r} must fan out over 'input.proposers'")
    template = jobs.get(COUNCIL_PROPOSE_TEMPLATE)
    if not isinstance(template, OrchidPipelineDeterministicJobConfig):
        raise CouncilPipelineError(
            f"council pipeline must define deterministic template job {COUNCIL_PROPOSE_TEMPLATE!r}"
        )
    if template.uses != COUNCIL_PROPOSE_STEP:
        raise CouncilPipelineError(
            f"council template job {COUNCIL_PROPOSE_TEMPLATE!r} must use {COUNCIL_PROPOSE_STEP!r}"
        )
    judge = jobs.get(COUNCIL_JUDGE_JOB)
    if not isinstance(judge, OrchidPipelineDecisionJobConfig):
        raise CouncilPipelineError(f"council pipeline must define decision job {COUNCIL_JUDGE_JOB!r}")
    if judge.decision_model != COUNCIL_JUDGE_DECISION_MODEL:
        raise CouncilPipelineError(f"council judge job must reference decision_model {COUNCIL_JUDGE_DECISION_MODEL!r}")
    expected = council_expected_labels(len(roles.proposers))
    if tuple(judge.labels) != expected:
        raise CouncilPipelineError(
            f"council judge labels must be exactly {list(expected)!r} (matching {len(roles.proposers)} proposers)"
        )
    if judge.fallback != COUNCIL_JUDGE_LABEL:
        raise CouncilPipelineError(f"council judge fallback must be {COUNCIL_JUDGE_LABEL!r}")
    if judge.context_from != "jobs.propose.output":
        raise CouncilPipelineError("council judge context_from must be 'jobs.propose.output'")
    if tuple(judge.depends_on) != (COUNCIL_PROPOSE_JOB,):
        raise CouncilPipelineError("council judge must depend on 'propose'")
    if judge.branches:
        raise CouncilPipelineError("council judge must not declare branches; the orchestrator handles selection")
    return propose, expected


# ORCHID-MEM: 01a28029-61b3-7a78-8421-8f99236d7d36 — Council pipeline contract validation and compilation over public pipeline runtime.
def compile_council_pipeline(
    document: Mapping[str, Any],
    council: CouncilConfig,
    roles: CouncilRoles,
    *,
    pipelines: OrchidPipelinesConfig | None = None,
    resolve_import: Callable[[str], Any] | None = None,
) -> CompiledCouncil:
    """Validate the locked council pipeline contract and compile it.

    ``resolve_import`` is injectable for tests; production uses the framework's
    public class resolution to load ``propose_candidate``. Compilation is
    validation only and performs no model call or worktree write.
    """

    if not isinstance(council, CouncilConfig):
        raise CouncilPipelineError("council configuration is missing")
    if not isinstance(roles, CouncilRoles):
        raise CouncilPipelineError("council roles must be resolved before compiling the pipeline")
    block = _load_pipelines(document, pipelines)
    if not block.enabled:
        raise CouncilPipelineError("pipelines.enabled is false; council pipeline is disabled")
    definition = block.definitions.get(council.pipeline)
    if definition is None:
        raise CouncilPipelineError(f"council pipeline {council.pipeline!r} is not defined under pipelines.definitions")
    if not definition.enabled:
        raise CouncilPipelineError(f"council pipeline {council.pipeline!r} is disabled")
    propose, labels = _validate_jobs(definition, council, roles)

    try:
        compiled = compile_pipeline(
            council.pipeline,
            definition,
            pipelines=block,
            deps=None,
            resolve_import=resolve_import,
        )
    except Exception as exc:
        raise CouncilPipelineError(f"council pipeline {council.pipeline!r} failed to compile: {exc}") from exc

    limits = compiled.limits
    if council.max_concurrency > limits.max_parallel:
        raise CouncilPipelineError(
            f"coding.council.max_concurrency={council.max_concurrency} exceeds the effective "
            f"pipeline max_parallel={limits.max_parallel}"
        )
    if propose.concurrency > council.max_concurrency:
        raise CouncilPipelineError(
            f"council map job concurrency={propose.concurrency} exceeds coding.council.max_concurrency="
            f"{council.max_concurrency}"
        )
    if limits.timeout_seconds is not None and council.timeout_seconds > limits.timeout_seconds:
        raise CouncilPipelineError(
            f"coding.council.timeout_seconds={council.timeout_seconds} exceeds the effective pipeline "
            f"timeout_seconds={limits.timeout_seconds}"
        )
    if limits.max_llm_calls is not None and council.max_calls > limits.max_llm_calls:
        raise CouncilPipelineError(
            f"coding.council.max_calls={council.max_calls} exceeds the effective pipeline "
            f"max_llm_calls={limits.max_llm_calls}"
        )
    budget = CouncilBudget(
        max_concurrency=council.max_concurrency,
        timeout_seconds=float(council.timeout_seconds),
        max_calls=council.max_calls,
        max_tokens_per_task=council.max_tokens_per_task,
    )
    return CompiledCouncil(
        pipeline=compiled,
        roles=roles,
        config=council,
        budget=budget,
        labels=labels,
    )
