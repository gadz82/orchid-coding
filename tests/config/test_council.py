"""Schema and loader acceptance/rejection tests for the council configuration."""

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
        "llm": {"model": "shared-model", "fallback_model": "fallback-model"},
    },
    "verifier_agent": {"description": "verify", "prompt": "verify", "llm": {"model": "verifier-model"}},
    "council_a": {
        "description": "a",
        "prompt": "propose a",
        "llm": {"model": "model-a", "fallback_model": "fallback-a"},
    },
    "council_b": {
        "description": "b",
        "prompt": "propose b",
        "llm": {"model": "model-b", "fallback_model": "fallback-b"},
    },
    "council_judge": {"description": "j", "prompt": "judge", "llm": {"model": "model-judge"}},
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
                    "question": "Which proposal best satisfies the task?",
                    "labels": ["proposal_0", "proposal_1", "no_valid"],
                    "fallback": "no_valid",
                    "context_from": "jobs.propose.output",
                    "depends_on": ["propose"],
                },
            }
        }
    }
}


def council_block(**overrides: object) -> dict[str, object]:
    data: dict[str, object] = {
        "enabled": True,
        "pipeline": "council",
        "proposers": ["council_a", "council_b"],
        "judge": "council_judge",
        "max_concurrency": 2,
        "timeout_seconds": 180,
        "max_calls": 6,
        "max_tokens_per_task": 80_000,
    }
    data.update(overrides)
    return data


def document(**coding_overrides: object) -> dict[str, object]:
    coding: dict[str, object] = {
        "roles": ROLES,
        "council": council_block(),
        **coding_overrides,
    }
    return {
        "agents": copy.deepcopy(AGENTS),
        "pipelines": copy.deepcopy(PIPELINE),
        "coding": coding,
    }


def write_doc(tmp_path: Path, doc: dict[str, object]) -> Path:
    path = tmp_path / "coding.yaml"
    path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return path


# ── Schema ────────────────────────────────────────────────────────────


def test_council_is_disabled_by_default_and_absent_from_old_configs() -> None:
    config = CodingConfig.model_validate({"roles": ROLES})
    assert config.council is None


def test_council_schema_defaults_and_accepts_full_block() -> None:
    config = CodingConfig.model_validate({"roles": ROLES, "council": council_block(enabled=False)})
    assert config.council is not None
    assert config.council.enabled is False
    assert config.council.invocation == "decision"
    assert config.council.on_failure == "single_implementer"
    assert config.council.max_concurrency == 2
    assert config.council.timeout_seconds == 180.0
    assert config.council.max_calls == 6
    assert config.council.max_tokens_per_task == 80_000

    always = CodingConfig.model_validate(
        {
            "roles": ROLES,
            "council": council_block(
                invocation="always",
                on_failure="pause",
                max_concurrency=3,
                timeout_seconds=30.5,
                max_calls=8,
                max_tokens_per_task=40_000,
            ),
        }
    )
    assert always.council is not None
    assert always.council.invocation == "always"
    assert always.council.on_failure == "pause"
    assert always.council.max_concurrency == 3
    assert always.council.timeout_seconds == 30.5


