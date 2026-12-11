"""Role resolution: agent binding, model routing and reviewer independence."""

from __future__ import annotations

import pytest
from orchid_ai.config.schema_agent import OrchidAgentConfig
from orchid_ai.config.schema_llm import OrchidLLMConfig

from orchid_coding.agents import (
    CodingRoles,
    RoleAgentMissingError,
    RoleConfigError,
    assert_independent,
    resolve_roles,
)
from orchid_coding.config.schema import CodingConfig, RoleConfig, RolesConfig
from orchid_coding.quota import QuotaPolicyError


def _config(
    *,
    planner: str = "planner-agent",
    implementer: str = "implementer-agent",
    verifier: str = "verifier-agent",
    enabled: bool = True,
) -> CodingConfig:
    return CodingConfig(
        enabled=enabled,
        roles=RolesConfig(
            planner=RoleConfig(agent=planner),
            implementer=RoleConfig(agent=implementer),
            verifier=RoleConfig(agent=verifier),
        ),
    )


def _agent(prompt: str, llm: OrchidLLMConfig | None = None) -> OrchidAgentConfig:
    return OrchidAgentConfig(description="test role", prompt=prompt, llm=llm)


def test_resolve_roles_uses_each_agents_llm_and_prompt() -> None:
    agents = {
        "planner-agent": _agent(
            "plan carefully",
            OrchidLLMConfig(
                model="openai/gpt-5",
                fallback_model="openai/gpt-5-mini",
                temperature=0.1,
                retry_attempts=2,
            ),
        ),
        "implementer-agent": _agent(
            "edit carefully",
            OrchidLLMConfig(model="anthropic/claude-sonnet", temperature=0.4, retry_attempts=1),
        ),
        "verifier-agent": _agent("check the acceptance command", OrchidLLMConfig(model="groq/llama")),
    }

    roles = resolve_roles(_config(), agents)

    assert isinstance(roles, CodingRoles)
    assert [role.name for role in roles] == ["planner", "implementer", "verifier"]
    assert roles.planner.agent == "planner-agent"
    assert roles.planner.model == "openai/gpt-5"
    assert roles.planner.fallback_model == "openai/gpt-5-mini"
    assert roles.planner.temperature == 0.1
    assert roles.planner.retry_attempts == 2
    assert roles.planner.prompt == "plan carefully"
    assert roles.implementer.model == "anthropic/claude-sonnet"
    assert roles.implementer.fallback_model is None
    assert roles.implementer.temperature == 0.4
    assert roles.verifier.prompt == "check the acceptance command"
    assert roles.get("implementer") is roles.implementer
    assert roles.role_models() == {
        "planner": ("openai/gpt-5", "openai/gpt-5-mini"),
        "implementer": ("anthropic/claude-sonnet", None),
        "verifier": ("groq/llama", None),
    }


def test_an_agent_without_llm_uses_the_framework_defaults() -> None:
    agents = {
        "planner-agent": _agent("plan"),
        "implementer-agent": _agent("implement"),
        "verifier-agent": _agent("verify"),
    }

    roles = resolve_roles(_config(), agents)
    defaults = OrchidLLMConfig()

    assert roles.planner.model == defaults.model
    assert roles.planner.fallback_model == defaults.fallback_model
    assert roles.planner.temperature == defaults.temperature
    assert roles.planner.retry_attempts == defaults.retry_attempts


def test_a_missing_role_agent_names_the_role_and_the_agent() -> None:
    agents = {
        "planner-agent": _agent("plan"),
        "verifier-agent": _agent("verify"),
    }

    with pytest.raises(RoleAgentMissingError) as caught:
        resolve_roles(_config(implementer="ghost-agent"), agents)

    assert caught.value.code == "role_agent_missing"
    assert caught.value.role == "implementer"
    assert caught.value.agent == "ghost-agent"
    assert "implementer" in str(caught.value)
    assert "ghost-agent" in str(caught.value)


def test_roles_are_required_when_the_roles_block_is_absent() -> None:
    with pytest.raises(RoleConfigError) as caught:
        resolve_roles(CodingConfig(enabled=False), {})

    assert caught.value.code == "role_config_invalid"
    assert "coding.roles" in str(caught.value)


def test_a_role_agent_without_a_prompt_is_rejected() -> None:
    agents = {
        "planner-agent": _agent(" "),
        "implementer-agent": _agent("implement"),
        "verifier-agent": _agent("verify"),
    }

    with pytest.raises(RoleConfigError) as caught:
        resolve_roles(_config(), agents)

    assert caught.value.code == "role_config_invalid"
    assert "planner" in str(caught.value)


def test_assert_independent_normalises_provider_aliases() -> None:
    assert_independent("openai/gpt-5", "anthropic/claude-sonnet")

    with pytest.raises(QuotaPolicyError):
        assert_independent("openai/gpt-5", "gpt-5")
    with pytest.raises(QuotaPolicyError):
        assert_independent("openai/claude-sonnet", "anthropic/claude-sonnet")
    with pytest.raises(QuotaPolicyError):
        assert_independent("Anthropic/Claude-Sonnet", "claude-sonnet")
