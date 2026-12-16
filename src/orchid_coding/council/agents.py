"""Resolve and validate independent council proposer and judge agent roles.

Council agents are configured in the top-level ``agents:`` section and named by
``coding.council.proposers`` / ``coding.council.judge``. Resolution fails closed
on missing agents, blank prompts, missing models, duplicate proposer models and
judge/proposer model collisions, before any worktree or model call.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, ClassVar

from ..config.schema import CouncilConfig
from ..quota.policy import normalise_model

__all__ = [
    "CouncilConfigError",
    "CouncilError",
    "CouncilModelError",
    "CouncilRole",
    "CouncilRoles",
    "assert_council_independence",
    "resolve_council_roles",
]


class CouncilError(RuntimeError):
    """Base error for invalid council configuration."""

    code: ClassVar[str] = "config_invalid"


class CouncilConfigError(CouncilError):
    """Council topology/agents/pipeline are misconfigured."""

    code = "config_invalid"


class CouncilModelError(CouncilError):
    """A council agent has no explicitly resolved model."""

    code = "model_not_configured"


@dataclass(frozen=True, slots=True)
class CouncilRole:
    """One resolved council participant."""

    name: str
    agent: str
    model: str
    fallback_model: str | None = None
    temperature: float = 0.2
    retry_attempts: int = 0
    prompt: str = ""

    def __post_init__(self) -> None:
        if not self.name or not self.name.strip():
            raise ValueError("council role name must not be blank")
        if not self.agent or not self.agent.strip():
            raise ValueError("council role agent must not be blank")
        if not self.model or not self.model.strip():
            raise ValueError("council role model must not be blank")
        if self.fallback_model is not None and not self.fallback_model.strip():
            raise ValueError("council role fallback_model must not be blank")
        if self.retry_attempts < 0:
            raise ValueError("council role retry_attempts must not be negative")
        if not self.prompt or not self.prompt.strip():
            raise ValueError("council role prompt must not be blank")


@dataclass(frozen=True, slots=True)
class CouncilRoles:
    """Resolved proposers and judge with model independence checked."""

    proposers: tuple[CouncilRole, ...]
    judge: CouncilRole

    def __post_init__(self) -> None:
        if len(self.proposers) < 2:
            raise CouncilConfigError("coding.council requires at least two proposer agents")
        if len({role.agent for role in self.proposers}) != len(self.proposers):
            raise CouncilConfigError("coding.council.proposers must name unique agents")
        if self.judge.agent in {role.agent for role in self.proposers}:
            raise CouncilConfigError("coding.council.judge must be a different agent from every proposer")
        assert_council_independence(
            proposers=self.proposers,
            judge=self.judge,
        )

    def all_roles(self) -> tuple[CouncilRole, ...]:
        return (*self.proposers, self.judge)

    def role_models(self) -> dict[str, tuple[str, str | None]]:
        """The ``role -> (primary, fallback)`` view used by quota validation."""

        payload: dict[str, tuple[str, str | None]] = {
            role.name: (role.model, role.fallback_model) for role in self.proposers
        }
        payload["judge"] = (self.judge.model, self.judge.fallback_model)
        return payload


def assert_council_independence(*, proposers: tuple[CouncilRole, ...], judge: CouncilRole) -> None:
    """Reject duplicate proposer primaries and any judge/proposer model collision."""

    proposer_primaries: dict[str, str] = {}
    proposer_models: dict[str, str] = {}
    for proposer in proposers:
        normalized_primary = normalise_model(proposer.model)
        if normalized_primary in proposer_primaries:
            raise CouncilConfigError(
                f"coding.council proposer agents {proposer_primaries[normalized_primary]!r} and "
                f"{proposer.agent!r} resolve to the same primary model {proposer.model!r}"
            )
        proposer_primaries[normalized_primary] = proposer.agent
        for model in (proposer.model, proposer.fallback_model):
            if model:
                proposer_models.setdefault(normalise_model(model), model)
    judge_models = [model for model in (judge.model, judge.fallback_model) if model]
    if len(judge_models) == 2 and normalise_model(judge_models[0]) == normalise_model(judge_models[1]):
        raise CouncilConfigError(
            f"coding.council judge agent {judge.agent!r} fallback_model resolves to the same model as its primary"
        )
    for judge_model in judge_models:
        normalized = normalise_model(judge_model)
        if normalized in proposer_models:
            raise CouncilConfigError(
                f"coding.council judge agent {judge.agent!r} model {judge_model!r} must differ from every "
                f"proposer model; collides with {proposer_models[normalized]!r}"
            )


def _resolve_role(
    *,
    name: str,
    agent_name: str,
    agent: Any,
) -> CouncilRole:
    prompt = getattr(agent, "prompt", "")
    if not isinstance(prompt, str) or not prompt.strip():
        raise CouncilConfigError(f"coding.council agent {agent_name!r} has no usable prompt")
    llm = getattr(agent, "llm", None)
    if llm is None:
        raise CouncilModelError(
            f"coding.council agent {agent_name!r} has no explicit model; "
            f"set agents.{agent_name}.llm.model or ORCHID_CODING_MODEL"
        )
    model_fields_set = getattr(llm, "model_fields_set", None)
    if isinstance(model_fields_set, (set, frozenset)) and "model" not in model_fields_set:
        raise CouncilModelError(
            f"coding.council agent {agent_name!r} has no explicit model; "
            f"set agents.{agent_name}.llm.model or ORCHID_CODING_MODEL"
        )
    model = getattr(llm, "model", "")
    if not isinstance(model, str) or not model.strip():
        raise CouncilModelError(
            f"coding.council agent {agent_name!r} has an empty model; set agents.{agent_name}.llm.model"
        )
    fallback = getattr(llm, "fallback_model", None)
    if fallback is not None and (not isinstance(fallback, str) or not fallback.strip()):
        raise CouncilConfigError(f"coding.council agent {agent_name!r} has a blank fallback_model")
    raw_temperature = getattr(llm, "temperature", 0.2)
    if isinstance(raw_temperature, bool) or not isinstance(raw_temperature, (int, float)):
        raise CouncilConfigError(f"coding.council agent {agent_name!r} has an invalid temperature")
    try:
        temperature = float(raw_temperature)
    except OverflowError as exc:
        raise CouncilConfigError(f"coding.council agent {agent_name!r} has an invalid temperature") from exc
    if not math.isfinite(temperature):
        raise CouncilConfigError(f"coding.council agent {agent_name!r} has an invalid temperature")
    raw_retries = getattr(llm, "retry_attempts", 0)
    if isinstance(raw_retries, bool) or not isinstance(raw_retries, int) or raw_retries < 0:
        raise CouncilConfigError(f"coding.council agent {agent_name!r} has invalid retry_attempts")
    return CouncilRole(
        name=name,
        agent=agent_name,
        model=model.strip(),
        fallback_model=fallback.strip() if isinstance(fallback, str) and fallback.strip() else None,
        temperature=temperature,
        retry_attempts=raw_retries,
        prompt=prompt,
    )


def _validate_quota(roles: CouncilRoles, quota_models: Mapping[str, Any] | None) -> None:
    if quota_models is None:
        return
    for role in roles.all_roles():
        for model in (role.model, role.fallback_model):
            if model is not None and model not in quota_models:
                raise CouncilConfigError(
                    f"coding.quota.models is missing model {model!r} used by coding.council agent {role.agent!r}"
                )


# ORCHID-MEM: 01a28029-6126-7885-b547-affc06bf4a87 — Council agent role resolution with independence and quota model checks.
def resolve_council_roles(
    council: CouncilConfig,
    agents: Mapping[str, Any],
    *,
    quota_models: Mapping[str, Any] | None = None,
) -> CouncilRoles:
    """Bind configured proposer/judge names to declared agent configs.

    Prompt, model, fallback, temperature and retry settings come from the
    top-level agents; models must be explicit and independent. ``quota_models``
    optionally validates primary and fallback models against the quota matrix.
    """

    proposer_names = list(council.proposers)
    if len(proposer_names) < 2:
        raise CouncilConfigError("coding.council requires at least two proposer agents")
    if len(set(proposer_names)) != len(proposer_names):
        raise CouncilConfigError("coding.council.proposers must name unique agents")
    if council.judge in proposer_names:
        raise CouncilConfigError("coding.council.judge must be a different agent from every proposer")
    known = ", ".join(sorted(str(name) for name in agents)) or "(none)"
    roles: list[CouncilRole] = []
    for index, agent_name in enumerate(proposer_names):
        agent = agents.get(agent_name)
        if agent is None:
            raise CouncilConfigError(
                f"coding.council.proposers names unknown agent {agent_name!r}; declared agents: {known}"
            )
        roles.append(_resolve_role(name=f"proposer_{index}", agent_name=agent_name, agent=agent))
    judge_agent = agents.get(council.judge)
    if judge_agent is None:
        raise CouncilConfigError(
            f"coding.council.judge names unknown agent {council.judge!r}; declared agents: {known}"
        )
    judge = _resolve_role(name="judge", agent_name=council.judge, agent=judge_agent)
    resolved = CouncilRoles(proposers=tuple(roles), judge=judge)
    _validate_quota(resolved, quota_models)
    return resolved
