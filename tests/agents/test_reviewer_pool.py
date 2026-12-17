"""Reviewer pool resolution, risk selection and extended independence."""

from __future__ import annotations

import pytest
from orchid_ai.config.schema_agent import OrchidAgentConfig
from orchid_ai.config.schema_llm import OrchidLLMConfig

from orchid_coding.agents import (
    CodingRole,
    CodingRoles,
    ReviewerIndependenceError,
    RoleAgentMissingError,
    RoleConfigError,
    assert_reviewer_independence,
    resolve_roles,
)
from orchid_coding.config.schema import (
    CodingConfig,
    ReviewConfig,
    ReviewerTierConfig,
    ReviewPoolConfig,
    RoleConfig,
    RolesConfig,
)
from orchid_coding.council.agents import CouncilRole, CouncilRoles
from orchid_coding.review import (
    ReviewerPool,
    ReviewerPoolError,
    ReviewerRoute,
    resolve_reviewer_pool,
    select_reviewer,
    validate_reviewer_role_independence,
)


def _agent(prompt: str, model: str, fallback: str | None = None, *, temperature: float = 0.2) -> OrchidAgentConfig:
    return OrchidAgentConfig(
        description="pool agent",
        prompt=prompt,
        llm=OrchidLLMConfig(model=model, fallback_model=fallback, temperature=temperature),
    )


def _pool_config(
    *,
    low_fallback: bool = True,
    medium_fallback: bool = False,
    high_fallback: bool = True,
) -> ReviewConfig:
    return ReviewConfig(
        mode="risky",
        risky_min_risk="medium",
        pool=ReviewPoolConfig(
            low=ReviewerTierConfig(
                primary="reviewer_low",
                fallback="reviewer_low_fallback" if low_fallback else None,
            ),
            medium=ReviewerTierConfig(
                primary="reviewer_medium",
                fallback="reviewer_medium_fallback" if medium_fallback else None,
            ),
            high=ReviewerTierConfig(
                primary="reviewer_high",
                fallback="reviewer_high_fallback" if high_fallback else None,
            ),
        ),
    )


def _agents() -> dict[str, OrchidAgentConfig]:
    return {
        "reviewer_low": _agent("review low", "reviewer-low-model", temperature=0.1),
        "reviewer_low_fallback": _agent("review low backup", "reviewer-low-fallback-model"),
        "reviewer_medium": _agent("review medium", "reviewer-medium-model", "reviewer-medium-fallback-model"),
        "reviewer_high": _agent("review high", "reviewer-high-model"),
        "reviewer_high_fallback": _agent("review high backup", "reviewer-high-fallback-model"),
    }


def _implementer() -> CodingRole:
    return CodingRole(
        name="implementer",
        agent="implementer-agent",
        model="implementer-model",
        fallback_model="implementer-fallback",
        prompt="implement",
    )


def _council() -> CouncilRoles:
    return CouncilRoles(
        proposers=(
            CouncilRole(
                name="proposer_0",
                agent="council_a",
                model="council-a-model",
                fallback_model="council-a-fallback",
                prompt="propose",
            ),
            CouncilRole(name="proposer_1", agent="council_b", model="council-b-model", prompt="propose"),
        ),
        judge=CouncilRole(
            name="judge",
            agent="council_judge",
            model="council-judge-model",
            fallback_model="council-judge-fallback",
            prompt="judge",
        ),
    )


