"""Host tool execution and audit.

The executor is the only component that starts a host process. It uses
``asyncio.create_subprocess_exec`` so argv is never parsed by a shell: an
argument that looks like shell syntax stays one argument. Only the variables
named in the declaration's ``env_allowlist`` reach the child, so the whole
environment, and therefore provider keys, never does.

An approval is requested after the policy has verified the binary and before
the process exists. Every process that starts writes exactly one audit row,
including a process stopped at its timeout or by cancellation. Output is read
incrementally and capped per stream, and a killed process is drained with a
bounded grace period because a background child can keep the pipes open.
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

from ..sandbox.result import StreamCapture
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

_MAX_OUTPUT_BYTES = 200_000
_READ_CHUNK_BYTES = 64 * 1024
_DRAIN_GRACE_SECONDS = 1.0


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
    truncated: bool = False


# ORCHID-MEM: 01a26996-0161-7655-b683-5c5f993155e5 — Host tool executor: exec-form argv, bounded output, timeout and audit row.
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
        # The audit row and the child's cwd must never depend on the caller's cwd.
        self._repository = Path(repository).expanduser().resolve()
        self._worktree = Path(worktree).expanduser().resolve()
        self._environ = dict(policy.environ if environ is None else environ)
        self._approval_hook = approval_hook

    @property
    def policy(self) -> HostToolPolicy:
        return self._policy

    async def execute(self, argv: Sequence[str]) -> HostToolResult:
        """Run one allowlisted argv and append its audit row exactly once."""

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
        except (OSError, ValueError) as exc:
            raise HostToolUnavailableError(
                f"host tool {command.tool.name!r} could not start {command.executable}: {exc}",
                tool=command.tool.name,
            ) from exc

        stdout_capture = StreamCapture(_MAX_OUTPUT_BYTES)
        stderr_capture = StreamCapture(_MAX_OUTPUT_BYTES)
        readers = _start_readers(process, stdout_capture, stderr_capture)
        timed_out = False
        cancelled = False
        failure: BaseException | None = None
        ended = started
        try:
            try:
                await asyncio.wait_for(process.wait(), timeout=command.timeout_seconds)
            except TimeoutError:
                timed_out = True
                ended = time.monotonic()
                _terminate(process)
            else:
                ended = time.monotonic()
        except asyncio.CancelledError as exc:
            cancelled = True
            ended = time.monotonic()
            _terminate(process)
            failure = exc
        except Exception as exc:  # noqa: BLE001 - any post-spawn failure must still audit before it propagates
            ended = time.monotonic()
            _terminate(process)
            failure = exc
        finally:
            # One completion path for every post-spawn outcome; the shield keeps a
            # cancellation delivered during a normal wait from skipping the audit.
            completion = asyncio.ensure_future(
                self._finish(
                    process,
                    readers,
                    stdout_capture,
                    stderr_capture,
                    command,
                    cwd,
                    approver,
                    started,
                    ended,
                    timed_out=timed_out,
                    cancelled=cancelled,
                    best_effort_record=timed_out or cancelled or failure is not None,
                )
            )
            try:
                result = await asyncio.shield(completion)
            except asyncio.CancelledError:
                with contextlib.suppress(Exception, asyncio.CancelledError):
                    await completion
                raise
        if failure is not None:
            raise failure
        if timed_out:
            raise HostToolTimeoutError(command.tool.name, command.timeout_seconds, result)
        return result

    async def _finish(
        self,
        process: asyncio.subprocess.Process,
        readers: Sequence[asyncio.Task[None]],
        stdout_capture: StreamCapture,
        stderr_capture: StreamCapture,
        command: HostToolCommand,
        cwd: Path,
        approver: str | None,
        started: float,
        ended: float,
        *,
        timed_out: bool,
        cancelled: bool,
        best_effort_record: bool,
    ) -> HostToolResult:
        try:
            await _drain(process, readers)
        except Exception:
            if not best_effort_record:
                raise
        stdout, stdout_truncated = stdout_capture.render()
        stderr, stderr_truncated = stderr_capture.render()
        result = HostToolResult(
            tool=command.tool.name,
            argv=command.argv,
            cwd=str(cwd),
            exit_code=_reported_exit_code(process, timed_out=timed_out, cancelled=cancelled),
            duration_ms=max(0, round((ended - started) * 1000)),
            stdout=stdout,
            stderr=stderr,
            timed_out=timed_out,
            truncated=stdout_truncated or stderr_truncated,
        )
        if best_effort_record:
            with contextlib.suppress(Exception):
                await self._record(command, cwd, result, approver)
        else:
            await self._record(command, cwd, result, approver)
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
        elif isinstance(decision, bool):
            approved = decision
            approver = None
            feedback = None
        else:
            raise HostToolApprovalDeniedError(
                command.tool.name,
                reason=f"the approval hook returned {type(decision).__name__}, not bool or HostToolApproval",
                request=request,
            )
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


def _start_readers(
    process: asyncio.subprocess.Process,
    stdout_capture: StreamCapture,
    stderr_capture: StreamCapture,
) -> list[asyncio.Task[None]]:
    readers: list[asyncio.Task[None]] = []
    if process.stdout is not None:
        readers.append(asyncio.create_task(_read_stream(process.stdout, stdout_capture)))
    if process.stderr is not None:
        readers.append(asyncio.create_task(_read_stream(process.stderr, stderr_capture)))
    return readers


async def _read_stream(stream: asyncio.StreamReader, capture: StreamCapture) -> None:
    with contextlib.suppress(Exception):
        while True:
            chunk = await stream.read(_READ_CHUNK_BYTES)
            if not chunk:
                return
            capture.feed(chunk)


async def _drain(
    process: asyncio.subprocess.Process,
    readers: Sequence[asyncio.Task[None]],
) -> None:
    """Stop reading after a bounded grace; a background child may hold the pipes."""

    if readers:
        _, pending = await asyncio.wait(readers, timeout=_DRAIN_GRACE_SECONDS)
        if pending:
            _close_transport(process)
            for task in pending:
                task.cancel()
        await asyncio.gather(*readers, return_exceptions=True)
    if process.returncode is None:
        try:
            await asyncio.wait_for(process.wait(), timeout=_DRAIN_GRACE_SECONDS)
        except TimeoutError:
            _close_transport(process)
            with contextlib.suppress(Exception):
                await asyncio.wait_for(process.wait(), timeout=_DRAIN_GRACE_SECONDS)


def _close_transport(process: asyncio.subprocess.Process) -> None:
    # Closing the subprocess transport closes both pipe transports, so a reader
    # blocked on a descendant's inherited pipe gets EOF instead of hanging.
    transport = getattr(process, "_transport", None)
    if transport is not None:
        with contextlib.suppress(Exception):
            transport.close()
        return
    for stream in (process.stdout, process.stderr):
        pipe = getattr(stream, "_transport", None) if stream is not None else None
        if pipe is not None:
            with contextlib.suppress(Exception):
                pipe.close()


def _process_options() -> dict[str, object]:
    # A new session makes the process group killable when a tool spawns children.
    return {"start_new_session": True} if os.name == "posix" else {}


def _terminate(process: asyncio.subprocess.Process) -> None:
    if os.name == "posix":
        try:
            # The pid remains the pgid after the leader is reaped; members may
            # still be alive, so killpg must run even when returncode is set.
            os.killpg(process.pid, signal.SIGKILL)
            return
        except ProcessLookupError:
            return
        except OSError:
            pass
    if process.returncode is None:
        try:
            process.kill()
        except ProcessLookupError:
            pass


def _reported_exit_code(
    process: asyncio.subprocess.Process,
    *,
    timed_out: bool,
    cancelled: bool,
) -> int:
    if timed_out or cancelled:
        return -9
    return process.returncode if process.returncode is not None else -1


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")
