"""Acceptance and rejection tests for the strict ``coding:`` configuration."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from orchid_ai.config.schema import OrchidLLMConfig
from pydantic import ValidationError

from orchid_coding.config import CodingConfig, CodingConfigError, load_coding_config
from orchid_coding.config.globs import GlobPatternError, compile_pattern, has_glob_magic, matches
from orchid_coding.config.schema import ContextSharesConfig

ROLES = {
    "planner": {"agent": "planner_agent"},
    "implementer": {"agent": "implementer_agent"},
    "verifier": {"agent": "verifier_agent"},
}
AGENT_NAMES = ("planner_agent", "implementer_agent", "verifier_agent")
AGENTS = {
    "planner_agent": {"llm": {"model": "planner-model"}},
    "implementer_agent": {"llm": {"model": "shared-model", "fallback_model": "fallback-model"}},
    "verifier_agent": {"llm": {"model": "verifier-model", "fallback_model": "shared-model"}},
}
QUOTA = {
    "models": {
        "planner-model": {"role": "complex", "limits": {"5h": 1_000, "week": 5_000, "month": 20_000}},
        "shared-model": {"role": "bulk", "limits": {"5h": 2_000}},
        "fallback-model": {"role": "escalation", "limits": {"5h": 500}},
        "verifier-model": {"role": "review", "limits": {"week": 10_000}},
    }
}


def coding(**overrides: object) -> dict[str, object]:
    data: dict[str, object] = {"roles": ROLES}
    data.update(overrides)
    return data


def write_yaml(path: Path, document: dict[str, object]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    return path


def test_minimal_config_uses_documented_defaults() -> None:
    config = CodingConfig.model_validate(coding())

    assert config.enabled is True
    assert config.workspace.repository == Path(".")
    assert config.workspace.base_ref == "main"
    assert config.workspace.worktree_root == Path("~/.orchid/coding/worktrees")
    assert config.workspace.keep_worktree is False

    assert config.target.include == ["**/*"]
    assert config.target.exclude
    assert config.target.allow_delete is False

    assert config.limits.max_tasks == 12
    assert config.limits.max_attempts_per_task == 3
    assert config.limits.max_edit_rounds_per_task == 8
    assert config.limits.max_tool_rounds_per_task == 40
    assert config.limits.max_llm_calls_per_task == 48
    assert config.limits.deadline_minutes == 90
    assert config.limits.max_tokens_per_task == 120_000
    assert config.limits.max_diff_lines == 600

    assert config.sandbox.backend == "docker"
    assert config.sandbox.image is None
    assert config.sandbox.network == "none"
    assert config.sandbox.memory == "4g"
    assert config.sandbox.cpus == 2.0
    assert config.sandbox.pids_limit == 512
    assert config.sandbox.command_timeout_seconds == 600
    assert config.sandbox.max_output_bytes == 200_000
    assert ["pytest"] in config.sandbox.allowlist
    assert ["git", "status"] in config.sandbox.allowlist

    assert config.quota.windows == ["5h", "week", "month"]
    assert config.quota.models == {}
    assert config.quota.on_exhausted == "fallback"

    assert config.context.total_tokens == 120_000
    assert config.context.shares.model_dump() == {
        "instructions": 0.05,
        "task": 0.10,
        "repo_map": 0.15,
        "symbols": 0.45,
        "attempts": 0.15,
        "tool_output": 0.10,
    }

    assert config.events.retention_events == 5000
    assert config.events.heartbeat_seconds == 15.0

    assert config.store.path == Path("~/.orchid/coding/coding.db")
    assert config.runtime.mode == "auto"
    assert config.runtime.sync_threshold_minutes == 10
    assert config.runtime.heartbeat_seconds == 30
    assert config.runtime.cancel_poll_seconds == 2
    assert config.interactive.default_mode == "ask"
    assert config.interactive.confirm_task_start is True
    assert config.interactive.editor == "$EDITOR"
    assert config.interactive.show_resolution is True

    assert config.host_tools == []
    assert config.compat.v1_marker == "v1"


def test_spec_shaped_limits_block_is_accepted() -> None:
    limits = {
        "max_tasks": 12,
        "max_attempts_per_task": 3,
        "max_edit_rounds_per_task": 8,
        "max_tool_rounds_per_task": 40,
        "max_llm_calls_per_task": 48,
        "deadline_minutes": 90,
        "max_tokens_per_task": 120_000,
        "max_diff_lines": 600,
    }

    config = CodingConfig.model_validate(coding(limits=limits))

    assert config.limits.model_dump() == limits


def test_disabled_config_does_not_require_roles() -> None:
    config = CodingConfig.model_validate({"enabled": False})

    assert config.enabled is False
    assert config.roles is None


def test_enabled_config_requires_all_three_roles() -> None:
    with pytest.raises(ValidationError, match="coding.roles is required"):
        CodingConfig.model_validate({"enabled": True})


def test_unknown_key_names_the_key_and_the_accepted_shape() -> None:
    with pytest.raises(ValidationError) as caught:
        CodingConfig.model_validate(coding(bogus="value"))

    message = str(caught.value)
    assert "'bogus'" in message
    assert "accepted keys:" in message
    assert "sandbox" in message


@pytest.mark.parametrize("key", ["decisions"])
def test_v1_only_blocks_are_rejected(key: str) -> None:
    with pytest.raises(ValidationError) as caught:
        CodingConfig.model_validate(coding(**{key: {}}))

    assert key in str(caught.value)


def test_memory_promotion_block_is_accepted_and_strict() -> None:
    config = CodingConfig.model_validate(
        coding(memory={"promotion": {"enabled": True, "scope_ceiling": "tenant", "expiry_days": 30}})
    )

    assert config.memory is not None
    assert config.memory.promotion.enabled is True
    assert config.memory.promotion.expiry_days == 30

    with pytest.raises(ValidationError, match="unknown key"):
        CodingConfig.model_validate(coding(memory={"promotion": {"bogus": True}}))


def test_compat_validates_and_carries_a_v1_marker() -> None:
    config = CodingConfig.model_validate(
        coding(
            compat={
                "read_agents_md": True,
                "read_skill_md": True,
                "agents_md_max_bytes": 1024,
                "skill_body_max_bytes": 2048,
                "skill_paths": ["skills"],
                "allow_skill_workspace_management": True,
            }
        )
    )

    assert config.compat.read_agents_md is True
    assert config.compat.skill_paths == ["skills"]
    assert config.compat.v1_marker == "v1"
    described = config.compat.describe()
    assert described["v1_marker"] == "v1"
    assert described["agents_md_max_bytes"] == 1024


def test_events_block_is_additive_strict_and_bounded() -> None:
    config = CodingConfig.model_validate(coding(events={"retention_events": 40, "heartbeat_seconds": 2.5}))

    assert config.events.retention_events == 40
    assert config.events.heartbeat_seconds == 2.5

    for invalid in (
        {"retention_events": 0},
        {"retention_events": 100_001},
        {"retention_events": 1.5},
        {"heartbeat_seconds": 0},
        {"heartbeat_seconds": -1},
        {"heartbeat_seconds": float("inf")},
        {"heartbeat_seconds": float("nan")},
        {"bogus": True},
    ):
        with pytest.raises(ValidationError):
            CodingConfig.model_validate(coding(events=invalid))


def test_limits_must_be_positive() -> None:
    with pytest.raises(ValidationError, match="greater than 0"):
        CodingConfig.model_validate(coding(limits={"max_tasks": 0}))


def test_context_shares_must_sum_to_one() -> None:
    with pytest.raises(ValidationError, match="sum to 1.0"):
        CodingConfig.model_validate(coding(context={"shares": {"symbols": 0.5}}))


def test_context_share_values_are_fractions() -> None:
    with pytest.raises(ValidationError, match="between 0 and 1"):
        ContextSharesConfig(instructions=1.5)


@pytest.mark.parametrize("key", ["prior_attempts", "prompt"])
def test_context_share_keys_are_strict(key: str) -> None:
    with pytest.raises(ValidationError, match="unknown key"):
        CodingConfig.model_validate(coding(context={"shares": {key: 0.1}}))


def test_spec_shaped_context_shares_block_is_accepted() -> None:
    shares = {
        "instructions": 0.05,
        "task": 0.10,
        "repo_map": 0.15,
        "symbols": 0.45,
        "attempts": 0.15,
        "tool_output": 0.10,
    }

    config = CodingConfig.model_validate(coding(context={"total_tokens": 120_000, "shares": shares}))

    assert config.context.shares.model_dump() == shares


def test_sandbox_allowlist_is_exec_form() -> None:
    with pytest.raises(ValidationError, match="non-empty argv list"):
        CodingConfig.model_validate(coding(sandbox={"allowlist": [[]]}))
    with pytest.raises(ValidationError, match="blank arguments"):
        CodingConfig.model_validate(coding(sandbox={"allowlist": [["python", " "]]}))


def test_sandbox_values_are_restricted() -> None:
    with pytest.raises(ValidationError, match="sandbox.memory"):
        CodingConfig.model_validate(coding(sandbox={"memory": "lots"}))
    with pytest.raises(ValidationError):
        CodingConfig.model_validate(coding(sandbox={"network": "host"}))
    with pytest.raises(ValidationError):
        CodingConfig.model_validate(coding(sandbox={"backend": "podman"}))


def test_quota_accepts_a_model_keyed_matrix() -> None:
    config = CodingConfig.model_validate(coding(quota=QUOTA))

    assert set(config.quota.models) == {"planner-model", "shared-model", "fallback-model", "verifier-model"}
    assert config.quota.models["shared-model"].role == "bulk"
    assert config.quota.models["shared-model"].limits == {"5h": 2_000}


def test_quota_limits_use_declared_windows() -> None:
    with pytest.raises(ValidationError, match="unknown window"):
        CodingConfig.model_validate(coding(quota={"models": {"some-model": {"role": "bulk", "limits": {"day": 10}}}}))


def test_quota_limits_are_positive() -> None:
    with pytest.raises(ValidationError, match="must be positive"):
        CodingConfig.model_validate(coding(quota={"models": {"some-model": {"role": "bulk", "limits": {"5h": 0}}}}))


@pytest.mark.parametrize("role", ["bulk", "complex", "review", "escalation"])
def test_quota_role_is_declared(role: str) -> None:
    config = CodingConfig.model_validate(coding(quota={"models": {"some-model": {"role": role, "limits": {"5h": 10}}}}))

    assert config.quota.models["some-model"].role == role


def test_quota_role_is_required_and_restricted() -> None:
    with pytest.raises(ValidationError):
        CodingConfig.model_validate(coding(quota={"models": {"some-model": {"limits": {"5h": 10}}}}))
    with pytest.raises(ValidationError):
        CodingConfig.model_validate(coding(quota={"models": {"some-model": {"role": "unknown", "limits": {"5h": 10}}}}))


def test_host_tools_are_empty_unless_declared_and_strict() -> None:
    assert CodingConfig.model_validate(coding()).host_tools == []

    good = {
        "name": "make",
        "argv_prefix": ["make"],
        "executable_sha256": "A" * 64,
        "cwd": "repository",
        "timeout_seconds": 60,
        "env_allowlist": ["PATH"],
        "requires_approval": True,
    }
    config = CodingConfig.model_validate(coding(host_tools=[good]))
    assert config.host_tools[0].executable_sha256 == "a" * 64
    assert config.host_tools[0].requires_approval is True

    with pytest.raises(ValidationError, match="SHA-256"):
        CodingConfig.model_validate(coding(host_tools=[{**good, "executable_sha256": "nope"}]))
    with pytest.raises(ValidationError, match="must be unique"):
        CodingConfig.model_validate(coding(host_tools=[good, good]))
    with pytest.raises(ValidationError, match="argv_prefix"):
        CodingConfig.model_validate(coding(host_tools=[{**good, "argv_prefix": []}]))


def test_role_agent_must_not_be_blank() -> None:
    roles = {**ROLES, "planner": {"agent": "   "}}
    with pytest.raises(ValidationError, match="must name an agent"):
        CodingConfig.model_validate({"roles": roles})


def test_target_globs_are_repository_relative() -> None:
    with pytest.raises(ValidationError, match="repository-relative"):
        CodingConfig.model_validate(coding(target={"include": ["/etc/passwd"]}))
    with pytest.raises(ValidationError, match="escape the repository"):
        CodingConfig.model_validate(coding(target={"exclude": ["../secrets/**"]}))


def test_loader_resolves_relative_paths_against_the_config_file(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    config_path = write_yaml(
        repo / ".orchid-coding.yaml",
        {
            "agents": AGENTS,
            "coding": coding(
                workspace={"repository": "."},
                store={"path": "./state/coding.db"},
            ),
        },
    )

    loaded = load_coding_config(config_path, home=home)

    assert loaded.config.workspace.repository == repo.resolve()
    assert loaded.config.store.path == (repo / "state" / "coding.db").resolve()
    assert loaded.config.workspace.worktree_root == (home / ".orchid/coding/worktrees").resolve()
    assert loaded.source_path == config_path.resolve()
    assert loaded.layers[0].name == "file"
    assert loaded.layers[0].applied is True
    assert loaded.layers[1].applied is True


def test_loader_expands_user_home_in_paths(tmp_path: Path) -> None:
    home = tmp_path / "home"
    config_path = write_yaml(
        tmp_path / "coding.yaml",
        {"coding": coding(store={"path": "~/coding.db"})},
    )

    loaded = load_coding_config(config_path, home=home, agent_names=AGENT_NAMES)

    assert loaded.config.store.path == home / "coding.db"


def test_loader_rejects_an_unknown_key_with_the_accepted_shape(tmp_path: Path) -> None:
    config_path = write_yaml(
        tmp_path / "coding.yaml",
        {"coding": coding(bogus=True)},
    )

    with pytest.raises(CodingConfigError) as caught:
        load_coding_config(config_path)

    assert caught.value.code == "config_invalid"
    assert "'bogus'" in str(caught.value)
    assert "accepted keys:" in str(caught.value)


def test_loader_rejects_non_string_yaml_keys_with_a_config_error(tmp_path: Path) -> None:
    config_path = write_yaml(tmp_path / "coding.yaml", {"coding": {1: "value"}})

    with pytest.raises(CodingConfigError) as caught:
        load_coding_config(config_path)

    assert caught.value.code == "config_invalid"
    assert "1" in str(caught.value)
    assert "accepted keys:" in str(caught.value)


def test_loader_rejects_a_document_without_a_coding_block(tmp_path: Path) -> None:
    config_path = write_yaml(tmp_path / "coding.yaml", {"agents": {}})

    with pytest.raises(CodingConfigError, match="no 'coding:' block"):
        load_coding_config(config_path)


def test_loader_rejects_a_non_mapping_coding_block(tmp_path: Path) -> None:
    config_path = write_yaml(tmp_path / "coding.yaml", {"coding": []})

    with pytest.raises(CodingConfigError, match="must be a mapping"):
        load_coding_config(config_path)


def test_loader_rejects_malformed_yaml(tmp_path: Path) -> None:
    config_path = tmp_path / "coding.yaml"
    config_path.write_text("coding: [unclosed\n", encoding="utf-8")

    with pytest.raises(CodingConfigError, match="invalid YAML"):
        load_coding_config(config_path)


def test_loader_reports_a_missing_file(tmp_path: Path) -> None:
    with pytest.raises(CodingConfigError, match="not found"):
        load_coding_config(tmp_path / "absent.yaml")


FULL_AGENTS = {
    name: {"description": f"{name} description", "prompt": f"{name} prompt", **config}
    for name, config in AGENTS.items()
}


def _decisions_document(decisions: object, *, decision_models: object | None = None) -> dict[str, object]:
    document: dict[str, object] = {"agents": FULL_AGENTS, "coding": coding(), "decisions": decisions}
    if decision_models is not None:
        document["decision_models"] = decision_models
    return document


def test_loader_accepts_registered_decision_points_with_stub_provider(tmp_path: Path) -> None:
    from orchid_ai.config import OrchidAgentsConfig

    document = _decisions_document(
        {
            "points": {
                "council_invocation": {"model": "decision_stub", "confidence_threshold": 0.8},
                "diff_risk": {"model": "decision_stub"},
            }
        },
        decision_models={
            "decision_stub": {
                "protocol": "stub",
                "stub": {"answers": {"diff_risk": {"choice": "medium"}}},
            }
        },
    )
    config_path = write_yaml(tmp_path / "coding.yaml", document)

    loaded = load_coding_config(config_path, validate_targets=False)

    assert loaded.merged_document["decisions"] == document["decisions"]
    parsed = OrchidAgentsConfig.model_validate(loaded.merged_document)
    assert parsed.decisions.resolve("council_invocation").model == "decision_stub"
    assert parsed.decisions.resolve("council_invocation").confidence_threshold == 0.8
    assert parsed.decisions.resolve("diff_risk").model == "decision_stub"


def test_loader_accepts_registered_decision_point_with_llm_provider(tmp_path: Path) -> None:
    document = _decisions_document(
        {"points": {"diff_risk": {"model": "decision_llm"}}},
        decision_models={"decision_llm": {"protocol": "llm", "model": "gpt-4o-mini"}},
    )
    config_path = write_yaml(tmp_path / "coding.yaml", document)

    loaded = load_coding_config(config_path, validate_targets=False)

    assert loaded.merged_document["decision_models"]["decision_llm"]["protocol"] == "llm"


@pytest.mark.parametrize(
    ("decisions", "expected"),
    [
        ({"points": {"unknown_point": {"model": "decision_stub"}}}, "unknown decision point"),
        ({"points": {"diff_risk": {"model": "missing_provider"}}}, "unknown decision provider"),
        (
            {"points": {"diff_risk": {"model": "decision_stub", "options": {"threshold": 1}}}},
            "does not accept options",
        ),
        (
            {"points": {"council_invocation": {"model": "decision_stub", "options": {"mode": "always"}}}},
            "does not accept options",
        ),
        ({"points": {"council_invocation": {}}}, "no provider is selected"),
        ({"points": {"diff_risk": {"model": "decision_stub", "mode": "filter"}}}, "only valid for rag"),
    ],
)
def test_loader_rejects_invalid_decisions_configuration(tmp_path: Path, decisions: object, expected: str) -> None:
    document = _decisions_document(
        decisions,
        decision_models={"decision_stub": {"protocol": "stub"}},
    )
    config_path = write_yaml(tmp_path / "coding.yaml", document)

    with pytest.raises(CodingConfigError) as caught:
        load_coding_config(config_path, validate_targets=False)

    assert caught.value.code == "config_invalid"
    assert "decisions" in str(caught.value)
    assert expected in str(caught.value)


def test_loader_accepts_decision_models_only_without_decisions_block(tmp_path: Path) -> None:
    config_path = write_yaml(
        tmp_path / "coding.yaml",
        {"coding": coding(), "decision_models": {"decision_stub": {"protocol": "stub"}}},
    )
    loaded = load_coding_config(config_path, agent_names=AGENT_NAMES, validate_targets=False)
    assert loaded.merged_document["decision_models"]["decision_stub"]["protocol"] == "stub"


@pytest.mark.parametrize(
    ("decision_models", "expected"),
    [
        ({"bad": {"protocol": "llm"}}, "requires a chat model"),
        ({"bad": {"protocol": "stub", "nope": 1}}, "Extra inputs are not permitted"),
        ({"bad": {"protocol": "state-questions", "model": "m", "base_url": "http://insecure"}}, "https"),
    ],
)
def test_loader_rejects_invalid_decision_models_without_decisions_block(
    tmp_path: Path, decision_models: object, expected: str
) -> None:
    config_path = write_yaml(
        tmp_path / "coding.yaml",
        {"coding": {"enabled": False}, "decision_models": decision_models},
    )
    with pytest.raises(CodingConfigError) as caught:
        load_coding_config(config_path, validate_targets=False)
    assert caught.value.code == "config_invalid"
    assert expected in str(caught.value)


def test_loader_rejects_a_non_mapping_decisions_block(tmp_path: Path) -> None:
    document = _decisions_document(["not", "a", "mapping"])
    config_path = write_yaml(tmp_path / "coding.yaml", document)

    with pytest.raises(CodingConfigError) as caught:
        load_coding_config(config_path, validate_targets=False)

    assert caught.value.code == "config_invalid"
    assert "decisions" in str(caught.value)


def test_loader_requires_agents_when_agent_names_are_not_supplied(tmp_path: Path) -> None:
    config_path = write_yaml(tmp_path / "coding.yaml", {"coding": coding()})

    with pytest.raises(CodingConfigError) as caught:
        load_coding_config(config_path)

    message = str(caught.value)
    assert "coding.roles.planner.agent" in message
    assert "planner_agent" in message
    assert "known agents: none" in message


def test_loader_rejects_an_empty_agents_section(tmp_path: Path) -> None:
    config_path = write_yaml(tmp_path / "coding.yaml", {"agents": {}, "coding": coding()})

    with pytest.raises(CodingConfigError) as caught:
        load_coding_config(config_path, validate_targets=False)

    assert "coding.roles.planner.agent" in str(caught.value)
    assert "planner_agent" in str(caught.value)


def test_loader_validates_role_agents_against_the_agents_section(tmp_path: Path) -> None:
    config_path = write_yaml(
        tmp_path / "coding.yaml",
        {
            "agents": {"planner_agent": {}, "implementer_agent": {}},
            "coding": coding(),
        },
    )

    with pytest.raises(CodingConfigError) as caught:
        load_coding_config(config_path)

    message = str(caught.value)
    assert "coding.roles.verifier.agent" in message
    assert "verifier_agent" in message
    assert "known agents:" in message


def test_loader_accepts_an_agent_names_override(tmp_path: Path) -> None:
    config_path = write_yaml(tmp_path / "coding.yaml", {"coding": coding()})

    loaded = load_coding_config(config_path, agent_names=AGENT_NAMES)

    assert loaded.config.roles is not None


def test_loader_merges_repository_over_user_config(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    write_yaml(
        home / ".orchid/coding/agents.yaml",
        {
            "agents": AGENTS,
            "coding": coding(target={"include": ["user/**"]}, sandbox={"network": "none"}),
        },
    )
    repo_config = write_yaml(
        repo / ".orchid-coding.yaml",
        {"coding": {"target": {"include": ["repo/**"]}, "sandbox": {"network": "bridge"}}},
    )

    loaded = load_coding_config(repository=repo, home=home, validate_targets=False)

    assert loaded.config.target.include == ["repo/**"]
    assert loaded.config.sandbox.network == "bridge"
    assert loaded.config.roles is not None
    assert loaded.source_path == repo_config.resolve()
    assert [layer.name for layer in loaded.layers] == ["repository", "repository", "user", "user", "defaults"]
    assert loaded.layers[0].applied is True
    assert loaded.layers[2].applied is True
    assert loaded.layers[4].applied is True


def test_loader_resolves_a_user_layer_path_before_merging(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    write_yaml(repo / ".orchid-coding.yaml", {"agents": AGENTS})
    user_config = write_yaml(
        home / ".orchid/coding/agents.yaml",
        {"coding": coding(store={"path": "./state/coding.db"})},
    )

    loaded = load_coding_config(repository=repo, home=home)

    assert loaded.source_path == user_config.resolve()
    assert loaded.config.store.path == (home / ".orchid/coding/state/coding.db").resolve()
    assert loaded.layers[0].applied is False
    assert loaded.layers[2].applied is True
    assert loaded.layers[4].applied is True


def test_repository_override_applies_with_an_explicit_path(tmp_path: Path) -> None:
    config_path = write_yaml(
        tmp_path / "config" / "coding.yaml",
        {"agents": AGENTS, "coding": coding(workspace={"repository": "."})},
    )
    target = tmp_path / "target"
    target.mkdir()
    (target / "app.py").write_text("print('ok')\n", encoding="utf-8")

    loaded = load_coding_config(config_path, repository=target)

    assert loaded.config.workspace.repository == target.resolve()


def test_target_include_must_be_a_regular_file(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "app.py").write_text("print('ok')\n", encoding="utf-8")
    config_path = write_yaml(
        repo / ".orchid-coding.yaml",
        {"agents": AGENTS, "coding": coding(target={"include": ["docs/guide.md"]})},
    )

    with pytest.raises(CodingConfigError) as caught:
        load_coding_config(config_path)

    assert caught.value.code == "config_invalid"
    assert "docs/guide.md" in str(caught.value)
    assert "is not a regular file" in str(caught.value)


def test_literal_target_directory_is_rejected(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "app.py").write_text("print('ok')\n", encoding="utf-8")
    config_path = write_yaml(
        repo / ".orchid-coding.yaml",
        {"agents": AGENTS, "coding": coding(target={"include": ["src"]})},
    )

    with pytest.raises(CodingConfigError) as caught:
        load_coding_config(config_path)

    assert "'src'" in str(caught.value)
    assert "is not a regular file" in str(caught.value)


def test_literal_target_directory_with_trailing_slash_is_rejected(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "app.py").write_text("print('ok')\n", encoding="utf-8")
    config_path = write_yaml(
        repo / ".orchid-coding.yaml",
        {"agents": AGENTS, "coding": coding(target={"include": ["src/"]})},
    )

    with pytest.raises(CodingConfigError) as caught:
        load_coding_config(config_path)

    assert "'src/'" in str(caught.value)
    assert "is not a regular file" in str(caught.value)


def test_literal_target_symlink_to_directory_is_rejected(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "app.py").write_text("print('ok')\n", encoding="utf-8")
    link = repo / "src-link"
    try:
        link.symlink_to(repo / "src", target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"symlinks are unavailable: {exc}")
    config_path = write_yaml(
        repo / ".orchid-coding.yaml",
        {"agents": AGENTS, "coding": coding(target={"include": ["src-link"]})},
    )

    with pytest.raises(CodingConfigError) as caught:
        load_coding_config(config_path)

    assert "'src-link'" in str(caught.value)
    assert "is not a regular file" in str(caught.value)


def test_literal_target_real_file_is_accepted(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "app.py").write_text("print('ok')\n", encoding="utf-8")
    config_path = write_yaml(
        repo / ".orchid-coding.yaml",
        {"agents": AGENTS, "coding": coding(target={"include": ["src/app.py"]})},
    )

    loaded = load_coding_config(config_path)

    assert loaded.config.target.include == ["src/app.py"]
    assert loaded.warnings == ()


def test_malformed_include_is_rejected_in_the_schema() -> None:
    with pytest.raises(ValidationError, match="not a valid glob"):
        CodingConfig.model_validate(coding(target={"include": ["[abc"]}))


def test_malformed_exclude_is_rejected_in_the_schema() -> None:
    with pytest.raises(ValidationError, match="not a valid glob"):
        CodingConfig.model_validate(coding(target={"exclude": ["[abc"]}))


def test_malformed_exclude_is_rejected_even_when_disabled(tmp_path: Path) -> None:
    config_path = write_yaml(
        tmp_path / "coding.yaml",
        {"coding": {"enabled": False, "target": {"exclude": ["[abc"]}}},
    )

    with pytest.raises(CodingConfigError) as caught:
        load_coding_config(config_path, validate_targets=False)

    assert caught.value.code == "config_invalid"
    assert "[abc" in str(caught.value)
    assert "not a valid glob" in str(caught.value)


def test_target_include_matching_a_file_is_accepted(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "app.py").write_text("print('ok')\n", encoding="utf-8")
    config_path = write_yaml(
        repo / ".orchid-coding.yaml",
        {"agents": AGENTS, "coding": coding(target={"include": ["src/**/*.py"]})},
    )

    loaded = load_coding_config(config_path)

    assert loaded.config.target.include == ["src/**/*.py"]
    assert loaded.warnings == ()


def test_target_include_root_file_literal_is_accepted(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "README.md").write_text("# repo\n", encoding="utf-8")
    config_path = write_yaml(
        repo / ".orchid-coding.yaml",
        {"agents": AGENTS, "coding": coding(target={"include": ["README.md"]})},
    )

    loaded = load_coding_config(config_path)

    assert loaded.config.target.include == ["README.md"]
    assert loaded.warnings == ()


def test_target_include_future_glob_is_a_warning(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "README.md").write_text("# repo\n", encoding="utf-8")
    config_path = write_yaml(
        repo / ".orchid-coding.yaml",
        {"agents": AGENTS, "coding": coding(target={"include": ["src/**/*.py"]})},
    )

    loaded = load_coding_config(config_path)

    assert len(loaded.warnings) == 1
    assert "src/**/*.py" in loaded.warnings[0]
    assert "currently matches no file" in loaded.warnings[0]
    assert "warnings:" in loaded.render_resolution()
    assert "src/**/*.py" in loaded.render_resolution()


def test_empty_repository_accepts_the_recursive_default_with_a_warning(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    config_path = write_yaml(
        tmp_path / "config" / "coding.yaml",
        {
            "agents": AGENTS,
            "coding": coding(workspace={"repository": "../repo"}, target={"include": ["**/*"]}),
        },
    )

    loaded = load_coding_config(config_path)

    assert loaded.config.workspace.repository == repo.resolve()
    assert len(loaded.warnings) == 1
    assert "**/*" in loaded.warnings[0]


def test_target_include_malformed_glob_is_rejected(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "README.md").write_text("# repo\n", encoding="utf-8")
    config_path = write_yaml(
        repo / ".orchid-coding.yaml",
        {"agents": AGENTS, "coding": coding(target={"include": ["[abc"]})},
    )

    with pytest.raises(CodingConfigError) as caught:
        load_coding_config(config_path)

    assert caught.value.code == "config_invalid"
    assert "[abc" in str(caught.value)
    assert "not a valid glob" in str(caught.value)


def test_glob_matcher_handles_one_level_and_recursive_wildcards() -> None:
    assert matches("a.py", "*.py") is True
    assert matches("src/a.py", "*.py") is False
    assert matches("a.py", "**/*.py") is True
    assert matches("src/a.py", "**/*.py") is True
    assert matches("src/a/b.py", "src/**/*.py") is True
    assert matches("src/a.py", "src/**/*.py") is True
    assert matches("src/a.txt", "src/**/*.py") is False
    assert matches("a1.py", "a[0-9].py") is True
    assert matches("ab.py", "a[0-9].py") is False
    assert matches("ab.py", "a?.py") is True
    assert matches("a/b.py", "a?.py") is False
    assert has_glob_magic("src/**/*.py") is True
    assert has_glob_magic("src/app.py") is False


def test_glob_matcher_rejects_malformed_syntax() -> None:
    with pytest.raises(GlobPatternError, match="unterminated character class"):
        compile_pattern("[abc")
    with pytest.raises(GlobPatternError, match="must not be empty"):
        compile_pattern("")


def test_validate_targets_false_is_an_explicit_test_seam(tmp_path: Path) -> None:
    config_path = write_yaml(
        tmp_path / "coding.yaml",
        {"agents": AGENTS, "coding": coding(target={"include": ["docs/**/*.md"]})},
    )

    loaded = load_coding_config(config_path, validate_targets=False)

    assert loaded.config.target.include == ["docs/**/*.md"]
    assert loaded.warnings == ()


def test_disabled_config_skips_role_quota_and_target_semantics(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    config_path = write_yaml(
        repo / ".orchid-coding.yaml",
        {
            "coding": {
                "enabled": False,
                "roles": {
                    "planner": {"agent": "stale-planner"},
                    "implementer": {"agent": "stale-implementer"},
                    "verifier": {"agent": "stale-verifier"},
                },
                "quota": {"models": {"not-used-model": {"role": "bulk", "limits": {"5h": 100}}}},
                "target": {"include": ["missing/**/*.py"]},
            }
        },
    )

    loaded = load_coding_config(config_path)

    assert loaded.config.enabled is False
    assert loaded.config.roles is not None
    assert loaded.config.roles.planner.agent == "stale-planner"
    assert loaded.warnings == ()


def test_disabled_config_still_validates_structure(tmp_path: Path) -> None:
    config_path = write_yaml(
        tmp_path / "coding.yaml",
        {"coding": {"enabled": False, "bogus": True}},
    )

    with pytest.raises(CodingConfigError) as caught:
        load_coding_config(config_path)

    assert "'bogus'" in str(caught.value)
    assert "accepted keys:" in str(caught.value)


def test_loader_prints_the_resolution_with_effective_values(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "app.py").write_text("print('ok')\n", encoding="utf-8")
    host_tool = {
        "name": "make",
        "argv_prefix": ["make"],
        "executable_sha256": "b" * 64,
        "cwd": "repository",
        "timeout_seconds": 60,
        "env_allowlist": [],
        "requires_approval": True,
    }
    config_path = write_yaml(
        repo / ".orchid-coding.yaml",
        {
            "agents": AGENTS,
            "coding": coding(
                target={"include": ["src/**/*.py"]},
                quota=QUOTA,
                host_tools=[host_tool],
            ),
        },
    )

    loaded = load_coding_config(repository=repo, home=home)
    rendered = loaded.render_resolution()

    assert loaded.source_path == config_path.resolve()
    assert loaded.warnings == ()
    assert "repository:" in rendered
    assert "user:" in rendered
    assert "defaults: built-in defaults (applied for omitted keys)" in rendered
    assert f"workspace.repository: {repo.resolve()}" in rendered
    assert f"store.path: {(home / '.orchid/coding/coding.db').resolve()}" in rendered
    assert "sandbox.network: none" in rendered
    assert "target.include: ['src/**/*.py']" in rendered
    assert "limits: max_tasks=12" in rendered
    assert "max_diff_lines=600" in rendered
    assert "quota.models: fallback-model (escalation), planner-model (complex)" in rendered
    assert "host_tools: make (sha256 pinned: bbbbbbbbbbbb)" in rendered
    assert "compat.read_agents_md: False (v1, active)" in rendered
    assert "compat.agents_md_max_bytes: 32768 (v1, active)" in rendered
    assert "compat.read_skill_md: False (v1, active)" in rendered
    assert "compat.skill_body_max_bytes: 65536 (v1, active)" in rendered
    assert "compat.skill_paths: [] (v1, active)" in rendered
    assert "compat.allow_skill_workspace_management: False (v1, active)" in rendered


def test_loader_quota_requires_every_role_primary_model(tmp_path: Path) -> None:
    agents = {**AGENTS, "planner_agent": {"llm": {"model": "unlisted-model"}}}
    config_path = write_yaml(
        tmp_path / "coding.yaml",
        {"agents": agents, "coding": coding(quota=QUOTA)},
    )

    with pytest.raises(CodingConfigError) as caught:
        load_coding_config(config_path)

    message = str(caught.value)
    assert "coding.quota.models" in message
    assert "unlisted-model" in message
    assert "coding.roles.planner.agent 'planner_agent'" in message


def test_loader_quota_requires_every_role_fallback_model(tmp_path: Path) -> None:
    agents = {
        **AGENTS,
        "implementer_agent": {"llm": {"model": "shared-model", "fallback_model": "unlisted-fallback"}},
    }
    config_path = write_yaml(
        tmp_path / "coding.yaml",
        {"agents": agents, "coding": coding(quota=QUOTA)},
    )

    with pytest.raises(CodingConfigError) as caught:
        load_coding_config(config_path)

    message = str(caught.value)
    assert "unlisted-fallback" in message
    assert "coding.roles.implementer.agent 'implementer_agent'" in message


def test_loader_quota_accepts_shared_models(tmp_path: Path) -> None:
    config_path = write_yaml(
        tmp_path / "coding.yaml",
        {"agents": AGENTS, "coding": coding(quota=QUOTA)},
    )

    loaded = load_coding_config(config_path)

    assert set(loaded.config.quota.models) == {"planner-model", "shared-model", "fallback-model", "verifier-model"}


def test_loader_quota_requires_agents_to_resolve_models(tmp_path: Path) -> None:
    config_path = write_yaml(tmp_path / "coding.yaml", {"coding": coding(quota=QUOTA)})

    with pytest.raises(CodingConfigError) as caught:
        load_coding_config(config_path, agent_names=AGENT_NAMES)

    assert "requires an agents: section" in str(caught.value)


def test_loader_does_not_implicitly_use_the_framework_default_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ORCHID_CODING_MODEL", raising=False)
    default_model = OrchidLLMConfig().model
    agents = {name: {} for name in AGENT_NAMES}
    quota = {"models": {default_model: {"role": "complex", "limits": {"5h": 100}}}}
    config_path = write_yaml(
        tmp_path / "coding.yaml",
        {"agents": agents, "coding": coding(quota=quota)},
    )

    loaded = load_coding_config(config_path)

    assert default_model in loaded.config.quota.models
    assert loaded.missing_models == ("planner", "implementer", "verifier")
    assert default_model not in loaded.resolved_models.values()


def test_loader_uses_preset_and_reports_missing_models_when_no_files_exist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ORCHID_CODING_MODEL", raising=False)
    repo = tmp_path / "empty-repo"
    home = tmp_path / "empty-home"
    repo.mkdir()
    home.mkdir()

    loaded = load_coding_config(repository=repo, home=home)

    assert loaded.source_path is None
    assert loaded.config.roles is not None
    assert loaded.config.workspace.repository == repo.resolve()
    assert loaded.missing_models == ("planner", "implementer", "verifier")
    assert loaded.resolved_models == {}


def test_cache_block_defaults_and_validation() -> None:
    config = CodingConfig.model_validate(coding())
    assert config.cache.max_entries == 50_000

    configured = CodingConfig.model_validate(coding(cache={"max_entries": 10}))
    assert configured.cache.max_entries == 10

    for bad in ({"max_entries": 0}, {"max_entries": -1}, {"max_entries": "many"}, {"bogus": 1}):
        with pytest.raises(ValidationError):
            CodingConfig.model_validate(coding(cache=bad))