@pytest.mark.parametrize(
    "overrides",
    [
        {"bogus": 1},
        {"pipeline": ""},
        {"pipeline": "   "},
        {"proposers": ["only_one"]},
        {"proposers": []},
        {"proposers": ["a", "a"]},
        {"proposers": ["a", "  "]},
        {"judge": ""},
        {"judge": "   "},
        {"invocation": "sometimes"},
        {"on_failure": "retry"},
        {"max_concurrency": 0},
        {"timeout_seconds": 0},
        {"timeout_seconds": -1},
        {"timeout_seconds": float("inf")},
        {"timeout_seconds": float("nan")},
        {"max_calls": 0},
        {"max_tokens_per_task": 0},
    ],
)
def test_council_schema_rejects_invalid_values_and_unknown_keys(overrides: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        CodingConfig.model_validate({"roles": ROLES, "council": council_block(**overrides)})


def test_council_block_requires_pipeline_proposers_and_judge() -> None:
    for missing in ("pipeline", "proposers", "judge"):
        block = council_block()
        block.pop(missing)
        with pytest.raises(ValidationError):
            CodingConfig.model_validate({"roles": ROLES, "council": block})


def test_council_budgets_must_fit_coding_limits() -> None:
    with pytest.raises(ValidationError, match="max_llm_calls_per_task"):
        CodingConfig.model_validate(
            {
                "roles": ROLES,
                "limits": {"max_llm_calls_per_task": 3},
                "council": council_block(max_calls=4),
            }
        )
    with pytest.raises(ValidationError, match="max_tokens_per_task"):
        CodingConfig.model_validate(
            {
                "roles": ROLES,
                "limits": {"max_tokens_per_task": 1000},
                "council": council_block(max_tokens_per_task=2000),
            }
        )
    accepted = CodingConfig.model_validate(
        {
            "roles": ROLES,
            "limits": {"max_llm_calls_per_task": 4, "max_tokens_per_task": 2000},
            "council": council_block(max_calls=4, max_tokens_per_task=2000),
        }
    )
    assert accepted.council is not None


# ── Loader integration ────────────────────────────────────────────────


def test_loader_accepts_enabled_council_and_synthesizes_judge_decision_model(tmp_path: Path) -> None:
    loaded = load_coding_config(write_doc(tmp_path, document()), validate_targets=False)
    assert loaded.config.council is not None
    assert loaded.config.council.enabled is True
    assert loaded.merged_document["decision_models"]["council_judge"]["protocol"] == "llm"
    assert loaded.merged_document["decision_models"]["council_judge"]["model"] == "model-judge"


def test_loader_preserves_declared_judge_decision_model(tmp_path: Path) -> None:
    doc = document()
    doc["decision_models"] = {"council_judge": {"protocol": "stub", "stub": {"answers": {}}}}
    loaded = load_coding_config(write_doc(tmp_path, doc), validate_targets=False)
    assert loaded.merged_document["decision_models"]["council_judge"]["protocol"] == "stub"


def test_loader_disabled_council_does_not_require_pipeline_or_agents(tmp_path: Path) -> None:
    doc = {
        "coding": {
            "enabled": False,
            "council": council_block(enabled=False),
        }
    }
    loaded = load_coding_config(write_doc(tmp_path, doc), validate_targets=False)
    assert loaded.config.enabled is False
    assert loaded.config.council is not None
    assert loaded.config.council.enabled is False


def test_loader_accepts_council_agent_model_from_env_fallback(tmp_path: Path) -> None:
    doc = document()
    doc["agents"]["council_a"].pop("llm")  # type: ignore[index]
    loaded = load_coding_config(
        write_doc(tmp_path, doc),
        validate_targets=False,
        env={"ORCHID_CODING_MODEL": "env-council-model"},
    )
    assert loaded.merged_document["agents"]["council_a"]["llm"]["model"] == "env-council-model"


def test_loader_council_model_resolution_honours_defaults_and_explicit_agent(tmp_path: Path) -> None:
    doc = document()
    doc["defaults"] = {"llm": {"model": "default-model"}}
    doc["agents"]["council_a"].pop("llm")  # type: ignore[index]
    loaded = load_coding_config(write_doc(tmp_path, doc), validate_targets=False)
    assert loaded.merged_document["agents"]["council_a"]["llm"]["model"] == "default-model"
    assert loaded.merged_document["agents"]["council_b"]["llm"]["model"] == "model-b"

    doc2 = document()
    doc2["defaults"] = {"llm": {"model": "default-model"}}
    loaded2 = load_coding_config(write_doc(tmp_path, doc2), validate_targets=False)
    assert loaded2.merged_document["agents"]["council_a"]["llm"]["model"] == "model-a"


def test_loader_council_model_resolution_prefers_repo_layer_over_user(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    repo.mkdir()
    (home / ".orchid" / "coding").mkdir(parents=True)
    base = document()
    user_doc = copy.deepcopy(base)
    user_doc["agents"]["council_a"]["llm"]["model"] = "user-a"  # type: ignore[index]
    (home / ".orchid" / "coding" / "agents.yaml").write_text(yaml.safe_dump(user_doc), encoding="utf-8")
    repo_doc = {"agents": {"council_a": {"llm": {"model": "repo-a"}}}}
    (repo / ".orchid-coding.yaml").write_text(yaml.safe_dump(repo_doc), encoding="utf-8")
    loaded = load_coding_config(repository=repo, home=home, validate_targets=False)
    assert loaded.merged_document["agents"]["council_a"]["llm"]["model"] == "repo-a"


def test_loader_rejects_non_mapping_decision_models_with_council(tmp_path: Path) -> None:
    doc = document()
    doc["decision_models"] = ["not", "a", "mapping"]
    with pytest.raises(CodingConfigError) as caught:
        load_coding_config(write_doc(tmp_path, doc), validate_targets=False)
    assert caught.value.code == "config_invalid"
    assert "decision_models must be a mapping" in str(caught.value)


def test_loader_blank_explicit_council_model_maps_to_config_invalid(tmp_path: Path) -> None:
    doc = document()
    doc["agents"]["council_a"]["llm"]["model"] = "   "  # type: ignore[index]
    with pytest.raises(CodingConfigError) as caught:
        load_coding_config(write_doc(tmp_path, doc), validate_targets=False)
    assert caught.value.code == "config_invalid"
    assert "council_a" in str(caught.value)


def test_loader_null_council_agent_reports_mapping_error(tmp_path: Path) -> None:
    doc = document()
    doc["agents"]["council_a"] = None  # type: ignore[index]
    with pytest.raises(CodingConfigError) as caught:
        load_coding_config(write_doc(tmp_path, doc), validate_targets=False)
    assert caught.value.code == "config_invalid"
    assert "must be a mapping" in str(caught.value)


def test_loader_missing_council_model_fails_closed_with_typed_code(tmp_path: Path) -> None:
    doc = document()
    doc["agents"]["council_a"].pop("llm")  # type: ignore[index]
    with pytest.raises(CodingConfigError) as caught:
        load_coding_config(write_doc(tmp_path, doc), validate_targets=False, env={})
    assert caught.value.code == "model_not_configured"
    assert "council_a" in str(caught.value)


def test_loader_rejects_unknown_council_agent(tmp_path: Path) -> None:
    doc = document()
    doc["coding"]["council"]["proposers"] = ["council_a", "ghost"]  # type: ignore[index]
    with pytest.raises(CodingConfigError) as caught:
        load_coding_config(write_doc(tmp_path, doc), validate_targets=False)
    assert caught.value.code == "config_invalid"
    assert "ghost" in str(caught.value)


def test_loader_rejects_blank_council_prompt(tmp_path: Path) -> None:
    doc = document()
    doc["agents"]["council_judge"]["prompt"] = "   "  # type: ignore[index]
    with pytest.raises(CodingConfigError) as caught:
        load_coding_config(write_doc(tmp_path, doc), validate_targets=False)
    assert caught.value.code == "config_invalid"
    assert "prompt" in str(caught.value)


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (
            lambda doc: doc["agents"]["council_b"]["llm"].update({"model": "model-a", "fallback_model": None}),
            "model-a",
        ),
        (
            lambda doc: doc["agents"]["council_b"]["llm"].update({"model": "openai/model-a"}),
            "model-a",
        ),
        (
            lambda doc: doc["agents"]["council_judge"]["llm"].update({"model": "fallback-b"}),
            "must differ",
        ),
        (
            lambda doc: doc["agents"]["council_judge"]["llm"].update(
                {"model": "model-judge", "fallback_model": "fallback-a"}
            ),
            "must differ",
        ),
    ],
)
def test_loader_rejects_model_independence_violations(tmp_path: Path, change: object, expected: str) -> None:
    doc = document()
    change(doc)  # type: ignore[operator]
    with pytest.raises(CodingConfigError) as caught:
        load_coding_config(write_doc(tmp_path, doc), validate_targets=False)
    assert caught.value.code == "config_invalid"
    assert expected in str(caught.value)


