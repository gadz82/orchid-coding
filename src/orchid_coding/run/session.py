"""The coding run session: lifecycle, ordering, deadline and cancellation.

The session is the in-memory owner of one run. It reads and writes only
:class:`OrchidCodingStore`; it never enters the LangGraph chat graph and never
touches a checkpoint. The workspace, executor, planner, clock and budget counter
are injected so the lifecycle can be tested without git, Docker or a model.

Every task is persisted before and after its executor attempt. A committed task
is never executed again; a resume starts at the first uncommitted task. On every
terminal stop the session snapshots the worktree diff and stores the run outcome
on the last task row, because the v0 run table has no payload column and the
partial diff must survive a process exit.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, ClassVar, Literal, Protocol

from ..store.base import CodingRun, OrchidCodingStore
from ..workspace.workspace import OrchidWorkspace
from .scheduler import Scheduler
from .task import CodingTaskSpec, RunTask, TaskOutcome

__all__ = [
    "BudgetCounter",
    "BudgetSnapshot",
    "CancellationToken",
    "Clock",
    "CodingRunResult",
    "DeadlineExceeded",
    "NullBudgetCounter",
    "OrchidCodingRun",
    "RunCancelled",
    "RunContext",
    "RunError",
    "RunExecutionError",
    "RunNotFoundError",
    "RunNotResumableError",
    "RunStateError",
    "RunStatus",
    "SystemClock",
    "TaskExecutor",
    "TaskPlanner",
    "WorkspacePort",
    "WorkspaceSnapshot",
]

RunStatus = Literal["pending", "running", "completed", "partial", "failed", "aborted", "paused"]
_CANCEL_NOOP_STATUSES: frozenset[str] = frozenset({"completed", "partial", "failed", "aborted"})
_RUN_STATUSES: frozenset[str] = frozenset({"pending", "running", "completed", "partial", "failed", "aborted", "paused"})
_RESERVED_RUN_STATE = "run"


class RunError(RuntimeError):
    """A run-session failure with a stable machine code."""

    code: ClassVar[str] = "run_error"


class RunNotFoundError(RunError):
    """The store has no run row for the requested id."""

    code = "run_not_found"


class RunStateError(RunError):
    """The requested lifecycle step is not valid for the current run state."""

    code = "invalid_run_state"


class RunNotResumableError(RunStateError):
    """The run cannot continue from its stored tasks."""

    code = "run_not_resumable"


class RunExecutionError(RunError):
    """The executor failed for a reason the session does not model."""

    code = "internal_error"


class DeadlineExceeded(RunError):
    """Raised by an executor when the run deadline passed between tool calls."""

    code = "deadline_exceeded"


class RunCancelled(RunError):
    """Raised by an executor when the run's cancellation token was observed."""

    code = "run_cancelled"


class Clock(Protocol):
    """The only source of time in the run session."""

    def now(self) -> datetime:
        """Return an aware UTC datetime."""


class SystemClock:
    """Wall-clock implementation; tests inject a controllable clock."""

    def now(self) -> datetime:
        return datetime.now(UTC)


class CancellationToken:
    """One-shot cancellation flag shared by the session and the executor."""

    __slots__ = ("_cancelled",)

    def __init__(self) -> None:
        self._cancelled = False

    @property
    def cancelled(self) -> bool:
        return self._cancelled

    def cancel(self) -> None:
        self._cancelled = True

    def check(self) -> None:
        """Raise :class:`RunCancelled` when cancellation was requested."""

        if self._cancelled:
            raise RunCancelled("run cancelled")


@dataclass(frozen=True, slots=True)
class BudgetSnapshot:
    """The quota component's contribution to run aggregation."""

    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    exhausted: bool = False

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens


class BudgetCounter(Protocol):
    """Port implemented by the quota ledger in P-013."""

    async def snapshot(self) -> BudgetSnapshot:
        """Return the run's current usage and whether no further call may start."""


class NullBudgetCounter:
    """Default counter for tests and for runs without a quota ledger."""

    async def snapshot(self) -> BudgetSnapshot:
        return BudgetSnapshot()


@dataclass(frozen=True, slots=True)
class WorkspaceSnapshot:
    """The reviewable state of the worktree at one instant."""

    diff: str = ""
    head_sha: str | None = None


