"""Schema and loader tests for the additive risk-tiered reviewer pool."""

from __future__ import annotations

import copy
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from orchid_coding.config import CodingConfig, CodingConfigError, load_coding_config

ROLES = {
    "planner": {"agent": "planner_agent"},
    "implementer": {"agent": "implementer_agent"},
    "verifier": {"agent": "verifier_agent"},
}
AGENTS = {
    "planner_agent": {"description": "plan", "prompt": "plan", "llm": {"model": "planner-model"}},
    "implementer_agent": {
        "description": "impl",
        "prompt": "impl",
        "llm": {"model": "implementer-model", "fallback_model": "implementer-fallback"},
    },
    "verifier_agent": {"description": "verify", "prompt": "verify", "llm": {"model": "verifier-model"}},
    "reviewer_low": {"description": "low", "prompt": "review low", "llm": {"model": "reviewer-low-model"}},
    "reviewer_low_fallback": {
        "description": "low backup",
        "prompt": "review low backup",
        "llm": {"model": "reviewer-low-fallback-model"},
    },
    "reviewer_medium": {
        "description": "medium",
        "prompt": "review medium",
        "llm": {"model": "reviewer-medium-model", "fallback_model": "reviewer-medium-fallback-model"},
    },
    "reviewer_high": {"description": "high", "prompt": "review high", "llm": {"model": "reviewer-high-model"}},
    "reviewer_high_fallback": {
        "description": "high backup",
        "prompt": "review high backup",
        "llm": {"model": "reviewer-high-fallback-model"},
    },
}
COUNCIL_AGENTS = {
    "council_a": {"description": "a", "prompt": "propose", "llm": {"model": "council-a-model"}},
    "council_b": {"description": "b", "prompt": "propose", "llm": {"model": "council-b-model"}},
    "council_judge": {"description": "j", "prompt": "judge", "llm": {"model": "council-judge-model"}},
}
PIPELINE = {
    "definitions": {
        "council": {
            "jobs": {
                "propose_one": {
                    "kind": "deterministic",
                    "uses": "orchid_coding.council.steps.propose_candidate",
                },
                "propose": {
                    "kind": "map",
                    "over": "input.proposers",
                    "as": "proposer",
                    "job": "propose_one",
                    "concurrency": 2,
                },
                "judge": {
                    "kind": "decision",
                    "decision_model": "council_judge",
                    "question": "Which proposal?",
                    "labels": ["proposal_0", "proposal_1", "no_valid"],
                    "fallback": "no_valid",
                    "context_from": "jobs.propose.output",
                    "depends_on": ["propose"],
                },
            }
        }
    }
}
QUOTA = {
    "models": {
        "planner-model": {"role": "complex", "limits": {"month": 1_000}},
        "implementer-model": {"role": "bulk", "limits": {"month": 1_000}},
        "implementer-fallback": {"role": "escalation", "limits": {"month": 1_000}},
        "verifier-model": {"role": "review", "limits": {"month": 1_000}},
        "reviewer-low-model": {"role": "review", "limits": {"month": 1_000}},
        "reviewer-low-fallback-model": {"role": "review", "limits": {"month": 1_000}},
        "reviewer-medium-model": {"role": "review", "limits": {"month": 1_000}},
        "reviewer-medium-fallback-model": {"role": "review", "limits": {"month": 1_000}},
        "reviewer-high-model": {"role": "review", "limits": {"month": 1_000}},
        "reviewer-high-fallback-model": {"role": "review", "limits": {"month": 1_000}},
    }
}


def pool_block(**overrides: object) -> dict[str, object]:
    data: dict[str, object] = {
        "low": {"primary": "reviewer_low", "fallback": "reviewer_low_fallback"},
        "medium": {"primary": "reviewer_medium"},
        "high": {"primary": "reviewer_high", "fallback": "reviewer_high_fallback"},
    }
    data.update(overrides)
    return data


def review_block(**overrides: object) -> dict[str, object]:
    data: dict[str, object] = {
        "mode": "risky",
        "risky_min_risk": "medium",
        "pool": pool_block(),
    }
    data.update(overrides)
    return data