def test_loader_rejects_judge_fallback_colliding_with_its_primary(tmp_path: Path) -> None:
    doc = document()
    doc["agents"]["council_judge"]["llm"]["fallback_model"] = "openai/model-judge"  # type: ignore[index]
    with pytest.raises(CodingConfigError) as caught:
        load_coding_config(write_doc(tmp_path, doc), validate_targets=False)
    assert caught.value.code == "config_invalid"
    assert "fallback_model" in str(caught.value)


def test_loader_duplicate_proposer_agent_is_schema_rejected(tmp_path: Path) -> None:
    doc = document(council=council_block(proposers=["council_a", "council_a"]))
    with pytest.raises(CodingConfigError) as caught:
        load_coding_config(write_doc(tmp_path, doc), validate_targets=False)
    assert caught.value.code == "config_invalid"


def test_loader_validates_council_quota_primary_and_fallback_models(tmp_path: Path) -> None:
    quota = {
        "models": {
            "planner-model": {"role": "complex", "limits": {"5h": 10}},
            "shared-model": {"role": "bulk", "limits": {"5h": 10}},
            "fallback-model": {"role": "escalation", "limits": {"5h": 10}},
            "verifier-model": {"role": "review", "limits": {"5h": 10}},
            "model-a": {"role": "bulk", "limits": {"5h": 10}},
            "model-b": {"role": "bulk", "limits": {"5h": 10}},
            "model-judge": {"role": "review", "limits": {"5h": 10}},
            "fallback-a": {"role": "escalation", "limits": {"5h": 10}},
            "fallback-b": {"role": "escalation", "limits": {"5h": 10}},
        }
    }
    doc = document(quota=quota)
    loaded = load_coding_config(write_doc(tmp_path, doc), validate_targets=False)
    assert loaded.config.quota.models["model-a"].role == "bulk"

    del doc["coding"]["quota"]["models"]["fallback-b"]  # type: ignore[index]
    with pytest.raises(CodingConfigError) as caught:
        load_coding_config(write_doc(tmp_path, doc), validate_targets=False)
    assert caught.value.code == "config_invalid"
    assert "fallback-b" in str(caught.value)

    doc2 = document(quota={"models": {"planner-model": {"role": "complex", "limits": {"5h": 10}}}})
    with pytest.raises(CodingConfigError) as caught:
        load_coding_config(write_doc(tmp_path, doc2), validate_targets=False)
    assert caught.value.code == "config_invalid"


def test_loader_validates_council_pipeline_contract_at_load(tmp_path: Path) -> None:
    doc = document()
    doc["pipelines"]["definitions"]["council"]["jobs"]["judge"]["labels"] = ["proposal_0", "no_valid"]  # type: ignore[index]
    with pytest.raises(CodingConfigError) as caught:
        load_coding_config(write_doc(tmp_path, doc), validate_targets=False)
    assert caught.value.code == "config_invalid"
    assert "labels" in str(caught.value)

    doc2 = document()
    del doc2["pipelines"]["definitions"]["council"]["jobs"]["judge"]["context_from"]  # type: ignore[index]
    with pytest.raises(CodingConfigError) as caught:
        load_coding_config(write_doc(tmp_path, doc2), validate_targets=False)
    assert caught.value.code == "config_invalid"
    assert "context_from" in str(caught.value)


def test_loader_ignores_council_pipeline_validation_when_council_disabled(tmp_path: Path) -> None:
    doc = document(council=council_block(enabled=False))
    doc["pipelines"] = {"definitions": {}}
    loaded = load_coding_config(write_doc(tmp_path, doc), validate_targets=False)
    assert loaded.config.council is not None and loaded.config.council.enabled is False
