"""Resolve, validate and select reviewers from the additive risk-tiered pool.

The pool layers on top of the v1 single reviewer: every tier names one primary
agent and optional fallback agent in the top-level ``agents:`` section. All
reviewer primary/fallback models must stay independent from the implementer and
from every resolved council model, including model aliases, at load and before
every runtime use.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, ClassVar

from orchid_ai.config.schema_llm import OrchidLLMConfig

from ..agents.roles import (
    CodingRole,
    ReviewerIndependenceError,
    RoleAgentMissingError,
    RoleConfigError,
    RoleError,
    assert_reviewer_independence,
)
from ..config.schema import ReviewConfig, ReviewPoolConfig, ReviewRisk
from ..quota.policy import normalise_model

__all__ = [
    "RISK_ORDER",
    "ReviewerPool",
    "ReviewerPoolError",
    "ReviewerRoute",
    "ReviewerSelection",
    "resolve_reviewer_pool",
    "select_reviewer",
    "validate_reviewer_pool_independence",
    "validate_reviewer_role_independence",
]

RISK_ORDER: dict[str, int] = {"low": 0, "medium": 1, "high": 2}


class ReviewerPoolError(RoleError):
    """The reviewer pool configuration or selection cannot be used."""

    code: ClassVar[str] = "reviewer_pool_invalid"


@dataclass(frozen=True, slots=True)
class ReviewerRoute:
    """One risk tier's primary and optional fallback reviewer agents."""

    risk: ReviewRisk
    primary: CodingRole
    fallback: CodingRole | None = None

    def __post_init__(self) -> None:
        if self.risk not in RISK_ORDER:
            raise ValueError(f"unknown review risk tier {self.risk!r}; accepted: low, medium, high")
        if self.fallback is not None and self.fallback.agent == self.primary.agent:
            raise RoleConfigError(
                f"coding.review.pool.{self.risk}.fallback must name a different agent than "
                f"primary {self.primary.agent!r}"
            )
        if self.fallback is not None and normalise_model(self.fallback.model) == normalise_model(self.primary.model):
            raise ReviewerIndependenceError(
                f"coding.review.pool.{self.risk}.fallback agent {self.fallback.agent!r} model "
                f"{self.fallback.model!r} resolves to the same model as primary agent "
                f"{self.primary.agent!r}"
            )

    def roles(self) -> tuple[CodingRole, ...]:
        if self.fallback is None:
            return (self.primary,)
        return (self.primary, self.fallback)


@dataclass(frozen=True, slots=True)
class ReviewerSelection:
    """Deterministic reviewer choice for one diff risk."""

    role: CodingRole
    risk: ReviewRisk
    fallback: bool
    rationale: str

    @property
    def reviewer(self) -> CodingRole:
        return self.role

    @property
    def agent(self) -> str:
        return self.role.agent

    @property
    def model(self) -> str:
        return self.role.model


# ORCHID-MEM: 01a282d1-45f6-79cf-b8ed-b23959640612 — Risk-tiered reviewer pool resolution, alias-aware independence and deterministic primary/fallback selection.
@dataclass(frozen=True, slots=True)
class ReviewerPool:
    """Three required risk tiers, each with a primary and optional fallback."""

    low: ReviewerRoute
    medium: ReviewerRoute
    high: ReviewerRoute

    def __post_init__(self) -> None:
        for expected, route in (("low", self.low), ("medium", self.medium), ("high", self.high)):
            if route.risk != expected:
                raise ValueError(f"reviewer pool field {expected!r} carries risk {route.risk!r}")

    def routes(self) -> tuple[ReviewerRoute, ...]:
        return (self.low, self.medium, self.high)

    def all_roles(self) -> tuple[CodingRole, ...]:
        roles: list[CodingRole] = []
        for route in self.routes():
            roles.extend(route.roles())
        return tuple(roles)

    def route(self, risk: str) -> ReviewerRoute:
        return self.route_for(risk)

    def route_for(self, risk: str) -> ReviewerRoute:
        if risk not in RISK_ORDER:
            raise ValueError(f"unknown review risk {risk!r}; accepted: low, medium, high")
        return getattr(self, risk)

    def select_reviewer(self, risk: str, *, fallback: bool = False) -> ReviewerSelection:
        route = self.route_for(risk)
        role = route.fallback if fallback else route.primary
        if role is None:
            raise ReviewerPoolError(f"coding.review.pool.{route.risk} has no fallback reviewer configured")
        kind = "fallback" if fallback else "primary"
        rationale = (
            f"{route.risk} risk selects {kind} reviewer {role.agent!r} "
            f"(model {role.model!r}, route {route.risk}/{kind})"
        )
        return ReviewerSelection(role=role, risk=route.risk, fallback=fallback, rationale=rationale)

    def role_models(self) -> dict[str, tuple[str, str | None]]:
        models: dict[str, tuple[str, str | None]] = {}
        for route in self.routes():
            models[f"reviewer_{route.risk}"] = (route.primary.model, route.primary.fallback_model)
            if route.fallback is not None:
                models[f"reviewer_{route.risk}_fallback"] = (route.fallback.model, route.fallback.fallback_model)
        return models


def _agent_field(agent: Any, key: str, default: Any = None) -> Any:
    if isinstance(agent, Mapping):
        return agent.get(key, default)
    return getattr(agent, key, default)


