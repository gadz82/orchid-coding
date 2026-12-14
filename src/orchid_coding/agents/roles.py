"""Resolve the three coding roles to configured agents and models.

A role is configuration, not code: ``coding.roles.<role>.agent`` names an agent
in the loaded ``agents:`` section, and that agent supplies the model, fallback,
temperature, retry policy and prompt. Resolution fails at load time with a typed
error that names both the role and the unknown agent, so a typo never becomes a
run that starts and then cannot plan.

The reviewer independence helper is re-exported from the quota policy: v0 has no
reviewer role, but the invariant and its provider-alias normalisation are tested
now so the v1 reviewer cannot silently run on the implementer's model.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import ClassVar, Literal

from orchid_ai.config.schema_agent import OrchidAgentConfig
from orchid_ai.config.schema_llm import OrchidLLMConfig

from ..config.schema import CodingConfig
from ..quota.policy import QuotaPolicyError, assert_independent

__all__ = [
    "CodingRole",
    "CodingRoles",
    "ReviewerIndependenceError",
    "RoleAgentMissingError",
    "RoleConfigError",
    "RoleError",
    "RoleName",
    "assert_independent",
    "assert_reviewer_independence",
    "resolve_roles",
]

RoleName = Literal["planner", "implementer", "verifier", "reviewer"]

ROLE_NAMES: tuple[RoleName, ...] = ("planner", "implementer", "verifier")
_OPTIONAL_ROLE_NAMES: tuple[RoleName, ...] = ("reviewer",)
_ALL_ROLE_NAMES: tuple[RoleName, ...] = (*ROLE_NAMES, *_OPTIONAL_ROLE_NAMES)


class RoleError(RuntimeError):
    """A coding role cannot be resolved from configuration."""

    code: ClassVar[str] = "role_invalid"


class RoleConfigError(RoleError):
    """The roles block is absent or a role has no usable prompt."""

    code = "role_config_invalid"


class ReviewerIndependenceError(RoleError):
    """The reviewer would run on the implementer's model."""

    code = "reviewer_not_independent"


class RoleAgentMissingError(RoleError):
    """A role names an agent that is not declared in the loaded configuration."""

    code = "role_agent_missing"

    def __init__(self, role: str, agent: str, known: tuple[str, ...] = ()) -> None:
        self.role = role
        self.agent = agent
        self.known = known
        known_text = ", ".join(known) if known else "(none)"
        super().__init__(f"coding.roles.{role}.agent names unknown agent {agent!r}; declared agents: {known_text}")


@dataclass(frozen=True, slots=True)
class CodingRole:
    """One resolved role: identity, model route and prompt."""

    name: RoleName
    agent: str
    model: str
    fallback_model: str | None = None
    temperature: float = 0.2
    retry_attempts: int = 0
    prompt: str = ""

    def __post_init__(self) -> None:
        if self.name not in _ALL_ROLE_NAMES:
            raise ValueError(f"unknown coding role {self.name!r}; accepted: {', '.join(_ALL_ROLE_NAMES)}")
        if not self.agent or not self.agent.strip():
            raise ValueError(f"coding.roles.{self.name}.agent must name an agent")
        if not self.model or not self.model.strip():
            raise ValueError(f"coding.roles.{self.name} resolves to an empty model id")
        if self.retry_attempts < 0:
            raise ValueError(f"coding.roles.{self.name}.retry_attempts must not be negative")


def assert_reviewer_independence(reviewer: CodingRole, implementer: CodingRole) -> None:
    """Fail when any resolved reviewer/implementer model pair collapses."""

    reviewer_models = {model for model in (reviewer.model, reviewer.fallback_model) if model}
    implementer_models = {model for model in (implementer.model, implementer.fallback_model) if model}
    for reviewer_model in reviewer_models:
        for implementer_model in implementer_models:
            try:
                assert_independent(reviewer_model, implementer_model)
            except QuotaPolicyError as exc:
                raise ReviewerIndependenceError(str(exc)) from exc


@dataclass(frozen=True, slots=True)
class CodingRoles:
    """The resolved fleet; the reviewer is optional for v0 configurations."""

    planner: CodingRole
    implementer: CodingRole
    verifier: CodingRole
    reviewer: CodingRole | None = None

    def __post_init__(self) -> None:
        for expected, role in zip(ROLE_NAMES, self, strict=True):
            if role.name != expected:
                raise ValueError(f"coding role field {expected!r} carries role {role.name!r}")
        if self.reviewer is not None:
            if self.reviewer.name != "reviewer":
                raise ValueError("coding reviewer field carries a different role")
            assert_reviewer_independence(self.reviewer, self.implementer)

    def __iter__(self) -> Iterator[CodingRole]:
        return iter((self.planner, self.implementer, self.verifier))

    def get(self, name: RoleName) -> CodingRole:
        if name == "planner":
            return self.planner
        if name == "implementer":
            return self.implementer
        if name == "verifier":
            return self.verifier
        if name == "reviewer":
            if self.reviewer is None:
                raise ValueError("coding.roles.reviewer is not configured")
            return self.reviewer
        raise ValueError(f"unknown coding role {name!r}; accepted: {', '.join(_ALL_ROLE_NAMES)}")

    def role_models(self) -> dict[str, tuple[str, str | None]]:
        """The ``role -> (primary, fallback)`` view the quota policy validates."""

        models = {role.name: (role.model, role.fallback_model) for role in self}
        if self.reviewer is not None:
            models["reviewer"] = (self.reviewer.model, self.reviewer.fallback_model)
        return models


def resolve_roles(config: CodingConfig, agents: Mapping[str, OrchidAgentConfig]) -> CodingRoles:
    """Bind every ``coding.roles.*.agent`` to a declared agent.

    The mapping key is the canonical agent name because the YAML loader sets it;
    an ``OrchidAgentConfig.name`` that disagrees with the key is not consulted.
    A missing ``llm`` block uses the framework defaults so an agent that relies
    on ``defaults.llm`` still resolves deterministically.
    """

    bindings = config.roles
    if bindings is None:
        raise RoleConfigError(
            f"coding.roles is required when coding.enabled is true; accepted roles: {', '.join(ROLE_NAMES)}"
        )
    resolved: dict[str, CodingRole] = {}
    for role_name in _ALL_ROLE_NAMES:
        role_config = getattr(bindings, role_name)
        if role_config is None:
            continue
        agent_name = getattr(bindings, role_name).agent
        agent = agents.get(agent_name)
        if agent is None:
            raise RoleAgentMissingError(role_name, agent_name, tuple(sorted(agents)))
        prompt = agent.prompt
        if not prompt or not prompt.strip():
            raise RoleConfigError(f"coding.roles.{role_name}.agent {agent_name!r} has no prompt")
        llm = agent.llm or OrchidLLMConfig()
        resolved[role_name] = CodingRole(
            name=role_name,
            agent=agent_name,
            model=llm.model,
            fallback_model=llm.fallback_model,
            temperature=llm.temperature,
            retry_attempts=llm.retry_attempts,
            prompt=prompt,
        )
    return CodingRoles(
        planner=resolved["planner"],
        implementer=resolved["implementer"],
        verifier=resolved["verifier"],
        reviewer=resolved.get("reviewer"),
    )