def document(**coding_overrides: object) -> dict[str, object]:
    coding: dict[str, object] = {
        "roles": copy.deepcopy(ROLES),
        "review": review_block(),
        **coding_overrides,
    }
    return {
        "agents": copy.deepcopy(AGENTS),
        "coding": coding,
    }


def write_doc(tmp_path: Path, doc: dict[str, object]) -> Path:
    path = tmp_path / "coding.yaml"
    path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return path


def test_review_config_defaults_keep_old_configs_unchanged() -> None:
    config = CodingConfig.model_validate({"roles": ROLES})
    assert config.review.mode == "always"
    assert config.review.risky_min_risk == "medium"
    assert config.review.pool is None


def test_review_pool_schema_accepts_full_block() -> None:
    config = CodingConfig.model_validate({"roles": ROLES, "review": review_block()})
    assert config.review.mode == "risky"
    assert config.review.risky_min_risk == "medium"
    assert config.review.pool is not None
    assert config.review.pool.low.primary == "reviewer_low"
    assert config.review.pool.low.fallback == "reviewer_low_fallback"
    assert config.review.pool.medium.fallback is None
    assert config.review.pool.high.primary == "reviewer_high"


@pytest.mark.parametrize(
    "review",
    [
        {"mode": "always", "bogus": True, "pool": pool_block()},
        {"mode": "always", "risky_min_risk": "extreme", "pool": pool_block()},
        {"mode": "always", "pool": {"low": {"primary": "reviewer_low"}, "medium": {"primary": "reviewer_medium"}}},
        {"mode": "always", "pool": pool_block(extra={"primary": "reviewer_high"})},
        {"mode": "always", "pool": pool_block(low={"primary": "  "})},
        {"mode": "always", "pool": pool_block(low={"primary": "reviewer_low", "fallback": "  "})},
        {"mode": "always", "pool": pool_block(high={"primary": "reviewer_high", "unknown": "x"})},
    ],
)
def test_review_pool_schema_rejects_invalid_shapes(review: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        CodingConfig.model_validate({"roles": ROLES, "review": review})


def test_review_pool_conflicts_with_single_reviewer_role() -> None:
    roles = {**ROLES, "reviewer": {"agent": "reviewer_agent"}}
    with pytest.raises(ValidationError, match="cannot be combined"):
        CodingConfig.model_validate({"roles": roles, "review": review_block()})


def test_loader_accepts_pool_and_injects_models_while_preserving_config(tmp_path: Path) -> None:
    loaded = load_coding_config(write_doc(tmp_path, document()), validate_targets=False)
    assert loaded.config.review.pool is not None
    assert loaded.config.review.risky_min_risk == "medium"
    assert loaded.missing_models == ()
    for agent_name in ("reviewer_low", "reviewer_low_fallback", "reviewer_medium", "reviewer_high"):
        assert loaded.merged_document["agents"][agent_name]["llm"]["model"]


def test_loader_rejects_unknown_pool_agent_blank_prompt_and_missing_model(tmp_path: Path) -> None:
    doc = document()
    doc["coding"]["review"]["pool"]["low"]["fallback"] = "ghost"  # type: ignore[index]
    with pytest.raises(CodingConfigError) as caught:
        load_coding_config(write_doc(tmp_path, doc), validate_targets=False)
    assert caught.value.code == "config_invalid"
    assert "ghost" in str(caught.value)

    doc = document()
    doc["agents"]["reviewer_medium"]["prompt"] = "   "  # type: ignore[index]
    with pytest.raises(CodingConfigError) as caught:
        load_coding_config(write_doc(tmp_path, doc), validate_targets=False)
    assert caught.value.code == "config_invalid"
    assert "prompt" in str(caught.value)

    doc = document()
    doc["agents"]["reviewer_high"].pop("llm")  # type: ignore[index]
    with pytest.raises(CodingConfigError) as caught:
        load_coding_config(write_doc(tmp_path, doc), validate_targets=False, env={})
    assert caught.value.code == "model_not_configured"
    assert "reviewer_high" in str(caught.value)


def test_loader_pool_model_resolution_uses_defaults_and_env(tmp_path: Path) -> None:
    doc = document()
    doc["defaults"] = {"llm": {"model": "default-model"}}
    doc["agents"]["reviewer_low"].pop("llm")  # type: ignore[index]
    loaded = load_coding_config(write_doc(tmp_path, doc), validate_targets=False)
    assert loaded.merged_document["agents"]["reviewer_low"]["llm"]["model"] == "default-model"
    assert loaded.merged_document["agents"]["reviewer_medium"]["llm"]["model"] == "reviewer-medium-model"

    doc2 = document()
    doc2["agents"]["reviewer_high"].pop("llm")  # type: ignore[index]
    loaded2 = load_coding_config(
        write_doc(tmp_path, doc2),
        validate_targets=False,
        env={"ORCHID_CODING_MODEL": "env-model"},
    )
    assert loaded2.merged_document["agents"]["reviewer_high"]["llm"]["model"] == "env-model"


def test_loader_rejects_pool_quota_missing_primary_or_fallback(tmp_path: Path) -> None:
    doc = document(quota=copy.deepcopy(QUOTA))
    del doc["coding"]["quota"]["models"]["reviewer-medium-fallback-model"]  # type: ignore[index]
    with pytest.raises(CodingConfigError) as caught:
        load_coding_config(write_doc(tmp_path, doc), validate_targets=False)
    assert caught.value.code == "config_invalid"
    assert "reviewer-medium-fallback-model" in str(caught.value)


@pytest.mark.parametrize(
    ("agent", "model"),
    [
        ("reviewer_low", "implementer-model"),
        ("reviewer_low_fallback", "openai/implementer-fallback"),
        ("reviewer_high", "anthropic/council-a-model"),
        ("reviewer_high_fallback", "council-judge-model"),
    ],
)
def test_loader_rejects_pool_independence_violations_including_council(tmp_path: Path, agent: str, model: str) -> None:
    doc = document(
        council={
            "enabled": True,
            "pipeline": "council",
            "proposers": ["council_a", "council_b"],
            "judge": "council_judge",
            "max_concurrency": 2,
            "timeout_seconds": 180,
            "max_calls": 6,
            "max_tokens_per_task": 80_000,
        }
    )
    doc["agents"].update(copy.deepcopy(COUNCIL_AGENTS))  # type: ignore[union-attr]
    doc["pipelines"] = copy.deepcopy(PIPELINE)
    doc["agents"][agent]["llm"]["model"] = model  # type: ignore[index]
    if agent == "reviewer_high_fallback":
        doc["agents"][agent]["llm"].pop("fallback_model", None)  # type: ignore[index]
    with pytest.raises(CodingConfigError) as caught:
        load_coding_config(write_doc(tmp_path, doc), validate_targets=False)
    assert caught.value.code == "reviewer_not_independent"
    assert "reviewer" in str(caught.value)


def test_loader_rejects_single_reviewer_colliding_with_council_model(tmp_path: Path) -> None:
    roles = {**ROLES, "reviewer": {"agent": "reviewer_agent"}}
    agents = {**copy.deepcopy(AGENTS), **copy.deepcopy(COUNCIL_AGENTS)}
    agents["reviewer_agent"] = {
        "description": "review",
        "prompt": "review",
        "llm": {"model": "council-judge-model"},
    }
    doc = {
        "agents": agents,
        "pipelines": copy.deepcopy(PIPELINE),
        "coding": {
            "roles": roles,
            "council": {
                "enabled": True,
                "pipeline": "council",
                "proposers": ["council_a", "council_b"],
                "judge": "council_judge",
                "max_concurrency": 2,
                "timeout_seconds": 180,
                "max_calls": 6,
                "max_tokens_per_task": 80_000,
            },
        },
    }
    with pytest.raises(CodingConfigError) as caught:
        load_coding_config(write_doc(tmp_path, doc), validate_targets=False)
    assert caught.value.code == "reviewer_not_independent"


def test_documented_reviewer_pool_yaml_example_loads(tmp_path: Path) -> None:
    review_doc = (Path(__file__).resolve().parents[2] / "docs" / "reviewer.md").read_text(encoding="utf-8")
    block = review_doc.split("```yaml", 1)[1].split("```", 1)[0]
    doc = yaml.safe_load(block)
    loaded = load_coding_config(write_doc(tmp_path, doc), validate_targets=False, env={})
    assert loaded.config.review.pool is not None
    assert loaded.config.review.mode == "risky"
    assert loaded.config.review.risky_min_risk == "medium"
    assert loaded.missing_models == ()
