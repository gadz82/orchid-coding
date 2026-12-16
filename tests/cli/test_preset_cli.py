"""CLI zero-config preset and fail-closed model selection tests."""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

import orchid_coding.facade as facade_module
from orchid_coding.cli.app import build_app
from tests.cli.test_commands import FakeFacade, FakeSurfaces, make_loaded_config

RUNNER = CliRunner()


def test_run_accepts_omitted_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    facade = FakeFacade()
    surfaces = FakeSurfaces(make_loaded_config(tmp_path))
    seen: list[tuple[str | None, Path | None]] = []

    def factory(config: str | None, repository: Path | None) -> FakeFacade:
        seen.append((config, repository))
        return facade

    app = build_app(factory, surfaces=surfaces.as_surfaces())
    result = RUNNER.invoke(app, ["run", "--goal", "Fix the parser", "--json"])

    assert result.exit_code == 0, result.output
    assert seen == [(None, None)]
    assert facade.calls == ["run"]
    assert facade.specs[0].goal == "Fix the parser"


def test_run_without_config_or_model_fails_closed_before_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("ORCHID_CODING_MODEL", raising=False)
    monkeypatch.setattr(facade_module, "build_chat_model", _unexpected_model_call)
    monkeypatch.setattr(facade_module, "WorkspaceGit", _unexpected_worktree)

    result = RUNNER.invoke(
        build_app(),
        ["run", "--goal", "Fix the parser", "--repository", str(repo)],
    )

    assert result.exit_code == 2, result.output
    assert "model_not_configured" in result.output
    assert "ORCHID_CODING_MODEL" in result.output


def test_run_without_config_uses_env_model_and_does_not_call_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("ORCHID_CODING_MODEL", "ollama_chat/test-model")
    monkeypatch.setattr(facade_module, "build_chat_model", _unexpected_model_call)

    from orchid_coding.facade import OrchidCodingAgent
    from orchid_coding.store import OrchidSQLiteCodingStore

    facade = OrchidCodingAgent.from_config_path(
        None,
        repository=repo,
        home=home,
        store=OrchidSQLiteCodingStore(tmp_path / "coding.db"),
    )
    assert facade.roles.planner.model == "ollama_chat/test-model"


def _unexpected_model_call(*args: object, **kwargs: object) -> object:
    raise AssertionError("configuration resolution must not call a model provider")


def _unexpected_worktree(*args: object, **kwargs: object) -> object:
    raise AssertionError("missing model must fail before worktree creation")
