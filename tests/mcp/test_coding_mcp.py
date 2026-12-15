"""Coding-run MCP stdio declarations, sandbox launch boundary and audit."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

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


@pytest.fixture(autouse=True)
def _fake_mcp_client(monkeypatch) -> None:
    import orchid_coding.mcp.manager as manager_module

    monkeypatch.setattr(manager_module, "MCPStdioClient", FakeMcpClient)


class FakeMcpClient:
    def __init__(self, argv, env, *, allow_stdio, server_name, host_env=None) -> None:
        self.command = tuple(argv)
        self.env = dict(env)
        self.allow_stdio = allow_stdio
        self.server_name = server_name
        self._host_env = dict(host_env or {})
        self.warm_calls = 0
        self.warm_error: Exception | None = None

    async def warm_cache(self, auth) -> None:
        del auth
        self.warm_calls += 1
        if self.warm_error is not None:
            raise self.warm_error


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
    with pytest.raises(ValueError, match="invalid entry"):
        McpServerConfig.model_validate({"name": "x", "command": ["python"], "env": {"BAD KEY": "x"}})
    with pytest.raises(ValueError, match="invalid entry"):
        McpServerConfig.model_validate({"name": "x", "command": ["python"], "env": {"-i": "x"}})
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
async def test_the_manager_launches_through_the_sandbox_and_audits_without_env_values(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("DOCKER_HOST", "unix:///tmp/docker.sock")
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
    assert client._host_env.get("DOCKER_HOST") == "unix:///tmp/docker.sock"
    assert secret not in client._host_env.values()
    assert client.warm_calls == 1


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
        sandbox.stdio_command(["/usr/local/bin/python", "server.py"], {"MODE": "test"})
    monkeypatch.setattr("orchid_coding.sandbox.docker.shutil.which", lambda name: "/usr/bin/docker")
    sandbox._container = object()
    with pytest.raises(Exception) as bare:
        sandbox.stdio_command(["python", "server.py"], {"MODE": "test"})
    assert getattr(bare.value, "code", None) == "sandbox_invalid"
    command = sandbox.stdio_command(["/usr/local/bin/python", "server.py"], {"MODE": "test"})

    assert command[:2] == ("/usr/bin/docker", "exec")
    assert "-i" in command
    assert sandbox.container_name in command
    assert "/usr/bin/env" in command
    assert "MODE=test" in command
    assert command[-2:] == ("/usr/local/bin/python", "server.py")
    with_path = sandbox.stdio_command(["python", "server.py"], {"PATH": "/usr/local/bin:/usr/bin"})
    assert "PATH=/usr/local/bin:/usr/bin" in with_path


@pytest.mark.asyncio
async def test_facade_owns_one_sandbox_per_run_and_disposes_it_on_close(tmp_path: Path, monkeypatch) -> None:
    import orchid_coding.facade as facade_module

    class OwnedSandbox(FakeMcpSandbox):
        instances: ClassVar[list] = []

        def __init__(self, *, workspace, config) -> None:
            super().__init__()
            self.disposed = 0
            self.workspace = workspace
            self.config = config
            type(self).instances.append(self)

        async def dispose(self) -> None:
            self.disposed += 1

    monkeypatch.setattr(facade_module, "OrchidDockerSandbox", OwnedSandbox)
    store = await _store(tmp_path)
    config = CodingConfig(
        enabled=False,
        workspace=WorkspaceConfig(repository=tmp_path, worktree_root=tmp_path / "worktrees"),
        mcp_servers=[
            McpServerConfig(name="one", command=["python", "one.py"], allow_stdio=True),
            McpServerConfig(name="two", command=["python", "two.py"], allow_stdio=True),
        ],
    )
    facade = OrchidCodingAgent(
        config=config,
        roles=_roles(),
        store=store,
        workspace=FakeGit(repository=tmp_path, worktree_root=tmp_path / "worktrees"),  # type: ignore[arg-type]
    )
    try:
        one = await facade.start_mcp_server(RUN_ID, "one")
        two = await facade.start_mcp_server(RUN_ID, "two")
    finally:
        await facade.close()

    assert len(OwnedSandbox.instances) == 1
    sandbox = OwnedSandbox.instances[0]
    assert sandbox.starts == 2
    assert [launch[0] for launch in sandbox.launches] == [("python", "one.py"), ("python", "two.py")]
    assert one.command == ("/sandbox/launcher", "python", "one.py")
    assert two.command == ("/sandbox/launcher", "python", "two.py")
    assert sandbox.disposed == 1


@pytest.mark.asyncio
async def test_facade_disposes_a_new_owned_sandbox_when_launch_fails(tmp_path: Path, monkeypatch) -> None:
    import orchid_coding.facade as facade_module
    from orchid_coding.mcp import CodingMcpManager

    class OwnedSandbox(FakeMcpSandbox):
        instances: ClassVar[list] = []

        def __init__(self, *, workspace, config) -> None:
            super().__init__()
            self.disposed = 0
            type(self).instances.append(self)

        async def dispose(self) -> None:
            self.disposed += 1

    async def fail_start(self, name):
        await self._sandbox.start()
        raise RuntimeError("launch audit exploded")

    monkeypatch.setattr(facade_module, "OrchidDockerSandbox", OwnedSandbox)
    monkeypatch.setattr(CodingMcpManager, "start", fail_start)
    store = await _store(tmp_path)
    config = CodingConfig(
        enabled=False,
        workspace=WorkspaceConfig(repository=tmp_path, worktree_root=tmp_path / "worktrees"),
        mcp_servers=[McpServerConfig(name="echo", command=["python"], allow_stdio=True)],
    )
    facade = OrchidCodingAgent(
        config=config,
        roles=_roles(),
        store=store,
        workspace=FakeGit(repository=tmp_path, worktree_root=tmp_path / "worktrees"),  # type: ignore[arg-type]
    )
    try:
        with pytest.raises(CodingFacadeError) as caught:
            await facade.start_mcp_server(RUN_ID, "echo")
        assert facade._mcp_sandboxes == {}
    finally:
        await facade.close()

    assert caught.value.code == "internal_error"
    assert OwnedSandbox.instances[0].disposed == 1


@pytest.mark.asyncio
async def test_missing_server_is_refused_before_loading_the_workspace(tmp_path: Path) -> None:
    store = await _store(tmp_path)
    workspace = FakeGit(repository=tmp_path, worktree_root=tmp_path / "worktrees")
    config = CodingConfig(
        enabled=False,
        workspace=WorkspaceConfig(repository=tmp_path, worktree_root=tmp_path / "worktrees"),
    )
    facade = OrchidCodingAgent(
        config=config,
        roles=_roles(),
        store=store,
        workspace=workspace,  # type: ignore[arg-type]
        sandbox=FakeMcpSandbox(),  # type: ignore[arg-type]
    )
    try:
        with pytest.raises(CodingFacadeError) as caught:
            await facade.start_mcp_server(RUN_ID, "missing")
    finally:
        await facade.close()

    assert caught.value.code == "mcp_stdio_refused"
    assert workspace.loaded == []


@pytest.mark.asyncio
async def test_an_injected_sandbox_still_validates_the_run_workspace(tmp_path: Path) -> None:
    from orchid_coding.workspace.git import WorkspaceInvalidError

    store = await _store(tmp_path)
    sandbox = FakeMcpSandbox()

    class MissingWorkspace:
        def load(self, run):
            raise WorkspaceInvalidError("worktree missing")

    config = CodingConfig(
        enabled=False,
        workspace=WorkspaceConfig(repository=tmp_path, worktree_root=tmp_path / "worktrees"),
        mcp_servers=[McpServerConfig(name="echo", command=["python"], allow_stdio=True)],
    )
    facade = OrchidCodingAgent(
        config=config,
        roles=_roles(),
        store=store,
        workspace=MissingWorkspace(),  # type: ignore[arg-type]
        sandbox=sandbox,  # type: ignore[arg-type]
    )
    try:
        with pytest.raises(CodingFacadeError) as caught:
            await facade.start_mcp_server(RUN_ID, "echo")
    finally:
        await facade.close()

    assert caught.value.code in {"workspace_invalid", "workspace_lost"}
    assert sandbox.starts == 0


@pytest.mark.asyncio
async def test_a_live_run_sandbox_is_shared_instead_of_creating_a_colliding_container(
    tmp_path: Path, monkeypatch
) -> None:
    import orchid_coding.facade as facade_module

    class NeverConstructed:
        def __init__(self, **kwargs):
            raise AssertionError("a live run sandbox must be reused, not recreated")

    monkeypatch.setattr(facade_module, "OrchidDockerSandbox", NeverConstructed)
    store = await _store(tmp_path)
    active = FakeMcpSandbox()
    config = CodingConfig(
        enabled=False,
        workspace=WorkspaceConfig(repository=tmp_path, worktree_root=tmp_path / "worktrees"),
        mcp_servers=[McpServerConfig(name="echo", command=["python", "echo.py"], allow_stdio=True)],
    )
    facade = OrchidCodingAgent(
        config=config,
        roles=_roles(),
        store=store,
        workspace=FakeGit(repository=tmp_path, worktree_root=tmp_path / "worktrees"),  # type: ignore[arg-type]
    )
    facade._run_sandboxes[RUN_ID] = active
    try:
        client = await facade.start_mcp_server(RUN_ID, "echo")
    finally:
        await facade.close()

    assert client.command == ("/sandbox/launcher", "python", "echo.py")
    assert active.starts == 1
    assert facade._mcp_sandboxes == {}


@pytest.mark.asyncio
async def test_concurrent_server_starts_share_one_owned_sandbox(tmp_path: Path, monkeypatch) -> None:
    import asyncio
    import time

    import orchid_coding.facade as facade_module

    class OwnedSandbox(FakeMcpSandbox):
        instances: ClassVar[list] = []

        def __init__(self, *, workspace, config) -> None:
            super().__init__()
            self.disposed = 0
            type(self).instances.append(self)

        async def dispose(self) -> None:
            self.disposed += 1

    class SlowWorkspace:
        def load(self, run):
            time.sleep(0.05)
            return SimpleNamespace(root=Path(run.workspace_path))

    monkeypatch.setattr(facade_module, "OrchidDockerSandbox", OwnedSandbox)
    store = await _store(tmp_path)
    (tmp_path / "worktree").mkdir()
    config = CodingConfig(
        enabled=False,
        workspace=WorkspaceConfig(repository=tmp_path, worktree_root=tmp_path / "worktrees"),
        mcp_servers=[
            McpServerConfig(name="one", command=["python", "one.py"], allow_stdio=True),
            McpServerConfig(name="two", command=["python", "two.py"], allow_stdio=True),
        ],
    )
    facade = OrchidCodingAgent(
        config=config,
        roles=_roles(),
        store=store,
        workspace=SlowWorkspace(),  # type: ignore[arg-type]
    )
    try:
        first, second = await asyncio.gather(
            facade.start_mcp_server(RUN_ID, "one"),
            facade.start_mcp_server(RUN_ID, "two"),
        )
    finally:
        await facade.close()

    assert len(OwnedSandbox.instances) == 1
    assert first.command == ("/sandbox/launcher", "python", "one.py")
    assert second.command == ("/sandbox/launcher", "python", "two.py")
    assert OwnedSandbox.instances[0].disposed == 1


@pytest.mark.asyncio
async def test_the_manager_writes_no_launch_audit_when_initialization_fails(tmp_path: Path) -> None:
    store = await _store(tmp_path)

    def failing_factory(*args, **kwargs):
        client = FakeMcpClient(*args, **kwargs)
        client.warm_error = RuntimeError("spawn refused")
        return client

    manager = CodingMcpManager(
        [McpServerConfig(name="echo", command=["python", "server.py"], allow_stdio=True)],
        run_id=RUN_ID,
        sandbox=FakeMcpSandbox(),  # type: ignore[arg-type]
        store=store,
        workspace_root=tmp_path / "worktree",
        client_factory=failing_factory,
    )
    try:
        with pytest.raises(RuntimeError, match="spawn refused"):
            await manager.start("echo")
        audit = await store.list_host_tool_invocations(RUN_ID)
    finally:
        await store.close()

    assert audit == []


@pytest.mark.asyncio
async def test_teardown_waits_for_an_in_flight_launch_and_then_refuses_new_starts(tmp_path: Path) -> None:
    import asyncio

    from orchid_coding.facade import _CoordinatedSandbox
    from orchid_coding.sandbox.base import SandboxNotStartedError

    class Inner(FakeMcpSandbox):
        def __init__(self) -> None:
            super().__init__()
            self.disposed = 0

        async def dispose(self) -> None:
            self.disposed += 1

    inner = Inner()
    lock = asyncio.Lock()
    coordinated = _CoordinatedSandbox(inner, lock)  # type: ignore[arg-type]
    await coordinated.start()
    await lock.acquire()
    dispose_task = asyncio.create_task(coordinated.dispose())
    await asyncio.sleep(0)
    assert inner.disposed == 0
    lock.release()
    await dispose_task
    with pytest.raises(SandboxNotStartedError):
        await coordinated.start()
    assert inner.disposed == 1


@pytest.mark.asyncio
async def test_a_factory_client_without_warm_cache_writes_no_audit(tmp_path: Path) -> None:
    store = await _store(tmp_path)

    class NoWarm:
        def __init__(self, *args, **kwargs) -> None:
            pass

    manager = CodingMcpManager(
        [McpServerConfig(name="echo", command=["python"], allow_stdio=True)],
        run_id=RUN_ID,
        sandbox=FakeMcpSandbox(),  # type: ignore[arg-type]
        store=store,
        workspace_root=tmp_path / "worktree",
        client_factory=NoWarm,
    )
    try:
        with pytest.raises(TypeError, match="warm_cache"):
            await manager.start("echo")
        audit = await store.list_host_tool_invocations(RUN_ID)
    finally:
        await store.close()

    assert audit == []


@pytest.mark.asyncio
async def test_facade_close_waits_for_an_owned_sandbox_lock(tmp_path: Path) -> None:
    import asyncio

    class Owned(FakeMcpSandbox):
        def __init__(self) -> None:
            super().__init__()
            self.disposed = 0

        async def dispose(self) -> None:
            self.disposed += 1

    store = await _store(tmp_path)
    config = CodingConfig(
        enabled=False,
        workspace=WorkspaceConfig(repository=tmp_path, worktree_root=tmp_path / "worktrees"),
    )
    facade = OrchidCodingAgent(
        config=config,
        roles=_roles(),
        store=store,
        workspace=FakeGit(repository=tmp_path, worktree_root=tmp_path / "worktrees"),  # type: ignore[arg-type]
    )
    sandbox = Owned()
    facade._mcp_sandboxes[RUN_ID] = sandbox  # type: ignore[assignment]
    lock = asyncio.Lock()
    facade._mcp_locks[RUN_ID] = lock
    await lock.acquire()
    closing = asyncio.create_task(facade.close())
    await asyncio.sleep(0)
    assert sandbox.disposed == 0
    lock.release()
    await closing

    assert sandbox.disposed == 1


@pytest.mark.asyncio
async def test_injected_sandbox_dispose_waits_for_the_run_mcp_lock(tmp_path: Path) -> None:
    import asyncio

    class Injected(FakeMcpSandbox):
        def __init__(self) -> None:
            super().__init__()
            self.disposed = 0

        async def dispose(self) -> None:
            self.disposed += 1

    store = await _store(tmp_path)
    sandbox = Injected()
    config = CodingConfig(
        enabled=False,
        workspace=WorkspaceConfig(repository=tmp_path, worktree_root=tmp_path / "worktrees"),
    )
    facade = OrchidCodingAgent(
        config=config,
        roles=_roles(),
        store=store,
        workspace=FakeGit(repository=tmp_path, worktree_root=tmp_path / "worktrees"),  # type: ignore[arg-type]
        sandbox=sandbox,  # type: ignore[arg-type]
    )
    try:
        registered = facade._register_run_sandbox(RUN_ID, sandbox)
        lock = facade._mcp_locks[RUN_ID]
        orchestrator = facade._build_orchestrator(registered, tmp_path, dispose_lock=lock)
        assert registered is sandbox
        await lock.acquire()
        disposing = asyncio.create_task(orchestrator.dispose())
        await asyncio.sleep(0)
        assert sandbox.disposed == 0
        lock.release()
        await disposing
    finally:
        await store.close()

    assert sandbox.disposed == 1
