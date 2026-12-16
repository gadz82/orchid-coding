"""Unit tests for council agent role resolution, independence and quota checks."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from types import SimpleNamespace

import pytest

from orchid_coding.config.schema import CouncilConfig
from orchid_coding.council.agents import (
    CouncilConfigError,
    CouncilModelError,
    CouncilRole,
    CouncilRoles,
    assert_council_independence,
    resolve_council_roles,
)


def _council(**overrides: object) -> CouncilConfig:
    data: dict[str, object] = {
        "enabled": True,
        "pipeline": "council",
        "proposers": ["council_a", "council_b"],
        "judge": "council_judge",
    }
    data.update(overrides)
    return CouncilConfig.model_validate(data)


def _agent(model: str | None, *, prompt: str = "prompt", fallback: str | None = None, llm: bool = True) -> object:
    if not llm:
        return SimpleNamespace(prompt=prompt, llm=None)
    return SimpleNamespace(
        prompt=prompt,
        llm=SimpleNamespace(model=model, fallback_model=fallback, temperature=0.1, retry_attempts=2),
    )


def _agents(**overrides: object) -> dict[str, object]:
    data: dict[str, object] = {
        "council_a": _agent("model-a", fallback="fallback-a"),
        "council_b": _agent("model-b", fallback="fallback-b"),
        "council_judge": _agent("model-judge"),
    }
    data.update(overrides)
    return data


def test_resolve_council_roles_returns_frozen_roles_with_agent_metadata() -> None:
    roles = resolve_council_roles(_council(), _agents())
    assert isinstance(roles.proposers, tuple)
    assert [role.name for role in roles.proposers] == ["proposer_0", "proposer_1"]
    assert [role.agent for role in roles.proposers] == ["council_a", "council_b"]
    assert [role.model for role in roles.proposers] == ["model-a", "model-b"]
    assert [role.fallback_model for role in roles.proposers] == ["fallback-a", "fallback-b"]
    assert roles.judge.name == "judge"
    assert roles.judge.agent == "council_judge"
    assert roles.judge.model == "model-judge"
    assert roles.proposers[0].temperature == 0.1
    assert roles.proposers[0].retry_attempts == 2
    assert roles.proposers[0].prompt == "prompt"
    with pytest.raises(FrozenInstanceError):
        roles.judge = roles.proposers[0]  # type: ignore[misc]
    assert roles.role_models() == {
        "proposer_0": ("model-a", "fallback-a"),
        "proposer_1": ("model-b", "fallback-b"),
        "judge": ("model-judge", None),
    }
    assert [role.name for role in roles.all_roles()] == ["proposer_0", "proposer_1", "judge"]


def test_resolve_council_roles_rejects_unknown_agents_and_duplicate_names() -> None:
    with pytest.raises(CouncilConfigError, match="unknown agent 'ghost'"):
        resolve_council_roles(_council(proposers=["council_a", "ghost"]), _agents())
    with pytest.raises(CouncilConfigError, match="unknown agent 'ghost'"):
        resolve_council_roles(_council(judge="ghost"), _agents())
    with pytest.raises(CouncilConfigError, match="unique"):
        resolve_council_roles(
            CouncilConfig.model_construct(
                enabled=True,
                pipeline="council",
                proposers=["council_a", "council_a"],
                judge="council_judge",
            ),
            _agents(),
        )
    with pytest.raises(CouncilConfigError, match="different agent"):
        resolve_council_roles(_council(judge="council_a"), _agents())
    with pytest.raises(CouncilConfigError, match="at least two"):
        resolve_council_roles(
            CouncilConfig.model_construct(
                enabled=True,
                pipeline="council",
                proposers=["council_a"],
                judge="council_judge",
            ),
            _agents(),
        )


def test_resolve_council_roles_rejects_missing_prompt_and_missing_model() -> None:
    with pytest.raises(CouncilConfigError, match="no usable prompt"):
        resolve_council_roles(_council(), _agents(council_a=_agent("model-a", prompt="   ")))
    with pytest.raises(CouncilModelError) as caught:
        resolve_council_roles(_council(), _agents(council_judge=_agent(None, llm=False)))
    assert caught.value.code == "model_not_configured"
    assert "council_judge" in str(caught.value)
    with pytest.raises(CouncilModelError, match="empty model"):
        resolve_council_roles(_council(), _agents(council_b=_agent("   ")))
    with pytest.raises(CouncilConfigError, match="blank fallback_model"):
        resolve_council_roles(_council(), _agents(council_b=_agent("model-b", fallback="  ")))


def test_resolve_council_roles_rejects_duplicate_proposer_primary_models_and_aliases() -> None:
    with pytest.raises(CouncilConfigError, match="same primary model"):
        resolve_council_roles(_council(), _agents(council_b=_agent("model-a")))
    with pytest.raises(CouncilConfigError, match="same primary model"):
        resolve_council_roles(_council(), _agents(council_b=_agent("openai/model-a")))
    with pytest.raises(CouncilConfigError, match="same primary model"):
        resolve_council_roles(_council(), _agents(council_b=_agent("anthropic/model-a")))


@pytest.mark.parametrize(
    ("judge", "expected_model"),
    [
        (_agent("model-a"), "model-a"),
        (_agent("model-b"), "model-b"),
        (_agent("fallback-a"), "fallback-a"),
        (_agent("model-judge", fallback="fallback-b"), "fallback-b"),
        (_agent("model-judge", fallback="openai/fallback-a"), "fallback-a"),
    ],
)
def test_resolve_council_roles_rejects_judge_proposer_model_collisions(judge: object, expected_model: str) -> None:
    with pytest.raises(CouncilConfigError, match="must differ") as caught:
        resolve_council_roles(_council(), _agents(council_judge=judge))
    assert expected_model in str(caught.value)


def test_resolve_council_roles_rejects_judge_fallback_equal_to_judge_primary() -> None:
    with pytest.raises(CouncilConfigError, match="fallback_model"):
        resolve_council_roles(
            _council(),
            _agents(council_judge=_agent("model-judge", fallback="openai/model-judge")),
        )


def test_resolve_council_roles_rejects_framework_default_model_without_explicit_model() -> None:
    from orchid_ai.config import OrchidAgentsConfig

    agents_config = OrchidAgentsConfig.model_validate(
        {
            "agents": {
                "council_a": {
                    "description": "a",
                    "prompt": "propose a",
                    "llm": {"temperature": 0.1},
                },
                "council_b": {"description": "b", "prompt": "propose b", "llm": {"model": "model-b"}},
                "council_judge": {"description": "j", "prompt": "judge", "llm": {"model": "model-judge"}},
            }
        }
    )
    with pytest.raises(CouncilModelError) as caught:
        resolve_council_roles(_council(), agents_config.agents)
    assert caught.value.code == "model_not_configured"
    assert "council_a" in str(caught.value)


def test_resolve_council_roles_rejects_invalid_temperature_and_retry_on_fakes() -> None:
    with pytest.raises(CouncilConfigError, match="temperature"):
        resolve_council_roles(
            _council(),
            _agents(
                council_a=SimpleNamespace(
                    prompt="p", llm=SimpleNamespace(model="m", temperature=None, retry_attempts=0)
                )
            ),
        )
    with pytest.raises(CouncilConfigError, match="temperature"):
        resolve_council_roles(
            _council(),
            _agents(
                council_a=SimpleNamespace(
                    prompt="p", llm=SimpleNamespace(model="m", temperature=10**400, retry_attempts=0)
                )
            ),
        )
    with pytest.raises(CouncilConfigError, match="retry_attempts"):
        resolve_council_roles(
            _council(),
            _agents(
                council_a=SimpleNamespace(
                    prompt="p", llm=SimpleNamespace(model="m", temperature=0.1, retry_attempts=True)
                )
            ),
        )


def test_resolve_council_roles_validates_quota_matrix_when_configured() -> None:
    quota = {
        "model-a": object(),
        "model-b": object(),
        "model-judge": object(),
        "fallback-a": object(),
        "fallback-b": object(),
    }
    roles = resolve_council_roles(_council(), _agents(), quota_models=quota)
    assert roles.judge.model == "model-judge"
    missing = dict(quota)
    del missing["fallback-b"]
    with pytest.raises(CouncilConfigError, match="fallback-b"):
        resolve_council_roles(_council(), _agents(), quota_models=missing)
    missing_judge = dict(quota)
    del missing_judge["model-judge"]
    with pytest.raises(CouncilConfigError, match="model-judge"):
        resolve_council_roles(_council(), _agents(), quota_models=missing_judge)
    with pytest.raises(CouncilConfigError, match="model-a"):
        resolve_council_roles(_council(), _agents(), quota_models={})


def test_council_roles_direct_construction_enforces_independence() -> None:
    proposer = CouncilRole(name="proposer_0", agent="a", model="model-a", prompt="p")
    second = CouncilRole(name="proposer_1", agent="b", model="model-b", prompt="p")
    judge = CouncilRole(name="judge", agent="j", model="model-j", prompt="p")
    roles = CouncilRoles(proposers=(proposer, second), judge=judge)
    assert roles.judge == judge
    with pytest.raises(CouncilConfigError, match="same primary model"):
        CouncilRoles(
            proposers=(proposer, CouncilRole(name="proposer_1", agent="b", model="openai/model-a", prompt="p")),
            judge=judge,
        )
    with pytest.raises(CouncilConfigError, match="different agent"):
        CouncilRoles(
            proposers=(proposer, second), judge=CouncilRole(name="judge", agent="a", model="model-j", prompt="p")
        )
    with pytest.raises(CouncilConfigError, match="must differ"):
        CouncilRoles(
            proposers=(proposer, second), judge=CouncilRole(name="judge", agent="j", model="model-a", prompt="p")
        )
    with pytest.raises(CouncilConfigError, match="at least two"):
        CouncilRoles(proposers=(proposer,), judge=judge)
    with pytest.raises(ValueError, match="prompt"):
        CouncilRole(name="proposer_0", agent="a", model="m", prompt=" ")
    assert_council_independence(proposers=(proposer, second), judge=judge)
