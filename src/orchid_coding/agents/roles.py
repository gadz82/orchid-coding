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
from ..quota.policy import assert_independent

__all__ = [
    "CodingRole",
    "CodingRoles",
    "RoleAgentMissingError",
    "RoleConfigError",
    "RoleError",
    "RoleName",
    "assert_independent",
    "resolve_roles",
]

RoleName = Literal["planner", "implementer", "verifier"]

ROLE_NAMES: tuple[RoleName, ...] = ("planner", "implementer", "verifier")


class RoleError(RuntimeError):
    """A coding role cannot be resolved from configuration."""

    code: ClassVar[str] = "role_invalid"


class RoleConfigError(RoleError):
    """The roles block is absent or a role has no usable prompt."""

    code = "role_config_invalid"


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
        if self.name not in ROLE_NAMES:
            raise ValueError(f"unknown coding role {self.name!r}; accepted: {', '.join(ROLE_NAMES)}")
        if not self.agent or not self.agent.strip():
            raise ValueError(f"coding.roles.{self.name}.agent must name an agent")
        if not self.model or not self.model.strip():
            raise ValueError(f"coding.roles.{self.name} resolves to an empty model id")
        if self.retry_attempts < 0:
            raise ValueError(f"coding.roles.{self.name}.retry_attempts must not be negative")


@dataclass(frozen=True, slots=True)
class CodingRoles:
    """The resolved fleet; no reviewer role is executed in v0."""

    planner: CodingRole
    implementer: CodingRole
    verifier: CodingRole

    def __post_init__(self) -> None:
        for expected, role in zip(ROLE_NAMES, self, strict=True):
            if role.name != expected:
                raise ValueError(f"coding role field {expected!r} carries role {role.name!r}")

    def __iter__(self) -> Iterator[CodingRole]:
        return iter((self.planner, self.implementer, self.verifier))

    def get(self, name: RoleName) -> CodingRole:
        if name == "planner":
            return self.planner
        if name == "implementer":
            return self.implementer
        if name == "verifier":
            return self.verifier
        raise ValueError(f"unknown coding role {name!r}; accepted: {', '.join(ROLE_NAMES)}")

    def role_models(self) -> dict[str, tuple[str, str | None]]:
        """The ``role -> (primary, fallback)`` view the quota policy validates."""

        return {role.name: (role.model, role.fallback_model) for role in self}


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
    for role_name in ROLE_NAMES:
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
    )
