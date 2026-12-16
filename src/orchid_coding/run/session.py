"""The coding run session: lifecycle, ordering, deadline and cancellation.

The session is the in-memory owner of one run. It reads and writes only
:class:`OrchidCodingStore`; it never enters the LangGraph chat graph and never
touches a checkpoint. The workspace, executor, planner, clock and budget counter
are injected so the lifecycle can be tested without git, Docker or a model, and
blocking workspace calls run in a worker thread.

Every task is persisted before and after its executor attempt. A committed task
is never executed again; a resume starts at the first uncommitted task. A run is
created in ``planning``, all tasks are persisted, and only then does it become
``running``: a crash between task inserts is not resumable as if the plan were
complete.

Terminal outcome ordering is deliberate. The carrier task payload (or the
run-outcome decision for a zero-task failure) is written first, then the run row.
A crash between the two leaves the run in its previous status; the next resume
validates the plan, clears stale run payload, and recomputes the worktree diff.
There is no cross-process lock; one live process owns a run at a time, and the
heartbeat/Bloom binding that enforces that is P-016's concern.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import socket
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, ClassVar, Literal, Protocol

from ..store.base import CodingDecision, CodingHeartbeat, CodingRun, CodingTask, OrchidCodingStore
from ..workspace.workspace import OrchidWorkspace
from .events import (
    DEFAULT_EVENT_RETENTION,
    RUN_ABORTED,
    RUN_CANCELLED,
    RUN_COMPLETED,
    RUN_DEADLINE,
    RUN_ERROR,
    RUN_FAILED,
    RUN_PARTIAL,
    RUN_PAUSED,
    RUN_RESUMED,
    RUN_STARTED,
    RunEventRecorder,
    run_event_payload,
)
from .scheduler import Scheduler, SchedulerError
from .task import CodingTaskSpec, RunTask, TaskOutcome, TaskStateError

__all__ = [
    "BudgetCounter",
    "BudgetSnapshot",
    "CallCeilingReached",
    "CancellationToken",
    "Clock",
    "CodingRunResult",
    "DeadlineExceeded",
    "FeedbackInvalidError",
    "FeedbackNotActiveError",
    "NullBudgetCounter",
    "OrchidCodingRun",
    "PauseRequested",
    "RunCancelled",
    "RunContext",
    "RunError",
    "RunExecutionError",
    "RunNotFoundError",
    "RunNotResumableError",
    "RunOutcome",
    "RunStateError",
    "RunStatus",
    "SystemClock",
    "TaskExecutor",
    "TaskPlanner",
    "WorkspacePort",
    "WorkspaceSnapshot",
]

RunOutcome = Literal["completed", "partial", "failed", "aborted", "paused"]
RunStatus = Literal["planning", "running", "completed", "partial", "failed", "aborted", "paused"]
_RUN_OUTCOMES: frozenset[str] = frozenset({"completed", "partial", "failed", "aborted", "paused"})
_STORED_RUN_STATUSES: frozenset[str] = frozenset({*_RUN_OUTCOMES, "pending", "planning", "running", "cancelled"})
_CANCEL_NOOP_STATUSES: frozenset[str] = frozenset({"completed", "partial", "failed", "aborted", "cancelled"})
_RESERVED_RUN_STATE = "run"
_RESERVED_REQUEST = "request"
_RUN_OUTCOME_POINT = "run_outcome"
_RUN_OUTCOME_PROVIDER = "(session)"
_MAX_STORED_DIFF_CHARS = 200_000
_TRUNCATED_DIFF_MARKER = "\n... [diff truncated] ...\n"
_LIFECYCLE_EVENT_TYPES: dict[str, str] = {
    "completed": RUN_COMPLETED,
    "partial": RUN_PARTIAL,
    "failed": RUN_FAILED,
    "paused": RUN_PAUSED,
    "aborted": RUN_ABORTED,
}


class FeedbackNotActiveError(RuntimeError):
    """No active task is available to receive typed feedback."""

    code = "feedback_not_active"


class FeedbackInvalidError(ValueError):
    """The typed feedback message is empty or not text."""

    code = "feedback_invalid"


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


class PauseRequested(RunError):
    """A role requests a human boundary without failing its task.

    The quota component raises :class:`CallCeilingReached` (a subclass) so the
    run session can turn the typed signal into a paused run and preserve the
    partial diff. The executor must not swallow it and return a failure.
    """

    code = "pause_required"

    def __init__(self, reason: str, *, approval_id: str | None = None) -> None:
        self.reason = reason
        self.approval_id = approval_id
        super().__init__(reason)


class CallCeilingReached(PauseRequested):
    """The per-task model-call ceiling was reached; P-013 raises this signal."""

    code = "call_ceiling_reached"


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
    ``workspace_lost``-coded error rather than silently recreating it. The
    session calls these blocking methods through ``asyncio.to_thread``.
    """

    def create(self, run_id: str) -> OrchidWorkspace:
        """Create the run worktree and return its immutable handle."""

    def load(self, run: CodingRun) -> OrchidWorkspace:
        """Re-attach to the worktree recorded by a previous attempt."""

    def snapshot(self, workspace: OrchidWorkspace) -> WorkspaceSnapshot:
        """Capture the tracked diff against the base sha and the current head."""

    def dispose(self, workspace: OrchidWorkspace) -> None:
        """Remove the worktree and keep its branch; a start failure owns this cleanup."""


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
    feedback_take: Callable[[], str | None] | None = None
    tenant_key: str | None = None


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
    """The run's public result.

    ``status`` is a terminal outcome after ``start``/``resume``; ``planning``
    and ``running`` are reported by a concurrent ``status()`` read. The public
    terminal vocabulary is ``completed | partial | failed | aborted | paused``.
    """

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

    def has_content(self) -> bool:
        return any(
            (
                self.last_committed_task_id,
                self.diff,
                self.diff_stat,
                self.head_sha,
                self.detail,
                self.approval_id,
            )
        )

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