def test_resolve_reviewer_pool_metadata_selection_and_ordering() -> None:
    pool = resolve_reviewer_pool(
        _pool_config(),
        _agents(),
        implementer=_implementer(),
        council_roles=_council(),
    )

    assert [route.risk for route in pool.routes()] == ["low", "medium", "high"]
    assert [role.agent for role in pool.all_roles()] == [
        "reviewer_low",
        "reviewer_low_fallback",
        "reviewer_medium",
        "reviewer_high",
        "reviewer_high_fallback",
    ]
    low = pool.low.primary
    assert isinstance(low, CodingRole)
    assert low.name == "reviewer"
    assert low.agent == "reviewer_low"
    assert low.model == "reviewer-low-model"
    assert low.prompt == "review low"
    assert low.temperature == 0.1
    assert pool.medium.primary.fallback_model == "reviewer-medium-fallback-model"
    assert pool.low.fallback is not None and pool.low.fallback.agent == "reviewer_low_fallback"
    assert pool.medium.fallback is None

    medium = pool.select_reviewer("medium")
    assert isinstance(medium, select_reviewer(pool, "medium").__class__)
    assert medium.role.agent == "reviewer_medium"
    assert medium.risk == "medium"
    assert medium.fallback is False
    assert "primary" in medium.rationale
    assert medium.agent == "reviewer_medium"
    assert medium.model == "reviewer-medium-model"

    high_fallback = pool.select_reviewer("high", fallback=True)
    assert high_fallback.role.agent == "reviewer_high_fallback"
    assert high_fallback.fallback is True
    assert "fallback" in high_fallback.rationale
    assert select_reviewer(pool, "low").role.agent == "reviewer_low"
    assert pool.role_models()["reviewer_high"] == ("reviewer-high-model", None)
    assert pool.role_models()["reviewer_high_fallback"] == ("reviewer-high-fallback-model", None)

    with pytest.raises(ValueError, match="unknown review risk"):
        pool.select_reviewer("extreme")
    with pytest.raises(ReviewerPoolError):
        pool.select_reviewer("medium", fallback=True)


def test_resolve_reviewer_pool_rejects_missing_agent_prompt_duplicates_and_quota() -> None:
    config = _pool_config()
    agents = _agents()

    missing = dict(agents)
    missing.pop("reviewer_high_fallback")
    with pytest.raises(RoleAgentMissingError) as caught:
        resolve_reviewer_pool(config, missing)
    assert caught.value.agent == "reviewer_high_fallback"

    blank = dict(agents)
    blank["reviewer_medium"] = _agent("   ", "reviewer-medium-model")
    with pytest.raises(RoleConfigError, match="prompt"):
        resolve_reviewer_pool(config, blank)

    with pytest.raises(RoleConfigError):
        resolve_reviewer_pool(
            ReviewConfig(
                pool=ReviewPoolConfig(
                    low=ReviewerTierConfig(primary="reviewer_low", fallback="reviewer_low"),
                    medium=ReviewerTierConfig(primary="reviewer_medium"),
                    high=ReviewerTierConfig(primary="reviewer_high"),
                )
            ),
            agents,
        )

    same_model = dict(agents)
    same_model["reviewer_low_fallback"] = _agent("backup", "reviewer-low-model")
    with pytest.raises(ReviewerIndependenceError):
        resolve_reviewer_pool(config, same_model)

    quota = {
        "reviewer-low-model": object(),
        "reviewer-low-fallback-model": object(),
        "reviewer-medium-model": object(),
        "reviewer-medium-fallback-model": object(),
        "reviewer-high-model": object(),
    }
    with pytest.raises(RoleConfigError, match="reviewer-high-fallback-model"):
        resolve_reviewer_pool(config, agents, quota_models=quota)


@pytest.mark.parametrize(
    ("agent_name", "model"),
    [
        ("reviewer_low", "implementer-model"),
        ("reviewer_low_fallback", "openai/implementer-fallback"),
        ("reviewer_medium", "council-a-model"),
        ("reviewer_high", "anthropic/council-judge-fallback"),
        ("reviewer_high_fallback", "openai/council-b-model"),
    ],
)
def test_pool_independence_rejects_implementer_council_and_alias_collisions(agent_name: str, model: str) -> None:
    agents = _agents()
    existing = agents[agent_name]
    agents[agent_name] = existing.model_copy(update={"llm": OrchidLLMConfig(model=model, fallback_model=None)})

    with pytest.raises(ReviewerIndependenceError) as caught:
        resolve_reviewer_pool(
            _pool_config(),
            agents,
            implementer=_implementer(),
            council_roles=_council(),
        )
    assert caught.value.code == "reviewer_not_independent"


