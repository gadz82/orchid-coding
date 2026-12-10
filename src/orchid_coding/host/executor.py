"""Host tool execution and audit.

The executor is the only component that starts a host process. It uses
``asyncio.create_subprocess_exec`` so argv is never parsed by a shell: an
argument that looks like shell syntax stays one argument. Only the variables
named in the declaration's ``env_allowlist`` reach the child, so the whole
environment, and therefore provider keys, never does.

An approval is requested after the policy has verified the binary and before
the process exists. Every process that starts writes one audit row, including a
process stopped at its timeout.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import os
import signal
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import ClassVar

from ..store.base import HostToolInvocation, OrchidCodingStore
from .policy import HostToolCommand, HostToolError, HostToolPolicy, HostToolUnavailableError

__all__ = [
    "ApprovalHook",
    "HostToolApproval",
    "HostToolApprovalDeniedError",
    "HostToolApprovalRequest",
    "HostToolExecutor",
    "HostToolResult",
    "HostToolTimeoutError",
]


@dataclass(frozen=True, slots=True)
class HostToolApprovalRequest:
    """What the operator is asked to approve before a process is spawned."""

    run_id: str
    tool: str
    argv: tuple[str, ...]
    executable: Path
    cwd: Path
    timeout_seconds: float


@dataclass(frozen=True, slots=True)
class HostToolApproval:
    """The hook's answer; a plain ``bool`` is accepted as ``approved`` too."""

    approved: bool
    approver: str | None = None
    feedback: str | None = None


ApprovalDecision = HostToolApproval | bool
ApprovalHook = Callable[[HostToolApprovalRequest], ApprovalDecision | Awaitable[ApprovalDecision]]


class HostToolApprovalDeniedError(HostToolError):
    """A tool declared ``requires_approval`` had no approval or was denied."""

    code: ClassVar[str] = "host_tool_approval_denied"

    def __init__(
        self,
        tool: str,
        *,
        reason: str,
        request: HostToolApprovalRequest | None = None,
        feedback: str | None = None,
    ) -> None:
        self.request = request
        self.feedback = feedback
        super().__init__(f"host tool {tool!r} requires approval: {reason}", tool=tool)


class HostToolTimeoutError(HostToolError):
    """The process exceeded the declared timeout and was terminated."""

    code: ClassVar[str] = "host_tool_timeout"

    def __init__(self, tool: str, timeout_seconds: float, result: HostToolResult) -> None:
        self.timeout_seconds = timeout_seconds
        self.result = result
        super().__init__(
            f"host tool {tool!r} did not finish within {timeout_seconds:g}s; the process was terminated",
            tool=tool,
        )


@dataclass(frozen=True, slots=True)
class HostToolResult:
    """What one host invocation produced, including the argv that actually ran."""

    tool: str
    argv: tuple[str, ...]
    cwd: str
    exit_code: int
    duration_ms: int
    stdout: str
    stderr: str
    timed_out: bool = False


