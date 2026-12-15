"""Coding-run MCP stdio declarations, sandbox launch boundary and audit."""

from __future__ import annotations

from pathlib import Path

import pytest

from orchid_coding.agents.roles import CodingRole, CodingRoles
from orchid_coding.config.schema import (
    CodingConfig,
    McpServerConfig,
    SandboxConfig,
    WorkspaceConfig,
)
from orchid_coding.facade import CodingFacadeError, OrchidCodingAgent
from orchid_coding.mcp import CodingMcpManager
from orchid_coding.sandbox.base import SandboxNotStartedError
from orchid_coding.sandbox.docker import OrchidDockerSandbox
from orchid_coding.store import CodingRun, OrchidSQLiteCodingStore
from orchid_coding.workspace import OrchidWorkspace
from tests.cli.test_commands import FakeGit

NOW = "2026-12-15T10:00:00+00:00"
RUN_ID = "run-1"


class FakeMcpSandbox:
    def __init__(self) -> None:
        self.starts = 0
        self.launches: list[tuple[tuple[str, ...], dict[str, str]]] = []

    async def start(self) -> None:
        self.starts += 1

    def stdio_command(self, argv, env):
        self.launches.append((tuple(argv), dict(env)))
        return ("/sandbox/launcher", *argv)


def _roles() -> CodingRoles:
    return CodingRoles(
        planner=CodingRole(name="planner", agent="planner", model="model-p", prompt="Plan."),
        implementer=CodingRole(name="implementer", agent="implementer", model="model-i", prompt="Implement."),
        verifier=CodingRole(name="verifier", agent="verifier", model="model-v", prompt="Verify."),
    )


async def _store(tmp_path: Path) -> OrchidSQLiteCodingStore:
    store = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    await store.open()
    await store.create_run(
        CodingRun(
            id=RUN_ID,
            goal="Use MCP",
            status="running",
            workspace_path=str(tmp_path / "worktree"),
            created_at=NOW,
            updated_at=NOW,
        )
    )
    return store


def test_mcp_server_config_is_strict_and_requires_explicit_allow() -> None:
    server = McpServerConfig(name="echo", command=["python", "server.py"], env={"MODE": "test"})
    assert server.allow_stdio is False
    config = CodingConfig(enabled=False, mcp_servers=[server])
    assert config.mcp_servers == [server]
    assert CodingConfig(enabled=False).mcp_servers == []
    with pytest.raises(ValueError, match="unknown key"):
        McpServerConfig.model_validate({"name": "x", "command": ["python"], "transport": "stdio"})
    with pytest.raises(ValueError, match="command"):
        McpServerConfig.model_validate({"name": "x", "command": []})
    with pytest.raises(ValueError, match="unique"):
        CodingConfig(
            enabled=False,
            mcp_servers=[
                McpServerConfig(name="dup", command=["python"], allow_stdio=True),
                McpServerConfig(name="dup", command=["python"], allow_stdio=True),
            ],
        )


@pytest.mark.asyncio
async def test_the_manager_refuses_undeclared_or_disallowed_servers_before_spawning(tmp_path: Path) -> None:
    store = await _store(tmp_path)
    sandbox = FakeMcpSandbox()
    manager = CodingMcpManager(
        [McpServerConfig(name="disabled", command=["python"], allow_stdio=False)],
        run_id=RUN_ID,
        sandbox=sandbox,  # type: ignore[arg-type]
        store=store,
        workspace_root=tmp_path / "worktree",
    )
    try:
        with pytest.raises(Exception) as missing:
            await manager.start("missing")
        with pytest.raises(Exception) as refused:
            await manager.start("disabled")
    finally:
        await store.close()

    assert getattr(missing.value, "code", None) == "mcp_stdio_refused"
    assert getattr(refused.value, "code", None) == "mcp_stdio_refused"
    assert sandbox.starts == 0
    assert sandbox.launches == []


@pytest.mark.asyncio
async def test_the_manager_launches_through_the_sandbox_and_audits_without_env_values(tmp_path: Path) -> None:
    store = await _store(tmp_path)
    sandbox = FakeMcpSandbox()
    secret = "stdio-env-secret-value"
    manager = CodingMcpManager(
        [
            McpServerConfig(
                name="echo",
                command=["python", "server.py"],
                env={"MODE": "test", "TOKEN": secret},
                allow_stdio=True,
            )
        ],
        run_id=RUN_ID,
        sandbox=sandbox,  # type: ignore[arg-type]
        store=store,
        workspace_root=tmp_path / "worktree",
    )
    try:
        client = await manager.start("echo")
        audit = await store.list_host_tool_invocations(RUN_ID)
    finally:
        await store.close()

    assert sandbox.starts == 1
    assert sandbox.launches == [(("python", "server.py"), {"MODE": "test", "TOKEN": secret})]
    assert client.command == ("/sandbox/launcher", "python", "server.py")
    assert len(audit) == 1
    assert audit[0].tool == "mcp:echo"
    assert audit[0].argv == ("python", "server.py")
    assert audit[0].approver == "declared"
    assert secret not in " ".join(audit[0].argv)
    assert secret not in audit[0].cwd


@pytest.mark.asyncio
async def test_the_facade_starts_a_declared_server_inside_the_injected_sandbox(tmp_path: Path) -> None:
    store = await _store(tmp_path)
    sandbox = FakeMcpSandbox()
    config = CodingConfig(
        enabled=False,
        workspace=WorkspaceConfig(repository=tmp_path, worktree_root=tmp_path / "worktrees"),
        mcp_servers=[McpServerConfig(name="echo", command=["python", "server.py"], allow_stdio=True)],
    )
    facade = OrchidCodingAgent(
        config=config,
        roles=_roles(),
        store=store,
        workspace=FakeGit(repository=tmp_path, worktree_root=tmp_path / "worktrees"),  # type: ignore[arg-type]
        sandbox=sandbox,  # type: ignore[arg-type]
    )
    try:
        client = await facade.start_mcp_server(RUN_ID, "echo")
        with pytest.raises(CodingFacadeError) as missing:
            await facade.start_mcp_server(RUN_ID, "missing")
    finally:
        await facade.close()

    assert client.command == ("/sandbox/launcher", "python", "server.py")
    assert sandbox.starts == 1
    assert missing.value.code == "mcp_stdio_refused"


def test_docker_stdio_command_confines_the_process_in_the_container(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "worktree"
    repo = tmp_path / "repository"
    root.mkdir()
    repo.mkdir()
    workspace = OrchidWorkspace(
        root=root,
        repository=repo,
        base_ref="main",
        base_sha="a" * 40,
        branch=f"orchid-coding/{RUN_ID}",
        run_id=RUN_ID,
    )
    sandbox = OrchidDockerSandbox(workspace=workspace, config=SandboxConfig())
    with pytest.raises(SandboxNotStartedError):
        sandbox.stdio_command(["python", "server.py"], {"MODE": "test"})
    monkeypatch.setattr("orchid_coding.sandbox.docker.shutil.which", lambda name: "/usr/bin/docker")
    sandbox._container = object()
    command = sandbox.stdio_command(["python", "server.py"], {"MODE": "test"})

    assert command[:2] == ("/usr/bin/docker", "exec")
    assert "-i" in command
    assert sandbox.container_name in command
    assert "/usr/bin/env" in command
    assert "MODE=test" in command
    assert command[-2:] == ("python", "server.py")