# ORCHID-MEM: 01a26995-ffe0-79b2-959e-a41b77b3282b — Run session: planning, task ordering, persistence, deadline, cancellation and terminal status.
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
        tenant_key: str | None = None,
        live_feedback: bool = False,
        feedback_poll_seconds: float = 0.1,
        heartbeat_interval_seconds: float = 10.0,
        recorder: Any | None = None,
        event_recorder: Any | None = None,
        event_retention_limit: int = DEFAULT_EVENT_RETENTION,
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
        self._tenant_key = tenant_key
        self._live_feedback = live_feedback
        self._feedback_poll_seconds = feedback_poll_seconds
        self._heartbeat_interval_seconds = heartbeat_interval_seconds
        chosen_recorder = event_recorder if event_recorder is not None else recorder
        self._events = (
            chosen_recorder
            if chosen_recorder is not None
            else RunEventRecorder(store, retention_limit=event_retention_limit, clock=self._clock)
        )
        self._scheduler = Scheduler(max_tasks=max_tasks)
        self._cancellation = CancellationToken()
        self._workspace_handle: OrchidWorkspace | None = None
        self._resume_feedback: str | None = None
        self._feedback: str | None = None
        self._feedback_decision_ids: list[str] = []
        self._queued_feedback_ids: set[str] = set()
        self._active = False
        self._active_task_id: str | None = None
        self._seen_feedback_ids: set[str] = set()
        self._recorded_consumed: set[str] = set()
        self._marker_tasks: set[asyncio.Task[Any]] = set()
        self._live_stop: asyncio.Event | None = None
        self._live_tasks: list[asyncio.Task[Any]] = []

    @property
    def run_id(self) -> str:
        return self._run_id

    @property
    def cancellation(self) -> CancellationToken:
        return self._cancellation

    async def _emit_event(self, event_type: str, payload: Mapping[str, Any] | None = None) -> None:
        try:
            await self._events.emit(self._run_id, event_type, payload)
        except Exception:  # noqa: BLE001 - observability never changes the run outcome
            return

    async def start(self, *, tasks: Sequence[CodingTaskSpec] | None = None) -> CodingRunResult:
        """Create the workspace, plan, persist every task, then execute.

        The run is created in ``planning`` and only becomes ``running`` after
        the whole plan is durably inserted, so a crash between inserts cannot
        be mistaken for a complete plan. A start failure disposes the executor
        and removes the worktree it created, keeping the branch.
        """

        if await self._store.get_run(self._run_id) is not None:
            raise RunStateError(f"run {self._run_id} already exists")
        started = self._now()
        workspace = await asyncio.to_thread(self._workspace.create, self._run_id)
        self._workspace_handle = workspace
        persisted: CodingRun | None = None
        try:
            run = CodingRun(
                id=self._run_id,
                goal=self._spec.goal,
                status="planning",
                workspace_path=str(workspace.root),
                created_at=_iso(started),
                updated_at=_iso(started),
                base_ref=workspace.base_ref,
                base_sha=workspace.base_sha,
                branch=workspace.branch,
                config_hash=self._config_hash,
                tenant_key=self._tenant_key,
                started_at=_iso(started),
            )
            persisted = await self._store.create_run(run)
            await self._emit_event(RUN_STARTED, run_event_payload("running"))
            self._active = True
            self._start_live_channel()
            context = self._context(workspace, deadline_at=started + self._deadline)
            specs = list(tasks) if tasks is not None else list(await self._request_plan(context))
            planned = self._build_tasks(specs, at=started)
            await self._persist_plan(planned)
            run = await self._store.update_run(self._run_id, at=_iso(self._now()), status="running")
            persisted = run
        except asyncio.CancelledError:
            cleanup = asyncio.create_task(
                self._abandon_start(persisted, workspace, RunStateError("planning cancelled"))
            )
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                pass
            raise
        except PauseRequested as exc:
            return await self._planning_outcome(
                "paused",
                exc.reason,
                persisted,
                workspace,
                approval_id=exc.approval_id,
            )
        except RunCancelled as exc:
            return await self._planning_outcome(
                "aborted",
                str(exc),
                persisted,
                workspace,
                cleanup=True,
                event_type=RUN_CANCELLED,
            )
        except DeadlineExceeded as exc:
            await self._emit_event(RUN_DEADLINE, run_event_payload("aborted", detail=str(exc)))
            return await self._planning_outcome("aborted", str(exc), persisted, workspace, cleanup=True)
        except Exception as exc:
            await self._abandon_start(persisted, workspace, exc)
            raise
        try:
            return await self._run_guarded(planned, context, run, scheduler=self._scheduler)
        finally:
            self._active = False
            await self._stop_live_channel()

    async def _planning_outcome(
        self,
        status: RunOutcome,
        detail: str,
        run: CodingRun | None,
        workspace: OrchidWorkspace,
        *,
        approval_id: str | None = None,
        cleanup: bool = False,
        event_type: str | None = None,
    ) -> CodingRunResult:
        self._active = False
        await self._stop_live_channel()
        if run is None:
            await self._dispose_executor()
            await self._dispose_workspace(workspace)
            raise RunStateError("the run row was not created before planning stopped")
        dispose_error = await self._dispose_executor()
        if dispose_error is not None:
            detail = _join_detail(detail, f"executor disposal failed: {dispose_error}")
        if cleanup:
            workspace_error = await self._dispose_workspace(workspace)
            if workspace_error is not None:
                detail = _join_detail(detail, f"workspace disposal failed: {workspace_error}")
        stored = await self._store.list_tasks(self._run_id)
        tasks: tuple[RunTask, ...] = ()
        try:
            tasks = tuple(RunTask.from_stored(task) for task in stored)
        except Exception:  # noqa: BLE001 - the planning outcome is more important than a malformed partial plan
            tasks = ()
        if tasks and status != "failed":
            # A partial plan must never become resumable through a pause or abort.
            status = "failed"
            detail = _join_detail("planning interrupted; plan incomplete", detail)
        state = _StoredRunState(detail=detail, approval_id=approval_id if status == "paused" else None)
        state = await self._persist_outcome(status, state, tasks, self._now(), event_type=event_type)
        budget, budget_error = await self._budget_snapshot()
        state = replace(state, detail=_join_detail(state.detail, budget_error))
        return self._result(status, tasks, state, budget, run)

    async def resume(
        self,
        *,
        workspace: OrchidWorkspace | None = None,
        feedback: str | None = None,
    ) -> CodingRunResult:
        """Continue at the first uncommitted task; committed tasks are never rerun.

        The deadline restarts for this attempt. A plan whose creation did not
        finish is rejected rather than treated as complete, and a stored plan is
        validated before the run is marked running. The creation ``max_tasks``
        is not re-enforced on an existing plan. A failed task or a failed run is
        not retried: failed work is unresumable so the operator can inspect it
        instead of silently replaying it.
        """

        run = await self._store.get_run(self._run_id)
        if run is None:
            raise RunNotFoundError(f"coding run {self._run_id} was not found")
        if run.status not in _STORED_RUN_STATUSES:
            raise RunNotResumableError(f"coding run {self._run_id} has unknown status {run.status!r}")
        if run.status == "completed":
            return await self.status()
        if run.status == "failed":
            raise RunNotResumableError(f"coding run {self._run_id} failed and is not resumable")
        if run.status in {"pending", "planning"}:
            raise RunNotResumableError(f"coding run {self._run_id} did not finish planning and is not resumable")
        stored = await self._store.list_tasks(self._run_id)
        if not stored:
            raise RunNotResumableError(f"coding run {self._run_id} has no stored tasks to resume")
        try:
            tasks = tuple(RunTask.from_stored(task) for task in stored)
        except TaskStateError as exc:
            raise RunNotResumableError(f"coding run {self._run_id} has an invalid stored task: {exc}") from exc
        failed = [task.id for task in tasks if task.status == "failed"]
        if failed:
            raise RunNotResumableError(f"coding run {self._run_id} has failed task(s): {', '.join(failed)}")
        scheduler = Scheduler(max_tasks=max(self._scheduler.max_tasks, len(tasks)))
        try:
            tasks = scheduler.order(tasks)
        except SchedulerError as exc:
            raise RunNotResumableError(f"coding run {self._run_id} has an invalid plan: {exc}") from exc
        request = _request_from_stored(stored)
        if request is not None:
            self._spec = request

        handle = workspace or self._workspace_handle
        if handle is None:
            handle = await asyncio.to_thread(self._workspace.load, run)
        self._workspace_handle = handle
        self._resume_feedback = feedback
        self._cancellation = CancellationToken()
        now = self._now()
        tasks = await self._clear_run_state(tasks, stored, at=now)
        await self._prime_feedback_baseline()
        run = await self._store.update_run(self._run_id, at=_iso(now), status="running", finished_at=None)
        await self._emit_event(RUN_RESUMED, run_event_payload("running"))
        context = self._context(handle, deadline_at=now + self._deadline)
        self._active = True
        self._start_live_channel()
        try:
            return await self._run_guarded(tasks, context, run, scheduler=scheduler)
        finally:
            self._active = False
            await self._stop_live_channel()

    @property
    def active_task_id(self) -> str | None:
        return self._active_task_id

    @property
    def accepts_feedback(self) -> bool:
        return self._active

    def take_feedback(self) -> str | None:
        value = self._feedback
        ids, self._feedback_decision_ids = self._feedback_decision_ids, []
        self._feedback = None
        self._queued_feedback_ids.clear()
        task_id = self._active_task_id
        for decision_id in ids:
            self._schedule_feedback_marker(decision_id, task_id=task_id)
        return value

    def queue_feedback(self, text: str, *, decision_id: str | None = None) -> None:
        """Queue typed steering without requiring the execution loop to be live yet."""

        if not isinstance(text, str) or not text.strip():
            raise FeedbackInvalidError("feedback must be a non-empty string")
        if decision_id is not None:
            if decision_id in self._queued_feedback_ids:
                return
            self._queued_feedback_ids.add(decision_id)
            self._seen_feedback_ids.add(decision_id)
            self._feedback_decision_ids.append(decision_id)
        value = text.strip()
        self._feedback = f"{self._feedback}\n{value}" if self._feedback else value

    def _schedule_feedback_marker(self, feedback_id: str, *, task_id: str | None) -> None:
        if not feedback_id or feedback_id in self._recorded_consumed:
            return
        self._recorded_consumed.add(feedback_id)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        marker = loop.create_task(self._write_feedback_consumed(feedback_id, task_id=task_id))
        self._marker_tasks.add(marker)
        marker.add_done_callback(self._marker_tasks.discard)

    async def _write_feedback_consumed(self, feedback_id: str, *, task_id: str | None) -> None:
        try:
            await self._store.record_decision(
                CodingDecision(
                    id=f"feedback-consumed-{feedback_id}",
                    run_id=self._run_id,
                    task_id=task_id,
                    point="feedback_consumed",
                    provider="(session)",
                    outcome=feedback_id,
                    created_at=_iso(self._now()),
                )
            )
        except Exception:  # noqa: BLE001, S110 - duplicate/transient marker writes must not stop the run
            pass

    async def _flush_feedback_markers(self) -> None:
        tasks = list(self._marker_tasks)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def send_feedback(self, text: str, *, decision_id: str | None = None) -> None:
        """Queue typed steering for the active task; never starts a run."""

        if not isinstance(text, str) or not text.strip():
            raise FeedbackInvalidError("feedback must be a non-empty string")
        if not self._active:
            raise FeedbackNotActiveError(f"coding run {self._run_id} is not active")
        if decision_id is not None:
            if decision_id in self._seen_feedback_ids:
                return
            self._seen_feedback_ids.add(decision_id)
        self.queue_feedback(text, decision_id=decision_id)

    async def poll_feedback(self) -> int:
        """Pull feedback rows written by another process for this live run."""

        if not self._live_feedback or not self._active:
            return 0
        decisions = await self._store.list_decisions(self._run_id)
        consumed = {decision.outcome for decision in decisions if decision.point == "feedback_consumed"}
        delivered = 0
        for decision in decisions:
            if decision.point != "feedback":
                continue
            if decision.id in self._seen_feedback_ids or decision.id in consumed:
                continue
            self._seen_feedback_ids.add(decision.id)
            if decision.outcome.strip():
                self.queue_feedback(decision.outcome, decision_id=decision.id)
                delivered += 1
        return delivered

    async def _prime_feedback_baseline(self) -> None:
        if not self._live_feedback:
            return
        decisions = await self._store.list_decisions(self._run_id)
        consumed = {decision.outcome for decision in decisions if decision.point == "feedback_consumed"}
        self._recorded_consumed.update(consumed)
        for decision in decisions:
            if decision.point != "feedback":
                continue
            self._seen_feedback_ids.add(decision.id)
            if decision.id not in consumed and decision.outcome.strip():
                self.queue_feedback(decision.outcome, decision_id=decision.id)

    def _start_live_channel(self) -> None:
        if not self._live_feedback:
            return
        stop = self._live_stop
        if stop is not None and not stop.is_set():
            return
        self._live_stop = asyncio.Event()
        self._live_tasks = [
            asyncio.create_task(self._heartbeat_loop()),
            asyncio.create_task(self._feedback_poll_loop()),
        ]

    async def _stop_live_channel(self) -> None:
        stop = self._live_stop
        if stop is None:
            return
        stop.set()
        tasks, self._live_tasks = self._live_tasks, []
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._live_stop = None

    async def _heartbeat_loop(self) -> None:
        stop = self._live_stop
        assert stop is not None
        host = socket.gethostname()
        pid = os.getpid()
        while not stop.is_set():
            try:
                await self._store.write_heartbeat(
                    CodingHeartbeat(
                        run_id=self._run_id,
                        beat_at=_iso(self._now()),
                        host=host,
                        pid=pid,
                    )
                )
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001, S110 - a lost heartbeat must not stop the run
                pass
            try:
                await asyncio.wait_for(stop.wait(), timeout=self._heartbeat_interval_seconds)
            except TimeoutError:
                continue

    async def _feedback_poll_loop(self) -> None:
        stop = self._live_stop
        assert stop is not None
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=self._feedback_poll_seconds)
            except TimeoutError:
                pass
            if stop.is_set():
                return
            try:
                await self.poll_feedback()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001, S112 - polling is best effort; the next turn retries
                continue

    async def cancel(self) -> None:
        """Request cancellation; an active run stops at its next task boundary.

        When no execution loop is active in this process, the stored run is
        marked aborted here. Every attempt left ``started`` in an editing or
        verifying task is closed as cancelled before the run outcome is
        written, and a pending approval is invalidated.
        """

        self._cancellation.cancel()
        if self._active:
            return
        run = await self._store.get_run(self._run_id)
        if run is None:
            raise RunNotFoundError(f"coding run {self._run_id} was not found")
        if run.status in _CANCEL_NOOP_STATUSES:
            return
        stored = await self._store.list_tasks(self._run_id)
        request = _request_from_stored(stored)
        if request is not None:
            self._spec = request
        now = self._now()
        tasks = tuple(RunTask.from_stored(task) for task in stored)
        updated: list[RunTask] = []
        for task in tasks:
            if (
                task.status in {"editing", "verifying"}
                and task.last_attempt is not None
                and task.last_attempt.status == "started"
            ):
                task = task.cancel_attempt(at=now, detail="run cancelled")
                await self._save_task(task)
            updated.append(task)
        if run.status in {"pending", "planning"}:
            # An interrupted plan is not resumable: the task count is unknown and resume
            # cannot distinguish a complete plan from a partial one.
            await self._persist_outcome(
                "failed",
                _StoredRunState(detail="planning interrupted; plan incomplete"),
                updated,
                now,
            )
            return
        handle = self._workspace_handle
        detail = "run cancelled"
        if handle is None:
            try:
                handle = await asyncio.to_thread(self._workspace.load, run)
            except Exception as exc:  # noqa: BLE001 - cancellation must be recorded even when reattach fails
                detail = _join_detail(detail, f"workspace unavailable: {exc}")
        snapshot, snapshot_error = await self._snapshot(handle)
        detail = _join_detail(detail, snapshot_error)
        state = self._state_from_snapshot(snapshot, updated, detail=detail)
        await self._persist_outcome("aborted", state, updated, now, event_type=RUN_CANCELLED)

    async def status(self) -> CodingRunResult:
        """Read the durable state without creating a workspace or calling the executor.

        A non-terminal run ignores any stored run payload: it is stale from the
        previous attempt. A terminal run prefers the carrier payload and falls
        back to the latest run-outcome decision (the only home for a zero-task
        failure detail). The last committed task always falls back to the
        committed rows when the stored pointer is missing or stale.
        """

        run = await self._store.get_run(self._run_id)
        if run is None:
            raise RunNotFoundError(f"coding run {self._run_id} was not found")
        stored = await self._store.list_tasks(self._run_id)
        detail: str | None = None
        try:
            tasks = tuple(RunTask.from_stored(task) for task in stored)
        except TaskStateError as exc:
            tasks = ()
            detail = f"stored task invalid: {exc}"
        status = _as_run_status(run.status)
        if status in {"planning", "running"}:
            state = _StoredRunState(last_committed_task_id=_last_committed(tasks))
        else:
            state = _read_run_state(stored)
            if not state.has_content():
                state = await self._read_outcome_decision()
            actual = _last_committed(tasks)
            if state.last_committed_task_id != actual:
                state = replace(state, last_committed_task_id=actual)
        budget, budget_error = await self._budget_snapshot()
        state = replace(state, detail=_join_detail(detail, state.detail, budget_error))
        return self._result(status, tasks, state, budget, run)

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
            ).plan(at=at)
            tasks.append(task)
        return self._scheduler.order(tasks)

    async def _persist_plan(self, tasks: Sequence[RunTask]) -> None:
        for task in tasks:
            stored = task.to_store()
            if task.sequence == 1:
                stored = replace(stored, payload={**stored.payload, _RESERVED_REQUEST: self._spec.as_dict()})
            await self._store.create_task(stored)

    async def _run_guarded(
        self,
        tasks: Sequence[RunTask],
        context: RunContext,
        run: CodingRun,
        *,
        scheduler: Scheduler,
    ) -> CodingRunResult:
        try:
            return await self._execute(tasks, context, run, scheduler=scheduler)
        except asyncio.CancelledError:
            raise
        except RunExecutionError:
            raise
        except Exception as exc:
            await self._record_unexpected_failure(exc)
            raise

    async def _execute(
        self,
        tasks: Sequence[RunTask],
        context: RunContext,
        run: CodingRun,
        *,
        scheduler: Scheduler,
    ) -> CodingRunResult:
        state = {task.id: task for task in tasks}
        stop = "completed"
        detail: str | None = None
        approval_id: str | None = None
        error: BaseException | None = None
        current: RunTask | None = None
        cancellation: asyncio.CancelledError | None = None
        self._active = True
        try:
            try:
                while True:
                    task = scheduler.next_task(tuple(state.values()))
                    if task is None:
                        break
                    if self._cancellation.cancelled:
                        stop, detail = "cancelled", "run cancelled"
                        break
                    if self._now() >= context.deadline_at:
                        stop, detail = "deadline", "deadline exceeded"
                        break
                    budget, budget_error = await self._budget_snapshot()
                    detail = _join_detail(detail, budget_error)
                    if budget.exhausted:
                        stop, detail = "paused", "budget exhausted"
                        break
                    if task.status in {"editing", "verifying"}:
                        task = task.reset_for_resume(at=self._now())
                    if task.status == "pending":
                        task = task.plan(at=self._now())
                    task = task.begin_attempt(started_at=self._now())
                    current = task
                    state[task.id] = task
                    await self._save_task(task)
                    self._active_task_id = task.id
                    task_context = replace(
                        context,
                        feedback=self._resume_feedback,
                        feedback_take=self.take_feedback,
                    )
                    self._resume_feedback = None
                    try:
                        try:
                            outcome = await self._executor.execute(task, task_context)
                        finally:
                            self._active_task_id = None
                        if not isinstance(outcome, TaskOutcome):
                            raise TypeError(f"executor returned {type(outcome).__name__}, expected TaskOutcome")
                    except PauseRequested as exc:
                        if self._cancellation.cancelled:
                            task = task.cancel_attempt(at=self._now(), detail="run cancelled")
                            stop, detail, approval_id = "cancelled", "run cancelled", None
                        else:
                            task = task.pause(at=self._now(), detail=exc.reason)
                            stop, detail, approval_id = "paused", exc.reason, exc.approval_id
                        state[task.id] = task
                        await self._save_task(task)
                        current = None
                        break
                    except RunCancelled:
                        task = task.cancel_attempt(at=self._now(), detail="run cancelled")
                        state[task.id] = task
                        await self._save_task(task)
                        stop, detail = "cancelled", "run cancelled"
                        current = None
                        break
                    except DeadlineExceeded:
                        task = task.cancel_attempt(at=self._now(), detail="deadline exceeded")
                        state[task.id] = task
                        await self._save_task(task)
                        stop, detail = "deadline", "deadline exceeded"
                        current = None
                        break
                    except asyncio.CancelledError as exc:
                        cancellation = exc
                        break
                    except Exception as exc:  # noqa: BLE001 - executor defects are persisted and re-raised typed
                        message = f"internal_error: {type(exc).__name__}: {exc}"
                        task = task.fail(at=self._now(), detail=message)
                        state[task.id] = task
                        await self._save_task(task)
                        stop, detail, error = "error", message, exc
                        current = None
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
                        if self._cancellation.cancelled:
                            stop, detail, approval_id = "cancelled", "run cancelled", None
                        else:
                            stop = "failed"
                            detail = outcome.detail or f"task {task.id} failed"
                    else:
                        if self._cancellation.cancelled:
                            task = task.cancel_attempt(at=now, detail="run cancelled")
                            stop, detail, approval_id = "cancelled", "run cancelled", None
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
                    current = None
                    state[task.id] = task
                    await self._save_task(task)
                    if stop != "completed":
                        break
            except asyncio.CancelledError as exc:
                cancellation = exc
            finally:
                self._active = False
                self._active_task_id = None
                await self._flush_feedback_markers()
                dispose_error = await self._dispose_executor()
                if dispose_error is not None:
                    detail = _join_detail(detail, f"executor disposal failed: {dispose_error}")

            if cancellation is not None:
                if (
                    current is not None
                    and current.status in {"editing", "verifying"}
                    and current.last_attempt is not None
                    and current.last_attempt.status == "started"
                ):
                    try:
                        current = current.cancel_attempt(at=self._now(), detail="run cancelled")
                    except TaskStateError:
                        pass
                    else:
                        state[current.id] = current
                        try:
                            await self._save_task(current)
                        except Exception:  # noqa: BLE001, S110 - the cancellation write below is the durable one
                            pass
                try:
                    await asyncio.shield(self._persist_asyncio_cancellation(state, scheduler, detail=detail))
                except Exception:  # noqa: BLE001, S110 - never replace the CancelledError with a write failure
                    pass
                raise cancellation

            final_tasks = scheduler.order(tuple(state.values()))
            status = _status_for(stop, final_tasks)
            if status == "failed" and detail is None and stop == "completed":
                detail = "no runnable task remained"
            snapshot, snapshot_error = await self._snapshot(self._workspace_handle)
            detail = _join_detail(detail, snapshot_error)
            if stop in {"cancelled", "deadline"}:
                approval_id = None
            if stop == "deadline":
                await self._emit_event(RUN_DEADLINE, run_event_payload("aborted", detail=detail))
            stored_state = self._state_from_snapshot(snapshot, final_tasks, detail=detail, approval_id=approval_id)
            event_type = RUN_CANCELLED if stop == "cancelled" else None
            stored_state = await self._persist_outcome(
                status, stored_state, final_tasks, self._now(), event_type=event_type
            )
            budget, budget_error = await self._budget_snapshot()
            if budget_error is not None:
                stored_state = replace(stored_state, detail=_join_detail(stored_state.detail, budget_error))
            result = self._result(status, final_tasks, stored_state, budget, run)
        finally:
            self._active = False
        if error is not None:
            raise RunExecutionError(detail or "run failed with an internal error") from error
        return result

    async def _persist_asyncio_cancellation(
        self,
        state: Mapping[str, RunTask],
        scheduler: Scheduler,
        *,
        detail: str | None = None,
    ) -> None:
        final_tasks = scheduler.order(tuple(state.values()))
        snapshot, snapshot_error = await self._snapshot(self._workspace_handle)
        combined = _join_detail(detail, "run cancelled", snapshot_error)
        stored_state = self._state_from_snapshot(snapshot, final_tasks, detail=combined)
        await self._persist_outcome("aborted", stored_state, final_tasks, self._now(), event_type=RUN_CANCELLED)

    async def _record_unexpected_failure(self, error: BaseException) -> None:
        try:
            run = await self._store.get_run(self._run_id)
            if run is not None and run.status in _RUN_OUTCOMES | {"cancelled"}:
                return
            stored = await self._store.list_tasks(self._run_id)
            tasks: tuple[RunTask, ...] = ()
            try:
                tasks = tuple(RunTask.from_stored(task) for task in stored)
            except TaskStateError:
                tasks = ()
            detail = f"internal_error: {type(error).__name__}: {error}"
            snapshot, snapshot_error = await self._snapshot(self._workspace_handle)
            state = self._state_from_snapshot(
                snapshot,
                tasks,
                detail=_join_detail(detail, snapshot_error),
            )
            await self._persist_outcome("failed", state, tasks, self._now())
        except Exception:  # noqa: BLE001 - a broken store cannot record its own failure
            return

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
            payload=self._payload_for_store(task),
        )

    def _payload_for_store(self, task: RunTask) -> dict[str, Any]:
        payload = task.payload_for_store()
        if task.sequence == 1:
            payload[_RESERVED_REQUEST] = self._spec.as_dict()
        return payload

    async def _clear_run_state(
        self,
        tasks: Sequence[RunTask],
        stored: Sequence[CodingTask],
        *,
        at: datetime,
    ) -> tuple[RunTask, ...]:
        raw_by_id = {task.id: task for task in stored}
        cleared: list[RunTask] = []
        stamp = _iso(at)
        for task in tasks:
            raw = raw_by_id.get(task.id)
            if raw is not None and _RESERVED_RUN_STATE in raw.payload:
                await self._store.update_task(task.id, at=stamp, payload=self._payload_for_store(task))
            cleared.append(task)
        return tuple(cleared)

    async def _persist_outcome(
        self,
        status: RunOutcome,
        state: _StoredRunState,
        tasks: Sequence[RunTask],
        at: datetime,
        *,
        event_type: str | None = None,
    ) -> _StoredRunState:
        stamp = _iso(at)
        if status in {"aborted", "failed", "partial"}:
            approval_error = await self._invalidate_pending_approval(at)
            state = replace(state, detail=_join_detail(state.detail, approval_error))
        # Carrier (or outcome decision) first: the run row must never claim a
        # terminal state before its durable payload exists.
        carrier: RunTask | None = None
        if tasks:
            carrier = max(tasks, key=lambda task: task.sequence)
            payload = self._payload_for_store(carrier)
            payload[_RESERVED_RUN_STATE] = state.as_dict()
            await self._store.update_task(carrier.id, at=stamp, payload=payload)
        decision_error: str | None = None
        try:
            await self._record_outcome_decision(status, state, at)
        except Exception as exc:  # the decision is secondary when a carrier exists
            if carrier is None:
                raise
            decision_error = f"outcome decision failed: {exc}"
        if decision_error is not None and carrier is not None:
            state = replace(state, detail=_join_detail(state.detail, decision_error))
            payload = self._payload_for_store(carrier)
            payload[_RESERVED_RUN_STATE] = state.as_dict()
            try:
                await self._store.update_task(carrier.id, at=stamp, payload=payload)
            except Exception:  # noqa: BLE001, S110 - the run row still has to move
                pass
        changes: dict[str, Any] = {"status": status, "finished_at": stamp}
        if state.head_sha is not None:
            changes["head_sha"] = state.head_sha
        await self._store.update_run(self._run_id, at=stamp, **changes)
        if status == "failed":
            await self._emit_event(RUN_ERROR, run_event_payload("failed", detail=state.detail))
        chosen_event = event_type or _LIFECYCLE_EVENT_TYPES.get(status)
        if chosen_event is not None:
            await self._emit_event(
                chosen_event,
                run_event_payload(
                    status,
                    detail=state.detail,
                    approval_id=state.approval_id if status == "paused" else None,
                ),
            )
        return state

    async def _record_outcome_decision(self, status: RunOutcome, state: _StoredRunState, at: datetime) -> None:
        payload = {"status": status, **state.as_dict()}
        await self._store.record_decision(
            CodingDecision(
                id=uuid.uuid4().hex,
                run_id=self._run_id,
                point=_RUN_OUTCOME_POINT,
                provider=_RUN_OUTCOME_PROVIDER,
                outcome=json.dumps(payload, sort_keys=True),
                created_at=_iso(at),
            )
        )

    async def _read_outcome_decision(self) -> _StoredRunState:
        decisions = await self._store.list_decisions(self._run_id)
        for decision in reversed(decisions):
            if decision.point != _RUN_OUTCOME_POINT:
                continue
            try:
                data = json.loads(decision.outcome)
            except (TypeError, ValueError):
                continue
            if isinstance(data, Mapping):
                return _StoredRunState.from_dict(data)
        return _StoredRunState()

    async def _invalidate_pending_approval(self, at: datetime) -> str | None:
        try:
            pending = await self._store.get_pending_approval(self._run_id)
            if pending is not None:
                outcome = await self._store.decide_approval(
                    pending.id,
                    "aborted",
                    at=_iso(at),
                    feedback="run aborted",
                )
                if outcome != "not_found":
                    # A concurrent decision must not be replayed by P-016 either.
                    await self._store.mark_resume_requested(pending.id, at=_iso(at))
        except Exception as exc:  # noqa: BLE001 - an approval failure cannot block the abort
            return f"approval invalidation failed: {exc}"
        return None

    async def _abandon_start(self, run: CodingRun | None, workspace: OrchidWorkspace, error: BaseException) -> None:
        self._active = False
        self._active_task_id = None
        await self._stop_live_channel()
        await self._flush_feedback_markers()
        detail = f"{type(error).__name__}: {error}"
        dispose_error = await self._dispose_executor()
        if dispose_error is not None:
            detail = _join_detail(detail, f"executor disposal failed: {dispose_error}")
        workspace_error = await self._dispose_workspace(workspace)
        if workspace_error is not None:
            detail = _join_detail(detail, f"workspace disposal failed: {workspace_error}")
        if run is None:
            return
        tasks: tuple[RunTask, ...] = ()
        try:
            stored = await self._store.list_tasks(self._run_id)
            tasks = tuple(RunTask.from_stored(task) for task in stored)
        except Exception:  # noqa: BLE001 - failure detail matters more than the partial plan
            tasks = ()
        try:
            await self._persist_outcome("failed", _StoredRunState(detail=detail), tasks, self._now())
        except Exception:  # noqa: BLE001 - the start failure is the actionable one
            return

    async def _snapshot(self, workspace: OrchidWorkspace | None) -> tuple[WorkspaceSnapshot, str | None]:
        if workspace is None:
            return WorkspaceSnapshot(), None
        try:
            return await asyncio.to_thread(self._workspace.snapshot, workspace), None
        except Exception as exc:  # noqa: BLE001 - a lost diff is reported without hiding the outcome
            return WorkspaceSnapshot(), f"workspace snapshot failed: {exc}"

    async def _budget_snapshot(self) -> tuple[BudgetSnapshot, str | None]:
        try:
            return await self._budget.snapshot(), None
        except Exception as exc:  # noqa: BLE001 - a quota read failure degrades, it does not stop the run
            return BudgetSnapshot(), f"budget snapshot failed: {exc}"

    async def _dispose_executor(self) -> BaseException | None:
        try:
            await self._executor.dispose()
        except Exception as exc:  # noqa: BLE001 - a disposal failure is reported, not fatal
            return exc
        return None

    async def _dispose_workspace(self, workspace: OrchidWorkspace) -> BaseException | None:
        try:
            await asyncio.to_thread(self._workspace.dispose, workspace)
        except Exception as exc:  # noqa: BLE001 - a cleanup failure is reported with the start failure
            return exc
        return None

    def _state_from_snapshot(
        self,
        snapshot: WorkspaceSnapshot,
        tasks: Sequence[RunTask],
        *,
        detail: str | None = None,
        approval_id: str | None = None,
    ) -> _StoredRunState:
        diff = _bound_diff(snapshot.diff)
        return _StoredRunState(
            last_committed_task_id=_last_committed(tasks),
            diff=diff,
            diff_stat=_diff_stat(diff),
            head_sha=snapshot.head_sha,
            detail=detail,
            approval_id=approval_id,
        )

    def _context(self, workspace: OrchidWorkspace, *, deadline_at: datetime) -> RunContext:
        return RunContext(
            run_id=self._run_id,
            request=self._spec,
            workspace=workspace,
            deadline_at=deadline_at,
            cancellation=self._cancellation,
            cancel_poll_seconds=self._cancel_poll_seconds,
            budget=self._budget,
            feedback=self._resume_feedback,
            feedback_take=self.take_feedback,
            tenant_key=self._tenant_key,
        )

    def _result(
        self,
        status: RunStatus,
        tasks: Sequence[RunTask],
        state: _StoredRunState,
        budget: BudgetSnapshot,
        run: CodingRun,
    ) -> CodingRunResult:
        committed_ids = {task.id for task in tasks if task.status == "committed"}
        last_committed = (
            state.last_committed_task_id if state.last_committed_task_id in committed_ids else _last_committed(tasks)
        )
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
            last_committed_task_id=last_committed,
        )

    def _now(self) -> datetime:
        now = self._clock.now()
        if now.tzinfo is None:
            raise RunStateError("the injected clock must return an aware datetime")
        return now