class WorkspacePort(Protocol):
    """The worktree operations the session needs; the facade adapts :class:`WorkspaceGit`.

    ``load`` re-attaches to an existing worktree on resume and must fail with a
    ``workspace_lost``-coded error rather than silently recreating it.
    """

    def create(self, run_id: str) -> OrchidWorkspace:
        """Create the run worktree and return its immutable handle."""

    def load(self, run: CodingRun) -> OrchidWorkspace:
        """Re-attach to the worktree recorded by a previous attempt."""

    def snapshot(self, workspace: OrchidWorkspace) -> WorkspaceSnapshot:
        """Capture the tracked diff against the base sha and the current head."""


@dataclass(frozen=True, slots=True)
class RunContext:
    """What an executor or planner may read for the current attempt."""

    run_id: str
    request: CodingTaskSpec
    workspace: OrchidWorkspace
    deadline_at: datetime
    cancellation: CancellationToken
    cancel_poll_seconds: float
    budget: BudgetCounter
    feedback: str | None = None


class TaskExecutor(Protocol):
    """Port implemented by the orchestrator in P-014."""

    async def execute(self, task: RunTask, context: RunContext) -> TaskOutcome:
        """Run one task to a committed, failed or paused outcome."""

    async def dispose(self) -> None:
        """Release the executor's sandbox; called on every terminal stop."""


class TaskPlanner(Protocol):
    """Port for the one planning call that decomposes the run's request."""

    async def plan(self, context: RunContext) -> Sequence[CodingTaskSpec]:
        """Return the ordered task list; called once per plan, never per task.

        The session orders and persists the returned specs, so the planner must
        not write task rows itself.
        """


@dataclass(frozen=True, slots=True)
class CodingRunResult:
    """The run's public result; ``status`` is a terminal outcome after ``start``/``resume``."""

    run_id: str
    status: RunStatus
    branch: str | None
    base_sha: str | None
    head_sha: str | None
    tasks: tuple[RunTask, ...]
    diff: str = ""
    diff_stat: str = ""
    budget: BudgetSnapshot = field(default_factory=BudgetSnapshot)
    usage: Mapping[str, Any] = field(default_factory=dict)
    approvals: tuple[Mapping[str, Any], ...] = ()
    report_path: Path | None = None
    detail: str | None = None
    approval_id: str | None = None
    last_committed_task_id: str | None = None


@dataclass(frozen=True, slots=True)
class _StoredRunState:
    """The part of a terminal outcome the run table cannot hold."""

    last_committed_task_id: str | None = None
    diff: str = ""
    diff_stat: str = ""
    head_sha: str | None = None
    detail: str | None = None
    approval_id: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> _StoredRunState:
        return cls(
            last_committed_task_id=_optional_str(data.get("last_committed_task_id")),
            diff=_optional_str(data.get("diff")) or "",
            diff_stat=_optional_str(data.get("diff_stat")) or "",
            head_sha=_optional_str(data.get("head_sha")),
            detail=_optional_str(data.get("detail")),
            approval_id=_optional_str(data.get("approval_id")),
        )


