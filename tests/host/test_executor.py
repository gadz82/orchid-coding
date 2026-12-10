"""Execution, approval, timeout and audit tests for declared host tools."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
import time
from pathlib import Path

import pytest
import pytest_asyncio

from orchid_coding.host import (
    HostTool,
    HostToolApproval,
    HostToolApprovalDeniedError,
    HostToolApprovalRequest,
    HostToolExecutor,
    HostToolHashMismatchError,
    HostToolNotDeclaredError,
    HostToolPolicy,
    HostToolPrefixMismatchError,
    HostToolTimeoutError,
    HostToolUnavailableError,
)
from orchid_coding.store import CodingRun, OrchidSQLiteCodingStore

NOW = "2026-01-01T00:00:00+00:00"
PROBE_BODY = """
import os
import sys

print("argv=" + "|".join(sys.argv[1:]))
print("cwd=" + os.getcwd())
print("secret=" + os.environ.get("P017_SECRET", "<unset>"))
print("provider=" + os.environ.get("OPENAI_API_KEY", "<unset>"))
print("err-line", file=sys.stderr)
raise SystemExit(3)
"""


def make_executable(directory: Path, name: str = "probe", body: str = PROBE_BODY) -> Path:
    path = directory / name
    path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    path.chmod(0o755)
    return path


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def make_tool(executable: Path, **overrides: object) -> HostTool:
    data: dict[str, object] = {
        "name": "probe",
        "argv_prefix": ("probe",),
        "executable_sha256": digest(executable),
        "requires_approval": False,
    }
    data.update(overrides)
    return HostTool(**data)  # type: ignore[arg-type]


@pytest_asyncio.fixture
async def store(tmp_path: Path):
    coding_store = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    await coding_store.open()
    await coding_store.create_run(
        CodingRun(
            id="run-1",
            goal="Use the declared host tool",
            status="running",
            workspace_path=str(tmp_path / "worktree"),
            created_at=NOW,
            updated_at=NOW,
        )
    )
    yield coding_store
    await coding_store.close()


def executor_for(
    *,
    policy: HostToolPolicy,
    store: OrchidSQLiteCodingStore,
    tmp_path: Path,
    environment: dict[str, str],
    approval_hook: object = None,
) -> HostToolExecutor:
    repository = tmp_path / "repository"
    worktree = tmp_path / "worktree"
    repository.mkdir(exist_ok=True)
    worktree.mkdir(exist_ok=True)
    return HostToolExecutor(
        policy=policy,
        store=store,
        run_id="run-1",
        repository=repository,
        worktree=worktree,
        environ=environment,
        approval_hook=approval_hook,  # type: ignore[arg-type]
    )


@pytest.fixture
def forbidden_spawn(monkeypatch: pytest.MonkeyPatch) -> list[tuple[object, ...]]:
    calls: list[tuple[object, ...]] = []

    async def forbidden(*args: object, **kwargs: object) -> None:
        calls.append(args)
        raise AssertionError("no host process must be spawned")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", forbidden)
    return calls


async def test_executes_without_a_shell_and_captures_both_streams(
    tmp_path: Path,
    store: OrchidSQLiteCodingStore,
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    executable = make_executable(bin_dir)
    environment = {"PATH": str(bin_dir), "P017_SECRET": "s3cr3t", "OPENAI_API_KEY": "sk-provider"}
    tool = make_tool(executable, cwd="worktree", env_allowlist=("P017_SECRET",))
    policy = HostToolPolicy([tool], environ=environment)
    executor = executor_for(policy=policy, store=store, tmp_path=tmp_path, environment=environment)

    result = await executor.execute(["probe", "alpha", "beta"])

    assert result.exit_code == 3
    assert result.timed_out is False
    assert result.tool == "probe"
    assert result.argv[0] == str(executable.resolve())
    assert "argv=alpha|beta" in result.stdout
    cwd_line = next(line for line in result.stdout.splitlines() if line.startswith("cwd="))
    assert Path(cwd_line.removeprefix("cwd=")).resolve() == (tmp_path / "worktree").resolve()
    # The allowlisted variable reaches the child; the provider key does not.
    assert "secret=s3cr3t" in result.stdout
    assert "provider=<unset>" in result.stdout
    assert "err-line" in result.stderr

    rows = await store.list_host_tool_invocations("run-1")
    assert len(rows) == 1
    row = rows[0]
    assert row.tool == "probe"
    assert row.argv == result.argv
    assert row.cwd == str((tmp_path / "worktree").resolve())
    assert row.exit_code == 3
    assert row.duration_ms is not None and row.duration_ms >= 0
    assert row.approver is None
    # The audit row stores argv and cwd only; an env value has nowhere to leak.
    recorded = json.dumps({"argv": list(row.argv), "cwd": row.cwd, "tool": row.tool})
    assert "s3cr3t" not in recorded
    assert "sk-provider" not in recorded


async def test_cwd_repository_runs_at_the_repository_root(
    tmp_path: Path,
    store: OrchidSQLiteCodingStore,
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    executable = make_executable(bin_dir, body="import os\nprint(os.getcwd())\n")
    environment = {"PATH": str(bin_dir)}
    policy = HostToolPolicy([make_tool(executable, cwd="repository")], environ=environment)
    executor = executor_for(policy=policy, store=store, tmp_path=tmp_path, environment=environment)

    result = await executor.execute(["probe"])

    assert Path(result.stdout.strip()).resolve() == (tmp_path / "repository").resolve()
    rows = await store.list_host_tool_invocations("run-1")
    assert rows[0].cwd == str((tmp_path / "repository").resolve())


async def test_an_undeclared_executable_is_refused_before_spawn(
    tmp_path: Path,
    store: OrchidSQLiteCodingStore,
    forbidden_spawn: list[tuple[object, ...]],
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    environment = {"PATH": str(bin_dir)}
    policy = HostToolPolicy([make_tool(make_executable(bin_dir))], environ=environment)
    executor = executor_for(policy=policy, store=store, tmp_path=tmp_path, environment=environment)

    with pytest.raises(HostToolNotDeclaredError):
        await executor.execute(["rm", "-rf", str(tmp_path)])

    assert forbidden_spawn == []
    assert await store.list_host_tool_invocations("run-1") == []


async def test_a_prefix_mismatch_is_refused_before_spawn(
    tmp_path: Path,
    store: OrchidSQLiteCodingStore,
    forbidden_spawn: list[tuple[object, ...]],
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    environment = {"PATH": str(bin_dir)}
    tool = make_tool(make_executable(bin_dir), argv_prefix=("probe", "serve"))
    policy = HostToolPolicy([tool], environ=environment)
    executor = executor_for(policy=policy, store=store, tmp_path=tmp_path, environment=environment)

    with pytest.raises(HostToolPrefixMismatchError):
        await executor.execute(["probe", "serve-other"])

    assert forbidden_spawn == []
    assert await store.list_host_tool_invocations("run-1") == []


async def test_empty_host_tools_refuses_everything(
    tmp_path: Path,
    store: OrchidSQLiteCodingStore,
    forbidden_spawn: list[tuple[object, ...]],
) -> None:
    environment = {"PATH": str(tmp_path)}
    executor = executor_for(
        policy=HostToolPolicy((), environ=environment),
        store=store,
        tmp_path=tmp_path,
        environment=environment,
    )

    with pytest.raises(HostToolNotDeclaredError):
        await executor.execute(["python", "-V"])

    assert forbidden_spawn == []
    assert await store.list_host_tool_invocations("run-1") == []


async def test_requires_approval_without_a_hook_is_refused(
    tmp_path: Path,
    store: OrchidSQLiteCodingStore,
    forbidden_spawn: list[tuple[object, ...]],
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    environment = {"PATH": str(bin_dir)}
    tool = make_tool(make_executable(bin_dir), requires_approval=True)
    executor = executor_for(
        policy=HostToolPolicy([tool], environ=environment),
        store=store,
        tmp_path=tmp_path,
        environment=environment,
    )

    with pytest.raises(HostToolApprovalDeniedError) as excinfo:
        await executor.execute(["probe"])

    assert excinfo.value.code == "host_tool_approval_denied"
    assert excinfo.value.request is not None
    assert excinfo.value.request.tool == "probe"
    assert forbidden_spawn == []
    assert await store.list_host_tool_invocations("run-1") == []


async def test_an_approval_hook_receives_the_request_and_the_approver_is_audited(
    tmp_path: Path,
    store: OrchidSQLiteCodingStore,
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    executable = make_executable(bin_dir)
    environment = {"PATH": str(bin_dir)}
    tool = make_tool(executable, requires_approval=True)
    seen: list[HostToolApprovalRequest] = []

    async def approve(request: HostToolApprovalRequest) -> HostToolApproval:
        seen.append(request)
        return HostToolApproval(approved=True, approver="alice")

    executor = executor_for(
        policy=HostToolPolicy([tool], environ=environment),
        store=store,
        tmp_path=tmp_path,
        environment=environment,
        approval_hook=approve,
    )

    result = await executor.execute(["probe", "approved"])

    assert result.exit_code == 3
    assert len(seen) == 1
    request = seen[0]
    assert request.run_id == "run-1"
    assert request.tool == "probe"
    assert request.argv == result.argv
    assert request.executable == executable.resolve()
    assert request.cwd == (tmp_path / "repository").resolve()
    assert request.timeout_seconds == 300.0

    rows = await store.list_host_tool_invocations("run-1")
    assert rows[0].approver == "alice"


async def test_a_synchronous_boolean_hook_is_accepted(
    tmp_path: Path,
    store: OrchidSQLiteCodingStore,
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    environment = {"PATH": str(bin_dir)}
    tool = make_tool(make_executable(bin_dir), requires_approval=True)
    executor = executor_for(
        policy=HostToolPolicy([tool], environ=environment),
        store=store,
        tmp_path=tmp_path,
        environment=environment,
        approval_hook=lambda request: True,
    )

    result = await executor.execute(["probe"])

    assert result.exit_code == 3
    rows = await store.list_host_tool_invocations("run-1")
    assert rows[0].approver is None


async def test_a_denied_approval_does_not_spawn(
    tmp_path: Path,
    store: OrchidSQLiteCodingStore,
    forbidden_spawn: list[tuple[object, ...]],
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    environment = {"PATH": str(bin_dir)}
    tool = make_tool(make_executable(bin_dir), requires_approval=True)

    async def deny(request: HostToolApprovalRequest) -> HostToolApproval:
        return HostToolApproval(approved=False, feedback="not on this run")

    executor = executor_for(
        policy=HostToolPolicy([tool], environ=environment),
        store=store,
        tmp_path=tmp_path,
        environment=environment,
        approval_hook=deny,
    )

    with pytest.raises(HostToolApprovalDeniedError) as excinfo:
        await executor.execute(["probe"])

    assert excinfo.value.feedback == "not on this run"
    assert forbidden_spawn == []
    assert await store.list_host_tool_invocations("run-1") == []


async def test_a_tool_without_approval_does_not_call_the_hook(
    tmp_path: Path,
    store: OrchidSQLiteCodingStore,
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    environment = {"PATH": str(bin_dir)}
    calls = 0

    def hook(request: HostToolApprovalRequest) -> bool:
        nonlocal calls
        calls += 1
        return True

    executor = executor_for(
        policy=HostToolPolicy([make_tool(make_executable(bin_dir), requires_approval=False)], environ=environment),
        store=store,
        tmp_path=tmp_path,
        environment=environment,
        approval_hook=hook,
    )

    await executor.execute(["probe"])

    assert calls == 0


async def test_a_changed_binary_is_disabled_at_first_use(
    tmp_path: Path,
    store: OrchidSQLiteCodingStore,
    forbidden_spawn: list[tuple[object, ...]],
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    executable = make_executable(bin_dir)
    environment = {"PATH": str(bin_dir)}
    policy = HostToolPolicy([make_tool(executable)], environ=environment)
    executor = executor_for(policy=policy, store=store, tmp_path=tmp_path, environment=environment)

    with executable.open("ab") as handle:
        handle.write(b"\n# replaced before the first invocation\n")

    with pytest.raises(HostToolHashMismatchError):
        await executor.execute(["probe"])
    with pytest.raises(HostToolHashMismatchError):
        await executor.execute(["probe"])

    assert forbidden_spawn == []
    assert not policy.is_enabled("probe")
    assert await store.list_host_tool_invocations("run-1") == []


async def test_cancelling_the_call_kills_the_host_process(
    tmp_path: Path,
    store: OrchidSQLiteCodingStore,
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    executable = make_executable(bin_dir, body="import time\ntime.sleep(30)\n")
    environment = {"PATH": str(bin_dir)}
    executor = executor_for(
        policy=HostToolPolicy([make_tool(executable, timeout_seconds=60)], environ=environment),
        store=store,
        tmp_path=tmp_path,
        environment=environment,
    )

    task = asyncio.create_task(executor.execute(["probe"]))
    await asyncio.sleep(0.25)
    started = time.monotonic()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert time.monotonic() - started < 5


async def test_a_timeout_terminates_the_process_and_still_writes_the_audit_row(
    tmp_path: Path,
    store: OrchidSQLiteCodingStore,
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    executable = make_executable(bin_dir, body="import time\ntime.sleep(30)\n")
    environment = {"PATH": str(bin_dir)}
    tool = make_tool(executable, timeout_seconds=1)
    executor = executor_for(
        policy=HostToolPolicy([tool], environ=environment),
        store=store,
        tmp_path=tmp_path,
        environment=environment,
    )

    started = time.monotonic()
    with pytest.raises(HostToolTimeoutError) as excinfo:
        await executor.execute(["probe"])
    elapsed = time.monotonic() - started

    error = excinfo.value
    assert error.timeout_seconds == 1.0
    assert error.result.timed_out is True
    assert error.result.duration_ms >= 900
    assert elapsed < 10

    rows = await store.list_host_tool_invocations("run-1")
    assert len(rows) == 1
    assert rows[0].exit_code == error.result.exit_code
    assert rows[0].duration_ms == error.result.duration_ms


async def test_a_missing_worktree_is_refused_before_spawn(
    tmp_path: Path,
    store: OrchidSQLiteCodingStore,
    forbidden_spawn: list[tuple[object, ...]],
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    environment = {"PATH": str(bin_dir)}
    tool = make_tool(make_executable(bin_dir), cwd="worktree")
    executor = HostToolExecutor(
        policy=HostToolPolicy([tool], environ=environment),
        store=store,
        run_id="run-1",
        repository=tmp_path / "repository",
        worktree=tmp_path / "missing-worktree",
        environ=environment,
    )

    with pytest.raises(HostToolUnavailableError) as excinfo:
        await executor.execute(["probe"])

    assert "not a directory" in str(excinfo.value)
    assert forbidden_spawn == []
    assert await store.list_host_tool_invocations("run-1") == []


async def test_a_spawn_failure_is_a_typed_unavailable_error(
    tmp_path: Path,
    store: OrchidSQLiteCodingStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    environment = {"PATH": str(bin_dir)}
    executor = executor_for(
        policy=HostToolPolicy([make_tool(make_executable(bin_dir))], environ=environment),
        store=store,
        tmp_path=tmp_path,
        environment=environment,
    )

    async def missing(*args: object, **kwargs: object) -> None:
        raise FileNotFoundError("the binary vanished after verification")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", missing)

    with pytest.raises(HostToolUnavailableError) as excinfo:
        await executor.execute(["probe"])

    assert "could not start" in str(excinfo.value)
    assert await store.list_host_tool_invocations("run-1") == []


def test_the_executor_requires_a_run_id(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="run id"):
        HostToolExecutor(
            policy=HostToolPolicy(()),
            store=object(),  # type: ignore[arg-type]
            run_id="",
            repository=tmp_path,
            worktree=tmp_path,
        )


def test_the_executor_rejects_a_non_callable_approval_hook(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="approval_hook"):
        HostToolExecutor(
            policy=HostToolPolicy(()),
            store=object(),  # type: ignore[arg-type]
            run_id="run-1",
            repository=tmp_path,
            worktree=tmp_path,
            approval_hook=object(),  # type: ignore[arg-type]
        )
