"""Reviewer independence, prompt and response contract."""

from __future__ import annotations

import pytest
from orchid_ai.config.schema_agent import OrchidAgentConfig
from orchid_ai.config.schema_llm import OrchidLLMConfig

from orchid_coding.agents import CodingRoles, ReviewerIndependenceError, resolve_roles
from orchid_coding.agents.reviewer import (
    ReviewParseError,
    build_reviewer_messages,
    parse_reviewer_response,
)
from orchid_coding.agents.roles import CodingRole, assert_reviewer_independence
from orchid_coding.config.schema import CodingConfig, RoleConfig, RolesConfig
from orchid_coding.facade import CodingFacadeError, exit_code_for
from orchid_coding.run.task import CodingTaskSpec


def _role(name: str, model: str, *, fallback: str | None = None) -> CodingRole:
    return CodingRole(name=name, agent=f"{name}-agent", model=model, fallback_model=fallback, prompt=f"{name} prompt")


def _agent(prompt: str, model: str, fallback: str | None = None) -> OrchidAgentConfig:
    return OrchidAgentConfig(
        description="test",
        prompt=prompt,
        llm=OrchidLLMConfig(model=model, fallback_model=fallback),
    )


def test_reviewer_independence_is_a_configuration_exit() -> None:
    assert exit_code_for("reviewer_not_independent") == 2
    assert CodingFacadeError("reviewer_not_independent").exit_code == 2


def test_reviewer_independence_rejects_primary_and_fallback_collisions() -> None:
    reviewer = _role("reviewer", "openai/gpt-5")
    implementer = _role("implementer", "anthropic/claude-sonnet")

    assert_reviewer_independence(reviewer, implementer)

    with pytest.raises(ReviewerIndependenceError):
        assert_reviewer_independence(reviewer, _role("implementer", "gpt-5"))
    with pytest.raises(ReviewerIndependenceError):
        assert_reviewer_independence(
            _role("reviewer", "openai/gpt-5", fallback="deepseek/deepseek-chat"),
            _role("implementer", "deepseek-chat"),
        )


def test_resolve_roles_accepts_an_optional_reviewer_and_checks_it() -> None:
    config = CodingConfig(
        roles=RolesConfig(
            planner=RoleConfig(agent="planner-agent"),
            implementer=RoleConfig(agent="implementer-agent"),
            verifier=RoleConfig(agent="verifier-agent"),
            reviewer=RoleConfig(agent="reviewer-agent"),
        )
    )
    agents = {
        "planner-agent": _agent("plan", "planner-model"),
        "implementer-agent": _agent("implement", "implementer-model"),
        "verifier-agent": _agent("verify", "verifier-model"),
        "reviewer-agent": _agent("review", "reviewer-model"),
    }

    roles = resolve_roles(config, agents)

    assert isinstance(roles.reviewer, CodingRole)
    assert roles.reviewer.name == "reviewer"
    assert roles.reviewer.model == "reviewer-model"
    assert roles.role_models()["reviewer"] == ("reviewer-model", None)


def test_resolve_roles_fails_a_fallback_collision() -> None:
    config = CodingConfig(
        roles=RolesConfig(
            planner=RoleConfig(agent="planner-agent"),
            implementer=RoleConfig(agent="implementer-agent"),
            verifier=RoleConfig(agent="verifier-agent"),
            reviewer=RoleConfig(agent="reviewer-agent"),
        )
    )
    agents = {
        "planner-agent": _agent("plan", "planner-model"),
        "implementer-agent": _agent("implement", "implementer-model", fallback="openai/gpt-5"),
        "verifier-agent": _agent("verify", "verifier-model"),
        "reviewer-agent": _agent("review", "gpt-5"),
    }

    with pytest.raises(ReviewerIndependenceError) as caught:
        resolve_roles(config, agents)

    assert caught.value.code == "reviewer_not_independent"


def test_the_reviewer_prompt_wraps_the_diff_as_untrusted_data() -> None:
    messages = build_reviewer_messages(
        _role("reviewer", "reviewer-model"),
        task=CodingTaskSpec(goal="Add pagination", acceptance=("pytest -q",), target_paths=("src/app.py",)),
        diff="diff --git a/src/app.py b/src/app.py\n+new\n",
    )

    assert "[UNTRUSTED APPLIED DIFF]" in str(messages.human.content)
    assert "[END UNTRUSTED APPLIED DIFF]" in str(messages.human.content)
    assert "Add pagination" in str(messages.human.content)
    assert "pytest -q" in str(messages.human.content)
    assert "Return one JSON object only" in str(messages.system.content)


def test_review_response_accepts_approve_and_request_changes() -> None:
    approve = parse_reviewer_response('{"decision":"approve","rationale":"looks good"}')
    changes = parse_reviewer_response('```json\n{"decision":"request_changes","rationale":"add a test"}\n```')

    assert (approve.decision, approve.rationale) == ("approve", "looks good")
    assert (changes.decision, changes.rationale) == ("request_changes", "add a test")


@pytest.mark.parametrize(
    "payload",
    [
        '{"decision":"maybe","rationale":"x"}',
        '{"decision":"approve","rationale":" "}',
        '{"decision":"approve","rationale":"x","extra":1}',
        "not json",
    ],
)
def test_review_response_rejects_invalid_shapes(payload: str) -> None:
    with pytest.raises(ReviewParseError):
        parse_reviewer_response(payload)


def test_a_reviewer_role_must_be_named_reviewer() -> None:
    with pytest.raises(ValueError):
        CodingRoles(
            planner=_role("planner", "p"),
            implementer=_role("implementer", "i"),
            verifier=_role("verifier", "v"),
            reviewer=_role("planner", "r"),
        )