class OrchidCodingRun:
    """Own one coding run from workspace creation to a terminal status."""

    def __init__(
        self,
        *,
        run_id: str,
        spec: CodingTaskSpec,
        store: OrchidCodingStore,
        workspace: WorkspacePort,
        executor: TaskExecutor,
        clock: Clock | None = None,
        planner: TaskPlanner | None = None,
        budget: BudgetCounter | None = None,
        max_tasks: int = 12,
        deadline_minutes: int = 90,
        cancel_poll_seconds: float = 2.0,
        config_hash: str | None = None,
    ) -> None:
        if not run_id or not run_id.strip():
            raise RunStateError("run_id must be non-empty")
        if max_tasks < 1:
            raise RunStateError("max_tasks must be positive")
        if deadline_minutes < 1:
            raise RunStateError("deadline_minutes must be positive")
        if cancel_poll_seconds <= 0:
            raise RunStateError("cancel_poll_seconds must be positive")
        self._run_id = run_id
        self._spec = spec
        self._store = store
        self._workspace = workspace
        self._executor = executor
        self._clock = clock or SystemClock()
        self._planner = planner
        self._budget = budget or NullBudgetCounter()
        self._deadline = timedelta(minutes=deadline_minutes)
        self._cancel_poll_seconds = cancel_poll_seconds
        self._config_hash = config_hash
        self._scheduler = Scheduler(max_tasks=max_tasks)
        self._cancellation = CancellationToken()
        self._workspace_handle: OrchidWorkspace | None = None
        self._feedback: str | None = None
        self._active = False

    @property
    def run_id(self) -> str:
        return self._run_id

    @property
    def cancellation(self) -> CancellationToken:
        return self._cancellation

    async def start(self, *, tasks: Sequence[CodingTaskSpec] | None = None) -> CodingRunResult:
        """Create the workspace and run row, then execute the plan.

        ``tasks`` is the facade's explicit plan; when omitted, the injected
        planner is called once. A run without a planner executes its own spec as
        a single task, so the session is useful before the roles exist.
        """

        if await self._store.get_run(self._run_id) is not None:
            raise RunStateError(f"run {self._run_id} already exists")
        started = self._now()
        workspace = self._workspace.create(self._run_id)
        self._workspace_handle = workspace
        run = CodingRun(
            id=self._run_id,
            goal=self._spec.goal,
            status="running",
            workspace_path=str(workspace.root),
            created_at=_iso(started),
            updated_at=_iso(started),
            base_ref=workspace.base_ref,
            base_sha=workspace.base_sha,
            branch=workspace.branch,
            config_hash=self._config_hash,
            started_at=_iso(started),
        )
        await self._store.create_run(run)
        context = self._context(workspace, deadline_at=started + self._deadline)
        try:
            specs = list(tasks) if tasks is not None else list(await self._request_plan(context))
            planned = self._build_tasks(specs, at=started)
            await self._persist_plan(planned)
        except Exception as exc:
            await self._abandon_start(exc)
            raise
        return await self._execute(planned, context, run)

    async def resume(
        self,
        *,
        workspace: OrchidWorkspace | None = None,
        feedback: str | None = None,
    ) -> CodingRunResult:
        """Continue at the first uncommitted task; committed tasks are never rerun.

        The deadline restarts for this attempt: a run that paused for a human
        must not abort immediately because the original attempt was a day ago.
        """

        run = await self._store.get_run(self._run_id)
        if run is None:
            raise RunNotFoundError(f"coding run {self._run_id} was not found")
        if run.status == "completed":
            return await self.status()
        if run.status == "failed":
            raise RunNotResumableError(f"coding run {self._run_id} failed and is not resumable")
        stored = await self._store.list_tasks(self._run_id)
        if not stored:
            raise RunNotResumableError(f"coding run {self._run_id} has no stored tasks to resume")
        tasks = tuple(RunTask.from_stored(task) for task in stored)
        failed = [task.id for task in tasks if task.status == "failed"]
        if failed:
            raise RunNotResumableError(f"coding run {self._run_id} has failed task(s): {', '.join(failed)}")

        handle = workspace or self._workspace_handle
        if handle is None:
            handle = self._workspace.load(run)
        self._workspace_handle = handle
        self._feedback = feedback
        self._cancellation = CancellationToken()
        now = self._now()
        run = await self._store.update_run(self._run_id, at=_iso(now), status="running", finished_at=None)
        context = self._context(handle, deadline_at=now + self._deadline)
        return await self._execute(tasks, context, run)

    async def cancel(self) -> None:
        """Request cancellation; an active run stops at its next check.

        When no execution loop is active in this process, the stored run is
        marked aborted here so the CLI abort path is honest even after a restart.
        """

        self._cancellation.cancel()
        if self._active:
            return
        run = await self._store.get_run(self._run_id)
        if run is None:
            raise RunNotFoundError(f"coding run {self._run_id} was not found")
        if run.status in _CANCEL_NOOP_STATUSES:
            return
        handle = self._workspace_handle
        detail = "run cancelled"
        if handle is None:
            try:
                handle = self._workspace.load(run)
            except Exception as exc:  # noqa: BLE001 - cancellation must be recorded even when reattach fails
                detail = _join_detail(detail, f"workspace unavailable: {exc}")
        snapshot, snapshot_error = await self._snapshot(handle)
        detail = _join_detail(detail, snapshot_error)
        tasks = tuple(RunTask.from_stored(task) for task in await self._store.list_tasks(self._run_id))
        state = _StoredRunState(
            last_committed_task_id=_last_committed(tasks),
            diff=snapshot.diff,
            diff_stat=_diff_stat(snapshot.diff),
            head_sha=snapshot.head_sha,
            detail=detail,
        )
        await self._persist_outcome("aborted", state, tasks, self._now())

    async def status(self) -> CodingRunResult:
        """Read the durable state without creating a workspace or calling the executor."""

        run = await self._store.get_run(self._run_id)
        if run is None:
            raise RunNotFoundError(f"coding run {self._run_id} was not found")
        stored = await self._store.list_tasks(self._run_id)
        tasks = tuple(RunTask.from_stored(task) for task in stored)
        state = _read_run_state(tasks)
        budget = await self._budget.snapshot()
        return self._result(_as_run_status(run.status), tasks, state, budget, run)

    async def _request_plan(self, context: RunContext) -> Sequence[CodingTaskSpec]:
        if self._planner is None:
            return (self._spec,)
        return await self._planner.plan(context)

    def _build_tasks(self, specs: Sequence[CodingTaskSpec], *, at: datetime) -> tuple[RunTask, ...]:
        if not specs:
            raise RunStateError("the plan contains no tasks")
        tasks: list[RunTask] = []
        for sequence, spec in enumerate(specs, start=1):
            dependencies = tuple(_task_id(self._run_id, dependency) for dependency in spec.depends_on)
            if any(dependency < 1 or dependency > len(specs) for dependency in spec.depends_on):
                raise RunStateError(
                    f"task {sequence} depends on a sequence outside the plan; the plan has {len(specs)} task(s)"
                )
            task = RunTask.create(
                task_id=_task_id(self._run_id, sequence),
                run_id=self._run_id,
                sequence=sequence,
                goal=spec.goal,
                acceptance=spec.acceptance,
                target_paths=spec.target_paths,
                constraints=spec.constraints,
                depends_on=dependencies,
                created_at=at,
            )
            tasks.append(task.plan(at=at))
        return self._scheduler.order(tasks)

    async def _persist_plan(self, tasks: Sequence[RunTask]) -> None:
        for task in tasks:
            await self._store.create_task(task.to_store())

    async def _execute(
        self,
        tasks: Sequence[RunTask],
        context: RunContext,
        run: CodingRun,
    ) -> CodingRunResult:
        state = {task.id: task for task in tasks}
        stop = "completed"
        detail: str | None = None
        approval_id: str | None = None
        error: BaseException | None = None
        self._active = True
        try:
            try:
                while True:
                    if self._cancellation.cancelled:
                        stop, detail = "cancelled", "run cancelled"
                        break
                    if self._now() >= context.deadline_at:
                        stop, detail = "deadline", "deadline exceeded"
                        break
                    budget = await self._budget.snapshot()
                    if budget.exhausted:
                        stop, detail = "paused", "budget exhausted"
                        break
                    task = self._scheduler.next_task(tuple(state.values()))
                    if task is None:
                        break
                    if task.status in {"editing", "verifying"}:
                        task = task.reset_for_resume(at=self._now())
                    if task.status == "pending":
                        task = task.plan(at=self._now())
                    task = task.begin_attempt(started_at=self._now())
                    state[task.id] = task
                    await self._save_task(task)
                    task_context = replace(context, feedback=self._feedback)
                    self._feedback = None
                    try:
                        outcome = await self._executor.execute(task, task_context)
                        if not isinstance(outcome, TaskOutcome):
                            raise TypeError(f"executor returned {type(outcome).__name__}, expected TaskOutcome")
                    except RunCancelled:
                        task = task.cancel_attempt(at=self._now(), detail="run cancelled")
                        state[task.id] = task
                        await self._save_task(task)
                        stop, detail = "cancelled", "run cancelled"
                        break
                    except DeadlineExceeded:
                        task = task.cancel_attempt(at=self._now(), detail="deadline exceeded")
                        state[task.id] = task
                        await self._save_task(task)
                        stop, detail = "deadline", "deadline exceeded"
                        break
                    except Exception as exc:  # noqa: BLE001 - executor defects are persisted and re-raised typed
                        message = f"internal_error: {type(exc).__name__}: {exc}"
                        task = task.fail(at=self._now(), detail=message)
                        state[task.id] = task
                        await self._save_task(task)
                        stop, detail, error = "error", message, exc
                        break
                    now = self._now()
                    if outcome.status == "committed":
                        if task.status == "editing":
                            task = task.begin_verifying(at=now)
                        task = task.commit(
                            at=now,
                            verifier_verdict=outcome.verifier_verdict,
                            payload=outcome.payload,
                        )
                    elif outcome.status == "failed":
                        task = task.fail(
                            at=now,
                            detail=outcome.detail,
                            verifier_verdict=outcome.verifier_verdict,
                            payload=outcome.payload,
                        )
                        stop = "failed"
                        detail = outcome.detail or f"task {task.id} failed"
                    else:
                        task = task.pause(
                            at=now,
                            detail=outcome.detail,
                            verifier_verdict=outcome.verifier_verdict,
                            payload=outcome.payload,
                        )
                        stop = "paused"
                        detail = outcome.detail
                        approval_id = outcome.approval_id
                    state[task.id] = task
                    await self._save_task(task)
                    if self._cancellation.cancelled:
                        stop, detail = "cancelled", "run cancelled"
                        break
                    if stop != "completed":
                        break
            finally:
                dispose_error = await self._dispose_executor()
                if dispose_error is not None:
                    detail = _join_detail(detail, f"executor disposal failed: {dispose_error}")
                    if error is None:
                        error = dispose_error

            if self._cancellation.cancelled and stop != "cancelled":
                stop, detail = "cancelled", "run cancelled"
            final_tasks = self._scheduler.order(tuple(state.values()))
            status = _status_for(stop, final_tasks)
            if status == "failed" and detail is None and stop == "completed":
                detail = "no runnable task remained"
            snapshot, snapshot_error = await self._snapshot(self._workspace_handle)
            detail = _join_detail(detail, snapshot_error)
            if self._cancellation.cancelled and stop != "cancelled":
                stop, detail = "cancelled", "run cancelled"
                status = _status_for(stop, final_tasks)
            if stop in {"cancelled", "deadline"}:
                approval_id = None
            stored_state = _StoredRunState(
                last_committed_task_id=_last_committed(final_tasks),
                diff=snapshot.diff,
                diff_stat=_diff_stat(snapshot.diff),
                head_sha=snapshot.head_sha,
                detail=detail,
                approval_id=approval_id,
            )
            await self._persist_outcome(status, stored_state, final_tasks, self._now())
            budget = await self._budget.snapshot()
            result = self._result(status, final_tasks, stored_state, budget, run)
        finally:
            self._active = False
        if error is not None:
            raise RunExecutionError(detail or "run failed with an internal error") from error
        return result

    async def _save_task(self, task: RunTask) -> None:
        await self._store.update_task(
            task.id,
            at=task.updated_at,
            goal=task.goal,
            status=task.status,
            acceptance=task.acceptance,
            target_paths=task.target_paths,
            attempts=len(task.attempts),
            verifier_verdict=task.verifier_verdict,
            payload=task.payload_for_store(),
        )

    async def _persist_outcome(
        self,
        status: RunStatus,
        state: _StoredRunState,
        tasks: Sequence[RunTask],
        at: datetime,
    ) -> None:
        changes: dict[str, Any] = {"status": status, "finished_at": _iso(at)}
        if state.head_sha is not None:
            changes["head_sha"] = state.head_sha
        await self._store.update_run(self._run_id, at=_iso(at), **changes)
        if not tasks:
            return
        carrier = max(tasks, key=lambda task: task.sequence)
        payload = dict(carrier.payload)
        payload[_RESERVED_RUN_STATE] = state.as_dict()
        await self._store.update_task(carrier.id, at=_iso(at), payload=payload)

    async def _abandon_start(self, error: BaseException) -> None:
        # A start failure after the run row exists must not leave the row "running".
        at = self._now()
        state = _StoredRunState(detail=f"{type(error).__name__}: {error}")
        try:
            await self._persist_outcome("failed", state, (), at)
        except Exception:  # noqa: BLE001 - the start failure is the actionable one
            # The original failure is the actionable one; the store failure is secondary.
            return

    async def _snapshot(self, workspace: OrchidWorkspace | None) -> tuple[WorkspaceSnapshot, str | None]:
        if workspace is None:
            return WorkspaceSnapshot(), None
        try:
            return self._workspace.snapshot(workspace), None
        except Exception as exc:  # noqa: BLE001 - a lost diff is reported without hiding the outcome
            # Losing the diff must not hide the run outcome; the report explains it.
            return WorkspaceSnapshot(), f"workspace snapshot failed: {exc}"

    async def _dispose_executor(self) -> BaseException | None:
        try:
            await self._executor.dispose()
        except Exception as exc:  # noqa: BLE001 - disposal failure becomes a typed run error
            return exc
        return None

    def _context(self, workspace: OrchidWorkspace, *, deadline_at: datetime) -> RunContext:
        return RunContext(
            run_id=self._run_id,
            request=self._spec,
            workspace=workspace,
            deadline_at=deadline_at,
            cancellation=self._cancellation,
            cancel_poll_seconds=self._cancel_poll_seconds,
            budget=self._budget,
            feedback=self._feedback,
        )

    def _result(
        self,
        status: RunStatus,
        tasks: Sequence[RunTask],
        state: _StoredRunState,
        budget: BudgetSnapshot,
        run: CodingRun,
    ) -> CodingRunResult:
        return CodingRunResult(
            run_id=self._run_id,
            status=status,
            branch=run.branch,
            base_sha=run.base_sha,
            head_sha=state.head_sha or run.head_sha,
            tasks=tuple(tasks),
            diff=state.diff,
            diff_stat=state.diff_stat,
            budget=budget,
            report_path=Path(run.report_path) if run.report_path else None,
            detail=state.detail,
            approval_id=state.approval_id,
            last_committed_task_id=state.last_committed_task_id,
        )

    def _now(self) -> datetime:
        now = self._clock.now()
        if now.tzinfo is None:
            raise RunStateError("the injected clock must return an aware datetime")
        return now