def _task_id(run_id: str, sequence: int) -> str:
    return f"{run_id}-task-{sequence:03d}"


def _request_from_stored(tasks: Sequence[Any]) -> CodingTaskSpec | None:
    for task in sorted(tasks, key=lambda item: item.sequence):
        raw = task.payload.get(_RESERVED_REQUEST)
        if not isinstance(raw, Mapping):
            continue
        try:
            return CodingTaskSpec.from_dict(raw)
        except (KeyError, TypeError, ValueError):
            return None
    return None


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


def _last_committed(tasks: Sequence[RunTask]) -> str | None:
    committed = [task for task in tasks if task.status == "committed"]
    if not committed:
        return None
    return max(committed, key=lambda task: task.sequence).id


def _read_run_state(tasks: Sequence[CodingTask]) -> _StoredRunState:
    for task in sorted(tasks, key=lambda item: item.sequence, reverse=True):
        raw = task.payload.get(_RESERVED_RUN_STATE)
        if isinstance(raw, Mapping):
            return _StoredRunState.from_dict(raw)
    return _StoredRunState()


def _status_for(stop: str, tasks: Sequence[RunTask]) -> RunOutcome:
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


def _bound_diff(diff: str) -> str:
    if len(diff) <= _MAX_STORED_DIFF_CHARS:
        return diff
    return diff[:_MAX_STORED_DIFF_CHARS] + _TRUNCATED_DIFF_MARKER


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
    if value == "cancelled":
        return "aborted"
    if value in {"pending", "planning"}:
        return "planning"
    if value == "running":
        return "running"
    if value in _RUN_OUTCOMES:
        return value  # type: ignore[return-value]
    raise RunStateError(f"unknown run status {value!r}; accepted: {', '.join(sorted(_STORED_RUN_STATUSES))}")