def test_pool_independence_rejects_role_fallback_model_collision() -> None:
    agents = _agents()
    agents["reviewer_medium"] = _agent(
        "review medium",
        "reviewer-medium-model",
        "council-judge-fallback",
    )
    with pytest.raises(ReviewerIndependenceError):
        resolve_reviewer_pool(
            _pool_config(),
            agents,
            implementer=_implementer(),
            council_roles=_council(),
        )


def test_runtime_role_independence_revalidation_fails_closed() -> None:
    role = CodingRole(
        name="reviewer",
        agent="reviewer-agent",
        model="reviewer-model",
        fallback_model="gpt-5",
        prompt="review",
    )
    validate_reviewer_role_independence(
        role,
        implementer=CodingRole(
            name="implementer",
            agent="implementer-agent",
            model="implementer-model",
            prompt="implement",
        ),
        council_roles=_council(),
    )
    colliding = CodingRole(
        name="reviewer",
        agent="reviewer-agent",
        model="council-a-model",
        prompt="review",
    )
    with pytest.raises(ReviewerIndependenceError):
        validate_reviewer_role_independence(
            colliding,
            implementer=_implementer(),
            council_roles=_council(),
        )
    with pytest.raises(ReviewerIndependenceError):
        validate_reviewer_role_independence(
            CodingRole(
                name="reviewer",
                agent="reviewer-agent",
                model="openai/council-judge-model",
                prompt="review",
            ),
            implementer=_implementer(),
            council_roles=_council(),
        )
    with pytest.raises(ReviewerIndependenceError):
        validate_reviewer_role_independence(
            CodingRole(
                name="reviewer",
                agent="reviewer-agent",
                model="council-b-model",
                prompt="review",
            ),
            implementer=None,
            council_roles=_council(),
        )


def test_single_reviewer_independence_includes_council_models() -> None:
    reviewer = CodingRole(
        name="reviewer",
        agent="reviewer-agent",
        model="reviewer-model",
        fallback_model="reviewer-fallback",
        prompt="review",
    )
    assert_reviewer_independence(reviewer, _implementer(), council_roles=_council())

    colliding = CodingRole(
        name="reviewer",
        agent="reviewer-agent",
        model="council-a-fallback",
        prompt="review",
    )
    with pytest.raises(ReviewerIndependenceError) as caught:
        assert_reviewer_independence(colliding, _implementer(), council_roles=_council())
    assert caught.value.code == "reviewer_not_independent"
    with pytest.raises(ReviewerIndependenceError):
        assert_reviewer_independence(
            CodingRole(
                name="reviewer",
                agent="reviewer-agent",
                model="reviewer-model",
                fallback_model="council-judge-model",
                prompt="review",
            ),
            _implementer(),
            council_roles=_council(),
        )


def test_resolve_roles_extended_reviewer_independence_with_council() -> None:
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
    roles = resolve_roles(config, agents, council_roles=_council())
    assert isinstance(roles, CodingRoles)
    assert roles.reviewer is not None
    agents["reviewer-agent"] = _agent("review", "council-judge-model")
    with pytest.raises(ReviewerIndependenceError):
        resolve_roles(config, agents, council_roles=_council())


def test_reviewer_route_rejects_bad_tier_and_matching_primary_models() -> None:
    role = CodingRole(name="reviewer", agent="reviewer-a", model="reviewer-model", prompt="review")
    with pytest.raises(ValueError):
        ReviewerRoute(risk="unknown", primary=role)  # type: ignore[arg-type]
    same = CodingRole(name="reviewer", agent="reviewer-b", model="reviewer-model", prompt="review")
    with pytest.raises(ReviewerIndependenceError):
        ReviewerRoute(risk="low", primary=role, fallback=same)
    pool = ReviewerPool(
        low=ReviewerRoute(risk="low", primary=role),
        medium=ReviewerRoute(risk="medium", primary=role),
        high=ReviewerRoute(risk="high", primary=role),
    )
    with pytest.raises(ValueError):
        pool.route_for("bogus")