def _resolve_role(risk: str, tier_name: str, agent_name: str, agents: Mapping[str, Any]) -> CodingRole:
    agent = agents.get(agent_name)
    if agent is None:
        raise RoleAgentMissingError(
            "reviewer",
            agent_name,
            tuple(sorted(str(name) for name in agents)),
        )
    prompt = _agent_field(agent, "prompt", "")
    if not isinstance(prompt, str) or not prompt.strip():
        raise RoleConfigError(f"coding.review.pool.{risk}.{tier_name} agent {agent_name!r} has no prompt")
    llm = _agent_field(agent, "llm")
    if llm is None:
        llm_values = OrchidLLMConfig()
        model = llm_values.model
        fallback_model = llm_values.fallback_model
        temperature = llm_values.temperature
        retry_attempts = llm_values.retry_attempts
    else:
        model = _agent_field(llm, "model")
        fallback_model = _agent_field(llm, "fallback_model")
        temperature = _agent_field(llm, "temperature", 0.2)
        retry_attempts = _agent_field(llm, "retry_attempts", 0)
    if not isinstance(model, str) or not model.strip():
        raise RoleConfigError(f"coding.review.pool.{risk}.{tier_name} agent {agent_name!r} has no model")
    if fallback_model is not None and (not isinstance(fallback_model, str) or not fallback_model.strip()):
        raise RoleConfigError(
            f"coding.review.pool.{risk}.{tier_name} agent {agent_name!r} has an invalid fallback model"
        )
    return CodingRole(
        name="reviewer",
        agent=agent_name,
        model=model.strip(),
        fallback_model=fallback_model.strip() if isinstance(fallback_model, str) else None,
        temperature=float(temperature) if isinstance(temperature, (int, float)) else 0.2,
        retry_attempts=int(retry_attempts) if isinstance(retry_attempts, int) else 0,
        prompt=prompt,
    )


def validate_reviewer_role_independence(
    role: CodingRole,
    *,
    implementer: CodingRole | None,
    council_roles: Any | None = None,
) -> None:
    """Revalidate one reviewer role's primary and fallback models before use."""

    if role.fallback_model is not None and normalise_model(role.fallback_model) == normalise_model(role.model):
        raise ReviewerIndependenceError(
            f"reviewer agent {role.agent!r} fallback_model resolves to the same model as "
            f"its primary model ({role.model!r}); declare a different model"
        )
    if implementer is None:
        if council_roles is None:
            return
        # Council-only callers still need every reviewer model checked.
        protected = implementer
        del protected
        raised: ReviewerIndependenceError | None = None
        reviewer_models = {model for model in (role.model, role.fallback_model) if model}
        for council_role in getattr(council_roles, "all_roles", lambda: ())():
            council_models = {
                model for model in (council_role.model, getattr(council_role, "fallback_model", None)) if model
            }
            for reviewer_model in reviewer_models:
                for council_model in council_models:
                    if normalise_model(reviewer_model) == normalise_model(council_model):
                        raised = ReviewerIndependenceError(
                            f"reviewer model {reviewer_model!r} must differ from council "
                            f"{council_role.name} agent {council_role.agent!r} model {council_model!r}; "
                            f"both resolve to {reviewer_model!r}"
                        )
                        break
                if raised is not None:
                    break
            if raised is not None:
                break
        if raised is not None:
            raise raised
        return
    assert_reviewer_independence(role, implementer, council_roles=council_roles)


def validate_reviewer_pool_independence(
    pool: ReviewerPool,
    *,
    implementer: CodingRole | None,
    council_roles: Any | None = None,
) -> None:
    """Fail closed if any pool reviewer model collides with implementer or council."""

    for role in pool.all_roles():
        validate_reviewer_role_independence(role, implementer=implementer, council_roles=council_roles)


def _validate_pool_quota(pool: ReviewerPool, quota_models: Mapping[str, Any]) -> None:
    for role in pool.all_roles():
        for model in (role.model, role.fallback_model):
            if model is not None and model not in quota_models:
                raise RoleConfigError(
                    f"coding.quota.models is missing model {model!r} used by coding.review.pool agent {role.agent!r}"
                )


def resolve_reviewer_pool(
    config: ReviewConfig | ReviewPoolConfig,
    agents: Mapping[str, Any],
    *,
    quota_models: Mapping[str, Any] | None = None,
    implementer: CodingRole | None = None,
    council_roles: Any | None = None,
) -> ReviewerPool:
    """Resolve the three pool tiers and validate independence/quota at load."""

    pool_config = config.pool if isinstance(config, ReviewConfig) else config
    if pool_config is None:
        raise RoleConfigError("coding.review.pool is not configured")
    if not isinstance(agents, Mapping):
        raise ReviewerPoolError("coding.review.pool requires declared agents")
    routes: list[ReviewerRoute] = []
    for risk in ("low", "medium", "high"):
        tier = getattr(pool_config, risk)
        primary = _resolve_role(risk, "primary", tier.primary, agents)
        fallback = _resolve_role(risk, "fallback", tier.fallback, agents) if tier.fallback is not None else None
        routes.append(ReviewerRoute(risk=risk, primary=primary, fallback=fallback))
    pool = ReviewerPool(low=routes[0], medium=routes[1], high=routes[2])
    if quota_models is not None:
        _validate_pool_quota(pool, quota_models)
    validate_reviewer_pool_independence(pool, implementer=implementer, council_roles=council_roles)
    return pool


def select_reviewer(pool: ReviewerPool, risk: str, *, fallback: bool = False) -> ReviewerSelection:
    """Module-level deterministic selection helper."""

    return pool.select_reviewer(risk, fallback=fallback)