class HostToolExecutor:
    """Runs declared host tools with cwd choice, timeout, env allowlist and audit."""

    def __init__(
        self,
        *,
        policy: HostToolPolicy,
        store: OrchidCodingStore,
        run_id: str,
        repository: str | Path,
        worktree: str | Path,
        environ: Mapping[str, str] | None = None,
        approval_hook: ApprovalHook | None = None,
    ) -> None:
        if not isinstance(run_id, str) or not run_id.strip():
            raise ValueError("host tool executor requires a non-empty run id")
        if approval_hook is not None and not callable(approval_hook):
            raise ValueError("host tool approval_hook must be callable")
        self._policy = policy
        self._store = store
        self._run_id = run_id
        self._repository = Path(repository).expanduser()
        self._worktree = Path(worktree).expanduser()
        self._environ = dict(policy.environ if environ is None else environ)
        self._approval_hook = approval_hook

    @property
    def policy(self) -> HostToolPolicy:
        return self._policy

    async def execute(self, argv: Sequence[str]) -> HostToolResult:
        """Run one allowlisted argv and append its audit row before returning."""

        command = self._policy.resolve(argv)
        cwd = self._cwd_for(command)
        approver = await self._approve(command, cwd)
        environment = {name: self._environ[name] for name in command.tool.env_allowlist if name in self._environ}
        started = time.monotonic()
        try:
            process = await asyncio.create_subprocess_exec(
                *command.argv,
                cwd=str(cwd),
                env=environment,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                **_process_options(),
            )
        except OSError as exc:
            raise HostToolUnavailableError(
                f"host tool {command.tool.name!r} could not start {command.executable}: {exc}",
                tool=command.tool.name,
            ) from exc
        communicate = asyncio.ensure_future(process.communicate())
        timed_out = False
        try:
            stdout, stderr = await asyncio.wait_for(
                asyncio.shield(communicate),
                timeout=command.timeout_seconds,
            )
        except TimeoutError:
            timed_out = True
            _terminate(process)
            # The shielded task is still draining the pipes; killing the process
            # group lets it finish without waiting for grandchildren.
            stdout, stderr = await communicate
        except asyncio.CancelledError:
            # A cancelled run must not leave a trusted process running on the host.
            _terminate(process)
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await communicate
            raise
        duration_ms = max(0, round((time.monotonic() - started) * 1000))
        result = HostToolResult(
            tool=command.tool.name,
            argv=command.argv,
            cwd=str(cwd),
            exit_code=_exit_code(process.returncode),
            duration_ms=duration_ms,
            stdout=_decode(stdout),
            stderr=_decode(stderr),
            timed_out=timed_out,
        )
        await self._record(command, cwd, result, approver)
        if timed_out:
            raise HostToolTimeoutError(command.tool.name, command.timeout_seconds, result)
        return result

    def _cwd_for(self, command: HostToolCommand) -> Path:
        root = self._repository if command.cwd == "repository" else self._worktree
        if not root.is_dir():
            raise HostToolUnavailableError(
                f"host tool {command.tool.name!r} cwd {root} ({command.cwd}) is not a directory",
                tool=command.tool.name,
            )
        return root

    async def _approve(self, command: HostToolCommand, cwd: Path) -> str | None:
        if not command.tool.requires_approval:
            return None
        request = HostToolApprovalRequest(
            run_id=self._run_id,
            tool=command.tool.name,
            argv=command.argv,
            executable=command.executable,
            cwd=cwd,
            timeout_seconds=command.timeout_seconds,
        )
        if self._approval_hook is None:
            raise HostToolApprovalDeniedError(
                command.tool.name,
                reason="no approval hook is configured",
                request=request,
            )
        decision = self._approval_hook(request)
        if inspect.isawaitable(decision):
            decision = await decision
        if isinstance(decision, HostToolApproval):
            approved = decision.approved
            approver = decision.approver
            feedback = decision.feedback
        else:
            approved = bool(decision)
            approver = None
            feedback = None
        if not approved:
            raise HostToolApprovalDeniedError(
                command.tool.name,
                reason="the operator denied it",
                request=request,
                feedback=feedback,
            )
        return approver or None

    async def _record(
        self,
        command: HostToolCommand,
        cwd: Path,
        result: HostToolResult,
        approver: str | None,
    ) -> None:
        invocation = HostToolInvocation(
            id=uuid.uuid4().hex,
            run_id=self._run_id,
            tool=command.tool.name,
            argv=result.argv,
            cwd=str(cwd),
            invoked_at=_now(),
            exit_code=result.exit_code,
            duration_ms=result.duration_ms,
            approver=approver,
        )
        await self._store.record_host_tool_invocation(invocation)


def _process_options() -> dict[str, object]:
    # A new session makes the process group killable when a tool spawns children.
    return {"start_new_session": True} if os.name == "posix" else {}


def _terminate(process: asyncio.subprocess.Process) -> None:
    if process.returncode is not None:
        return
    if os.name == "posix":
        try:
            # start_new_session made the child its own group leader, so pid is pgid.
            os.killpg(process.pid, signal.SIGKILL)
            return
        except ProcessLookupError:
            return
        except OSError:
            pass
    try:
        process.kill()
    except ProcessLookupError:
        pass


def _exit_code(returncode: int | None) -> int:
    # A process that exists but has no return code has not ended; the caller only
    # builds a result after communicate() returned, so this is a defensive shape.
    return -1 if returncode is None else returncode


def _decode(data: bytes | None) -> str:
    return (data or b"").decode("utf-8", errors="replace")


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")
