"""Built-in preset, layered merge and fail-closed model resolution tests."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

import orchid_coding.facade as facade_module
from orchid_coding.config import CodingConfigError, load_coding_config
from orchid_coding.config.preset import (
    BUILTIN_AGENT_NAMES,
    PRESET_VERSION,
    preset_document,
)
from orchid_coding.facade import CodingFacadeError, OrchidCodingAgent
from orchid_coding.store import OrchidSQLiteCodingStore


def write_yaml(path: Path, document: dict[str, object]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    return path


def test_preset_is_versioned_role_templates_without_models() -> None:
    assert PRESET_VERSION == "v2"
    document = preset_document()

    assert set(document["agents"]) == set(BUILTIN_AGENT_NAMES)
    assert set(document["coding"]["roles"]) == set(BUILTIN_AGENT_NAMES)
    for name, agent in document["agents"].items():
        assert agent["prompt"].strip()
        assert "llm" not in agent
        assert document["coding"]["roles"][name]["agent"] == name
    assert "reviewer" not in document["coding"]["roles"]
    assert document is not preset_document()


def test_zero_config_load_uses_preset_and_explicit_env_model(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    repo.mkdir()
    home.mkdir()
    monkeypatch.setenv("ORCHID_CODING_MODEL", "ollama_chat/qwen2.5-coder:7b")

    loaded = load_coding_config(repository=repo, home=home)

    assert loaded.source_path is None
    assert loaded.config.roles is not None
    assert loaded.config.roles.planner.agent == "planner"
    assert loaded.config.roles.implementer.agent == "implementer"
    assert loaded.config.roles.verifier.agent == "verifier"
    assert loaded.config.workspace.repository == repo.resolve()
    assert loaded.resolved_models == {
        "planner": "ollama_chat/qwen2.5-coder:7b",
        "implementer": "ollama_chat/qwen2.5-coder:7b",
        "verifier": "ollama_chat/qwen2.5-coder:7b",
    }
    assert loaded.missing_models == ()
    agents = loaded.merged_document["agents"]
    assert set(agents) == set(BUILTIN_AGENT_NAMES)
    assert agents["planner"]["llm"]["model"] == "ollama_chat/qwen2.5-coder:7b"
    assert "missing models" not in loaded.render_resolution()
    assert "models: implementer=ollama_chat/qwen2.5-coder:7b" in loaded.render_resolution()


def test_zero_config_without_model_reports_missing_and_facade_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    repo.mkdir()
    home.mkdir()
    monkeypatch.delenv("ORCHID_CODING_MODEL", raising=False)
    monkeypatch.setattr(facade_module, "build_chat_model", _unexpected_model_call)
    monkeypatch.setattr(facade_module, "WorkspaceGit", _unexpected_worktree)

    loaded = load_coding_config(repository=repo, home=home)

    assert loaded.missing_models == ("planner", "implementer", "verifier")
    assert loaded.resolved_models == {}
    assert "missing models: planner, implementer, verifier" in loaded.render_resolution()
    with pytest.raises(CodingFacadeError) as caught:
        OrchidCodingAgent.from_config_path(
            None,
            repository=repo,
            home=home,
            store=OrchidSQLiteCodingStore(tmp_path / "coding.db"),
        )
    assert caught.value.code == "model_not_configured"
    assert caught.value.exit_code == 2
    assert "planner" in str(caught.value)
    assert "ORCHID_CODING_MODEL" in str(caught.value)


@pytest.mark.asyncio
async def test_facade_resolves_zero_config_env_model_without_a_provider_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    repo.mkdir()
    home.mkdir()
    monkeypatch.setenv("ORCHID_CODING_MODEL", "ollama_chat/qwen2.5-coder:7b")
    monkeypatch.setattr(facade_module, "build_chat_model", _unexpected_model_call)

    facade = OrchidCodingAgent.from_config_path(
        None,
        repository=repo,
        home=home,
        store=OrchidSQLiteCodingStore(tmp_path / "coding.db"),
    )

    try:
        assert facade.roles.planner.model == "ollama_chat/qwen2.5-coder:7b"
        assert facade.roles.implementer.model == "ollama_chat/qwen2.5-coder:7b"
        assert facade.roles.verifier.model == "ollama_chat/qwen2.5-coder:7b"
        assert facade.config.workspace.repository == repo.resolve()
    finally:
        await facade.close()


def test_repository_overrides_user_per_key_over_preset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    repo.mkdir()
    monkeypatch.setenv("ORCHID_CODING_MODEL", "env/model")
    write_yaml(
        home / ".orchid/coding/agents.yaml",
        {
            "agents": {
                "planner": {"prompt": "User planner prompt", "llm": {"model": "user/planner"}},
                "implementer": {"llm": {"model": "user/implementer"}},
            }
        },
    )
    write_yaml(
        repo / ".orchid-coding.yaml",
        {
            "agents": {
                "implementer": {"llm": {"model": "repo/implementer"}},
            },
            "coding": {"interactive": {"editor": "repo-editor"}},
        },
    )

    loaded = load_coding_config(repository=repo, home=home)

    assert loaded.config.interactive.editor == "repo-editor"
    assert loaded.resolved_models == {
        "planner": "user/planner",
        "implementer": "repo/implementer",
        "verifier": "env/model",
    }
    agents = loaded.merged_document["agents"]
    assert agents["planner"]["prompt"] == "User planner prompt"
    assert agents["implementer"]["prompt"].strip()
    assert agents["implementer"]["llm"]["model"] == "repo/implementer"
    assert agents["verifier"]["prompt"].strip()
    assert agents["verifier"]["llm"]["model"] == "env/model"


def test_explicit_config_wins_over_env_and_ignores_repository_or_user_layers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    repo.mkdir()
    monkeypatch.setenv("ORCHID_CODING_MODEL", "env/model")
    write_yaml(
        repo / ".orchid-coding.yaml",
        {"agents": {"implementer": {"llm": {"model": "repo/model"}}}, "coding": {}},
    )
    write_yaml(
        home / ".orchid/coding/agents.yaml",
        {"agents": {"implementer": {"llm": {"model": "user/model"}}}, "coding": {}},
    )
    explicit = write_yaml(
        tmp_path / "explicit.yaml",
        {
            "agents": {
                "implementer": {
                    "prompt": "Explicit prompt",
                    "llm": {"model": "file/implementer"},
                }
            },
            "coding": {"workspace": {"repository": str(repo)}},
        },
    )

    loaded = load_coding_config(explicit, repository=repo, home=home)

    assert loaded.source_path == explicit.resolve()
    assert loaded.resolved_models == {
        "planner": "env/model",
        "implementer": "file/implementer",
        "verifier": "env/model",
    }
    agents = loaded.merged_document["agents"]
    assert agents["implementer"]["prompt"] == "Explicit prompt"
    assert agents["implementer"]["llm"]["model"] == "file/implementer"
    assert len([layer for layer in loaded.layers if layer.name == "file"]) == 1
    assert all(layer.name != "repository" and layer.name != "user" for layer in loaded.layers)


def test_invalid_model_string_in_agent_is_a_typed_config_error(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    config_path = write_yaml(
        tmp_path / "coding.yaml",
        {
            "agents": {"planner": {"prompt": "Plan.", "llm": {"model": "   "}}},
            "coding": {"workspace": {"repository": str(repo)}},
        },
    )

    with pytest.raises(CodingConfigError) as caught:
        load_coding_config(config_path)

    assert caught.value.code == "config_invalid"
    assert "coding.roles.planner" in str(caught.value)
    assert "llm.model" in str(caught.value)


def test_preset_quota_validation_uses_resolved_models(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setenv("ORCHID_CODING_MODEL", "env/model")
    config_path = write_yaml(
        tmp_path / "coding.yaml",
        {
            "coding": {
                "workspace": {"repository": str(repo)},
                "quota": {"models": {"env/model": {"role": "bulk", "limits": {"5h": 1000}}}},
            }
        },
    )

    loaded = load_coding_config(config_path)

    assert loaded.resolved_models["planner"] == "env/model"
    assert "env/model" in loaded.config.quota.models

    other = write_yaml(
        tmp_path / "other.yaml",
        {
            "coding": {
                "workspace": {"repository": str(repo)},
                "quota": {"models": {"elsewhere/model": {"role": "bulk", "limits": {"5h": 1000}}}},
            }
        },
    )
    with pytest.raises(CodingConfigError) as caught:
        load_coding_config(other)
    assert "env/model" in str(caught.value)


@pytest.mark.asyncio
async def test_defaults_model_is_injected_into_partial_llm_agent_blocks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.delenv("ORCHID_CODING_MODEL", raising=False)
    config_path = write_yaml(
        tmp_path / "coding.yaml",
        {
            "defaults": {
                "llm": {
                    "model": "defaults/model",
                    "fallback_model": "defaults/fallback",
                    "temperature": 0.1,
                }
            },
            "agents": {
                "planner": {"prompt": "Plan.", "llm": {"temperature": 0.3}},
                "implementer": {"prompt": "Implement."},
                "verifier": {"prompt": "Verify."},
            },
            "coding": {"workspace": {"repository": str(repo)}},
        },
    )

    loaded = load_coding_config(config_path, env={})

    assert loaded.resolved_models == {
        "planner": "defaults/model",
        "implementer": "defaults/model",
        "verifier": "defaults/model",
    }
    assert loaded.missing_models == ()
    agents = loaded.merged_document["agents"]
    assert agents["planner"]["llm"]["model"] == "defaults/model"
    assert agents["planner"]["llm"]["temperature"] == 0.3
    assert agents["planner"]["llm"]["fallback_model"] == "defaults/fallback"
    assert agents["implementer"]["llm"]["model"] == "defaults/model"

    facade = OrchidCodingAgent.from_config_path(
        config_path,
        store=OrchidSQLiteCodingStore(tmp_path / "coding.db"),
    )
    try:
        assert facade.roles.planner.model == "defaults/model"
        assert facade.roles.implementer.model == "defaults/model"
        assert facade.roles.verifier.model == "defaults/model"
        assert facade.roles.planner.model != "gemini/gemini-2.5-flash"
    finally:
        await facade.close()


def test_non_mapping_llm_block_is_rejected_even_when_env_selects_a_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setenv("ORCHID_CODING_MODEL", "env/model")
    config_path = write_yaml(
        tmp_path / "coding.yaml",
        {
            "agents": {"planner": {"prompt": "Plan.", "llm": "not-a-mapping"}},
            "coding": {"workspace": {"repository": str(repo)}},
        },
    )

    with pytest.raises(CodingConfigError) as caught:
        load_coding_config(config_path)

    assert caught.value.code == "config_invalid"
    assert "agents.planner.llm" in str(caught.value)
    assert "mapping" in str(caught.value)


def test_repository_defaults_model_beats_user_agent_model_per_layer_precedence(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    repo.mkdir()
    write_yaml(
        home / ".orchid/coding/agents.yaml",
        {
            "agents": {"planner": {"llm": {"model": "user/planner"}}},
            "coding": {"workspace": {"repository": str(repo)}},
        },
    )
    write_yaml(
        repo / ".orchid-coding.yaml",
        {
            "defaults": {"llm": {"model": "repo/default"}},
            "coding": {"workspace": {"repository": str(repo)}},
        },
    )

    loaded = load_coding_config(repository=repo, home=home, env={})

    assert loaded.resolved_models == {
        "planner": "repo/default",
        "implementer": "repo/default",
        "verifier": "repo/default",
    }
    assert loaded.merged_document["agents"]["planner"]["llm"]["model"] == "repo/default"


@pytest.mark.asyncio
async def test_user_model_survives_repository_llm_null_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    repo.mkdir()
    monkeypatch.delenv("ORCHID_CODING_MODEL", raising=False)
    write_yaml(
        home / ".orchid/coding/agents.yaml",
        {
            "agents": {
                "planner": {"prompt": "Plan.", "llm": {"model": "user/planner"}},
                "implementer": {"prompt": "Implement.", "llm": {"model": "user/implementer"}},
                "verifier": {"prompt": "Verify.", "llm": {"model": "user/verifier"}},
            }
        },
    )
    write_yaml(
        repo / ".orchid-coding.yaml",
        {
            "agents": {"planner": {"llm": None}},
            "coding": {"workspace": {"repository": str(repo)}},
        },
    )

    loaded = load_coding_config(repository=repo, home=home, env={})

    assert loaded.resolved_models == {
        "planner": "user/planner",
        "implementer": "user/implementer",
        "verifier": "user/verifier",
    }
    assert loaded.merged_document["agents"]["planner"]["llm"]["model"] == "user/planner"
    facade = OrchidCodingAgent.from_config_path(
        None,
        repository=repo,
        home=home,
        store=OrchidSQLiteCodingStore(tmp_path / "coding.db"),
    )
    try:
        assert facade.roles.planner.model == "user/planner"
        assert facade.roles.implementer.model == "user/implementer"
        assert facade.roles.verifier.model == "user/verifier"
        assert facade.roles.planner.model != "gemini/gemini-2.5-flash"
    finally:
        await facade.close()


def test_repository_null_agent_entry_is_rejected_strictly(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    repo.mkdir()
    write_yaml(
        home / ".orchid/coding/agents.yaml",
        {
            "agents": {
                "planner": {"prompt": "Plan.", "llm": {"model": "user/planner"}},
                "implementer": {"prompt": "Implement.", "llm": {"model": "user/implementer"}},
                "verifier": {"prompt": "Verify.", "llm": {"model": "user/verifier"}},
            }
        },
    )
    write_yaml(
        repo / ".orchid-coding.yaml",
        {
            "agents": {"planner": None},
            "coding": {"workspace": {"repository": str(repo)}},
        },
    )

    with pytest.raises(CodingConfigError) as caught:
        load_coding_config(repository=repo, home=home, env={})

    assert caught.value.code == "config_invalid"
    assert "agents.planner" in str(caught.value)


def test_overridden_unset_env_placeholder_in_lower_layer_is_not_interpolated(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    repo.mkdir()
    write_yaml(
        home / ".orchid/coding/agents.yaml",
        {
            "agents": {
                "planner": {"prompt": "Plan.", "llm": {"model": "${UNSET_LOWER_MODEL}"}},
                "implementer": {"prompt": "Implement.", "llm": {"model": "user/implementer"}},
                "verifier": {"prompt": "Verify.", "llm": {"model": "user/verifier"}},
            }
        },
    )
    write_yaml(
        repo / ".orchid-coding.yaml",
        {
            "agents": {"planner": {"prompt": "Plan.", "llm": {"model": "repo/planner"}}},
            "coding": {"workspace": {"repository": str(repo)}},
        },
    )

    loaded = load_coding_config(repository=repo, home=home, env={})

    assert loaded.resolved_models["planner"] == "repo/planner"
    assert loaded.resolved_models["implementer"] == "user/implementer"


def test_explicit_agent_models_do_not_inherit_defaults_llm_fields(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    config_path = write_yaml(
        tmp_path / "coding.yaml",
        {
            "defaults": {
                "llm": {
                    "model": "default/model",
                    "fallback_model": "default/fallback",
                    "temperature": 0.7,
                }
            },
            "agents": {
                "planner": {"prompt": "Plan.", "llm": {"model": "planner/model"}},
                "implementer": {"prompt": "Implement.", "llm": {"model": "implementer/model"}},
                "verifier": {"prompt": "Verify.", "llm": {"model": "verifier/model"}},
            },
            "coding": {
                "workspace": {"repository": str(repo)},
                "quota": {
                    "models": {
                        "planner/model": {"role": "complex", "limits": {"5h": 1000}},
                        "implementer/model": {"role": "bulk", "limits": {"5h": 1000}},
                        "verifier/model": {"role": "review", "limits": {"5h": 1000}},
                    }
                },
            },
        },
    )

    loaded = load_coding_config(config_path, env={})

    assert loaded.resolved_models == {
        "planner": "planner/model",
        "implementer": "implementer/model",
        "verifier": "verifier/model",
    }
    assert loaded.merged_document["agents"]["planner"]["llm"] == {"model": "planner/model"}
    assert "fallback_model" not in loaded.merged_document["agents"]["planner"]["llm"]


def test_repository_agent_without_model_falls_through_to_user_agent_model(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    repo.mkdir()
    write_yaml(
        home / ".orchid/coding/agents.yaml",
        {
            "agents": {"planner": {"llm": {"model": "user/planner"}}},
            "coding": {"workspace": {"repository": str(repo)}},
        },
    )
    write_yaml(
        repo / ".orchid-coding.yaml",
        {
            "agents": {"planner": {"prompt": "Unsaved repo prompt"}},
            "coding": {"workspace": {"repository": str(repo)}},
        },
    )

    loaded = load_coding_config(
        repository=repo,
        home=home,
        env={"ORCHID_CODING_MODEL": "env/model"},
    )

    assert loaded.resolved_models == {
        "planner": "user/planner",
        "implementer": "env/model",
        "verifier": "env/model",
    }
    assert loaded.merged_document["agents"]["planner"]["prompt"] == "Unsaved repo prompt"


def test_ask_lane_style_load_without_model_does_not_require_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    repo.mkdir()
    home.mkdir()
    monkeypatch.delenv("ORCHID_CODING_MODEL", raising=False)
    monkeypatch.setattr(facade_module, "build_chat_model", _unexpected_model_call)

    loaded = load_coding_config(repository=repo, home=home)

    assert loaded.config.enabled is True
    assert loaded.missing_models == ("planner", "implementer", "verifier")


def _unexpected_model_call(*args: object, **kwargs: object) -> object:
    raise AssertionError("configuration resolution must not call a model provider")


def _unexpected_worktree(*args: object, **kwargs: object) -> object:
    raise AssertionError("missing model must fail before worktree creation")