def _task_id(run_id: str, sequence: int) -> str:
    return f"{run_id}-task-{sequence:03d}"


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


def _last_committed(tasks: Sequence[RunTask]) -> str | None:
    committed = [task for task in tasks if task.status == "committed"]
    if not committed:
        return None
    return max(committed, key=lambda task: task.sequence).id


def _read_run_state(tasks: Sequence[RunTask]) -> _StoredRunState:
    for task in sorted(tasks, key=lambda item: item.sequence, reverse=True):
        raw = task.payload.get(_RESERVED_RUN_STATE)
        if isinstance(raw, Mapping):
            return _StoredRunState.from_dict(raw)
    return _StoredRunState()


def _status_for(stop: str, tasks: Sequence[RunTask]) -> RunStatus:
    if stop in {"cancelled", "deadline"}:
        return "aborted"
    if stop == "paused":
        return "paused"
    committed = any(task.status == "committed" for task in tasks)
    if stop in {"failed", "error"}:
        return "partial" if committed else "failed"
    if tasks and all(task.status == "committed" for task in tasks):
        return "completed"
    return "partial" if committed else "failed"


def _diff_stat(diff: str) -> str:
    files = added = removed = 0
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            files += 1
        elif line.startswith("+") and not line.startswith("+++"):
            added += 1
        elif line.startswith("-") and not line.startswith("---"):
            removed += 1
    if not diff:
        return "no changes"
    return f"{files} file(s) changed, +{added} -{removed}"


def _join_detail(*parts: str | None) -> str | None:
    kept = [part for part in parts if part]
    return "; ".join(kept) if kept else None


def _optional_str(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _as_run_status(value: str) -> RunStatus:
    if value not in _RUN_STATUSES:
        raise RunStateError(f"unknown run status {value!r}; accepted: {', '.join(sorted(_RUN_STATUSES))}")
    return value  # type: ignore[return-value]
