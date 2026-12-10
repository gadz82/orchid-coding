"""Run-session, task state machine and scheduler tests with controlled fakes.

Everything here is local: no git worktree, no Docker, no model and no CLI. The
adapters are replaced at their ports, and the store fake refuses any call the
session was not expected to make.
"""

from __future__ import annotations

import ast
import asyncio
import threading
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from orchid_coding.run import (
    BudgetSnapshot,
    CallCeilingReached,
    CodingRunResult,
    CodingTaskSpec,
    DeadlineExceeded,
    OrchidCodingRun,
    PauseRequested,
    RunCancelled,
    RunContext,
    RunExecutionError,
    RunNotResumableError,
    RunStateError,
    RunTask,
    Scheduler,
    SchedulerError,
    TaskAttempt,
    TaskDependencyCycleError,
    TaskLimitExceeded,
    TaskOutcome,
    TaskStateError,
    WorkspaceSnapshot,
)
from orchid_coding.store import CodingApproval, CodingDecision, CodingRun, CodingTask, OrchidCodingStore
from orchid_coding.workspace import OrchidWorkspace

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
RUN_ID = "run-1"
TASK_1 = f"{RUN_ID}-task-001"
TASK_2 = f"{RUN_ID}-task-002"
TASK_3 = f"{RUN_ID}-task-003"
BASE_SHA = "a" * 40
HEAD_SHA = "b" * 40
DIFF = "diff --git a/src/app.py b/src/app.py\n--- a/src/app.py\n+++ b/src/app.py\n@@ -1 +1 @@\n-value = 1\n+value = 2\n"


class FakeStore(OrchidCodingStore):
    """In-memory coding store; an unexpected operation fails the test."""

    def __init__(self) -> None:
        self.runs: dict[str, CodingRun] = {}
        self.tasks: dict[str, CodingTask] = {}
        self.approvals: dict[str, CodingApproval] = {}
        self.decisions: list[CodingDecision] = []
        self.calls: list[str] = []
        self.created_task_statuses: list[str] = []
        self.create_task_count = 0
        self.update_task_count = 0
        self.fail_create_task_at: int | None = None
        self.fail_update_task_at: int | None = None
        self.fail_carrier_write = False
        self.fail_run_status: str | None = None
        self.fail_decision = False
        self.carrier_written = False
        self.carrier_before_terminal: bool | None = None

    async def open(self) -> None:
        pass

    async def close(self) -> None:
        pass

    async def create_run(self, run: CodingRun) -> CodingRun:
        self.calls.append("create_run")
        assert run.id not in self.runs, f"duplicate run {run.id}"
        self.runs[run.id] = run
        return run

    async def update_run(self, run_id: str, *, at: str, **changes: Any) -> CodingRun:
        self.calls.append("update_run")
        allowed = {
            "goal",
            "status",
            "workspace_path",
            "base_ref",
            "base_sha",
            "head_sha",
            "branch",
            "config_hash",
            "report_path",
            "started_at",
            "finished_at",
        }
        assert set(changes) <= allowed, f"unknown run update: {set(changes) - allowed}"
        if self.fail_run_status is not None and changes.get("status") == self.fail_run_status:
            self.fail_run_status = None
            raise RuntimeError("run status update failed")
        if (
            changes.get("status") in {"completed", "partial", "failed", "aborted", "paused"}
            and self.carrier_before_terminal is None
        ):
            self.carrier_before_terminal = self.carrier_written
        run = self.runs[run_id]
        self.runs[run_id] = replace(run, **changes, updated_at=at)
        return self.runs[run_id]

    async def get_run(self, run_id: str) -> CodingRun | None:
        self.calls.append("get_run")
        return self.runs.get(run_id)

    async def create_task(self, task: CodingTask) -> CodingTask:
        self.calls.append("create_task")
        self.create_task_count += 1
        if self.fail_create_task_at is not None and self.create_task_count == self.fail_create_task_at:
            self.fail_create_task_at = None
            raise RuntimeError("task insert failed")
        assert task.id not in self.tasks, f"duplicate task {task.id}"
        self.created_task_statuses.append(self.runs[task.run_id].status)
        self.tasks[task.id] = task
        return task

    async def update_task(self, task_id: str, *, at: str, **changes: Any) -> CodingTask:
        self.calls.append("update_task")
        self.update_task_count += 1
        if self.fail_update_task_at is not None and self.update_task_count == self.fail_update_task_at:
            self.fail_update_task_at = None
            raise RuntimeError("task update failed")
        if self.fail_carrier_write and "payload" in changes and "run" in changes["payload"]:
            self.fail_carrier_write = False
            raise RuntimeError("carrier write failed")
        if "payload" in changes and "run" in changes["payload"]:
            self.carrier_written = True
        allowed = {
            "sequence",
            "goal",
            "acceptance",
            "target_paths",
            "status",
            "attempts",
            "verifier_verdict",
            "payload",
        }
        assert set(changes) <= allowed, f"unknown task update: {set(changes) - allowed}"
        task = self.tasks[task_id]
        self.tasks[task_id] = replace(task, **changes, updated_at=at)
        return self.tasks[task_id]

    async def list_tasks(self, run_id: str) -> list[CodingTask]:
        self.calls.append("list_tasks")
        return sorted((task for task in self.tasks.values() if task.run_id == run_id), key=lambda task: task.sequence)

    async def create_approval(self, approval: CodingApproval) -> CodingApproval:
        self.calls.append("create_approval")
        self.approvals[approval.id] = approval
        return approval

    async def get_pending_approval(self, run_id: str) -> CodingApproval | None:
        self.calls.append("get_pending_approval")
        pending = [
            approval
            for approval in self.approvals.values()
            if approval.run_id == run_id and approval.decided_at is None
        ]
        return pending[-1] if pending else None

    async def decide_approval(
        self,
        approval_id: str,
        decision: str,
        *,
        at: str,
        feedback: str | None = None,
        edits: Any = (),
        remember: bool = False,
    ) -> Any:
        self.calls.append("decide_approval")
        approval = self.approvals.get(approval_id)
        if approval is None:
            return "not_found"
        if approval.decided_at is not None:
            return "already_decided" if approval.decision == decision else "conflict"
        self.approvals[approval_id] = replace(
            approval,
            decision=decision,
            feedback=feedback,
            edits=tuple(edits),
            remember=remember,
            decided_at=at,
        )
        return "decided"

    async def record_decision(self, decision: CodingDecision) -> CodingDecision:
        self.calls.append("record_decision")
        if self.fail_decision:
            self.fail_decision = False
            raise RuntimeError("decisions table unavailable")
        self.decisions.append(decision)
        return decision

    async def list_decisions(self, run_id: str) -> list[CodingDecision]:
        self.calls.append("list_decisions")
        return [decision for decision in self.decisions if decision.run_id == run_id]

    async def mark_resume_requested(self, approval_id: str, *, at: str) -> bool:
        self.calls.append("mark_resume_requested")
        approval = self.approvals.get(approval_id)
        if approval is None or approval.decided_at is None:
            return False
        self.approvals[approval_id] = replace(approval, resume_requested_at=at)
        return True

    async def find_unresumed_approvals(self) -> list[CodingApproval]:
        self.calls.append("find_unresumed_approvals")
        return [
            approval
            for approval in self.approvals.values()
            if approval.decided_at is not None and approval.resume_requested_at is None
        ]


_UNUSED_STORE_METHODS = (
    "list_runs",
    "record_edit",
    "list_edits",
    "list_approvals",
    "record_usage",
    "usage_windows",
    "record_context_manifest",
    "list_context_manifests",
    "write_heartbeat",
    "latest_heartbeat",
    "bind_job",
    "get_job_binding",
    "create_session",
    "update_session",
    "list_sessions",
    "record_host_tool_invocation",
    "list_host_tool_invocations",
)


def _make_unused(method_name: str):
    async def method(self: FakeStore, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"unexpected store call: {method_name}")

    return method


for _name in _UNUSED_STORE_METHODS:
    setattr(FakeStore, _name, _make_unused(_name))
FakeStore.__abstractmethods__ = frozenset()


class FakeWorkspace:
    def __init__(self) -> None:
        self.created: list[str] = []
        self.loaded: list[str] = []
        self.disposed: list[OrchidWorkspace] = []
        self.snapshots = 0
        self.snapshot_error: Exception | None = None
        self.dispose_error: Exception | None = None
        self.create_thread: int | None = None
        self.diff = DIFF

    def create(self, run_id: str) -> OrchidWorkspace:
        self.create_thread = threading.get_ident()
        self.created.append(run_id)
        return OrchidWorkspace(
            root=Path(f"/fake/worktrees/{run_id}"),
            repository=Path("/fake/repository"),
            base_ref="main",
            base_sha=BASE_SHA,
            branch=f"orchid-coding/{run_id}",
            run_id=run_id,
        )

    def load(self, run: CodingRun) -> OrchidWorkspace:
        self.loaded.append(run.id)
        return OrchidWorkspace(
            root=Path(run.workspace_path),
            repository=Path("/fake/repository"),
            base_ref=run.base_ref or "main",
            base_sha=run.base_sha or BASE_SHA,
            branch=run.branch or f"orchid-coding/{run.id}",
            run_id=run.id,
        )

    def snapshot(self, workspace: OrchidWorkspace) -> WorkspaceSnapshot:
        self.snapshots += 1
        if self.snapshot_error is not None:
            raise self.snapshot_error
        return WorkspaceSnapshot(diff=self.diff, head_sha=HEAD_SHA)

    def dispose(self, workspace: OrchidWorkspace) -> None:
        self.disposed.append(workspace)
        if self.dispose_error is not None:
            raise self.dispose_error


class FakeClock:
    def __init__(self, now: datetime = NOW) -> None:
        self._now = now

    def now(self) -> datetime:
        return self._now

    def advance(self, **delta: float) -> None:
        self._now += timedelta(**delta)


class FakeExecutor:
    def __init__(self, outcomes: Mapping[str, TaskOutcome | BaseException] | None = None) -> None:
        self.outcomes = dict(outcomes or {})
        self.calls: list[tuple[str, int]] = []
        self.contexts: list[RunContext] = []
        self.disposed = 0
        self.dispose_error: Exception | None = None
        self.on_execute: Callable[[RunTask], Awaitable[None]] | None = None

    async def execute(self, task: RunTask, context: RunContext) -> TaskOutcome:
        self.calls.append((task.id, task.current_attempt_number or 0))
        self.contexts.append(context)
        if self.on_execute is not None:
            await self.on_execute(task)
        outcome = self.outcomes.get(task.id)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome or TaskOutcome.committed(verifier_verdict="pass")

    async def dispose(self) -> None:
        self.disposed += 1
        if self.dispose_error is not None:
            raise self.dispose_error


class FakePlanner:
    def __init__(self, specs: list[CodingTaskSpec]) -> None:
        self.specs = specs
        self.calls = 0

    async def plan(self, context: RunContext) -> list[CodingTaskSpec]:
        self.calls += 1
        return self.specs


class FailingPlanner:
    async def plan(self, context: RunContext) -> list[CodingTaskSpec]:
        raise RuntimeError("planner exploded")


class RaisingPlanner:
    def __init__(self, error: BaseException) -> None:
        self.error = error
        self.calls = 0

    async def plan(self, context: RunContext) -> list[CodingTaskSpec]:
        self.calls += 1
        raise self.error


class FakeBudget:
    def __init__(self) -> None:
        self.exhausted = False
        self.snapshots = 0
        self.error: Exception | None = None

    async def snapshot(self) -> BudgetSnapshot:
        self.snapshots += 1
        if self.error is not None:
            raise self.error
        return BudgetSnapshot(calls=self.snapshots, prompt_tokens=10, completion_tokens=5, exhausted=self.exhausted)


def make_run(
    store: FakeStore,
    workspace: FakeWorkspace | None = None,
    executor: FakeExecutor | None = None,
    *,
    clock: FakeClock | None = None,
    budget: FakeBudget | None = None,
    request: CodingTaskSpec | None = None,
    planner: Any = None,
    deadline_minutes: int = 90,
    max_tasks: int = 12,
) -> OrchidCodingRun:
    return OrchidCodingRun(
        run_id=RUN_ID,
        spec=request
        or CodingTaskSpec(
            goal="Add pagination",
            acceptance=("pytest tests/test_users.py",),
            target_paths=("src/app.py",),
            constraints=("no new dependency",),
        ),
        store=store,
        workspace=workspace or FakeWorkspace(),
        executor=executor or FakeExecutor(),
        clock=clock or FakeClock(),
        planner=planner,
        budget=budget,
        max_tasks=max_tasks,
        deadline_minutes=deadline_minutes,
        cancel_poll_seconds=0.01,
    )


def spec(goal: str, *, depends_on: tuple[int, ...] = ()) -> CodingTaskSpec:
    return CodingTaskSpec(goal=goal, depends_on=depends_on)


def seed_run(store: FakeStore, *, status: str = "paused") -> CodingRun:
    run = CodingRun(
        id=RUN_ID,
        goal="seeded run",
        status=status,
        workspace_path=f"/fake/worktrees/{RUN_ID}",
        created_at=NOW.isoformat(),
        updated_at=NOW.isoformat(),
        base_ref="main",
        base_sha=BASE_SHA,
        branch=f"orchid-coding/{RUN_ID}",
        started_at=NOW.isoformat(),
    )
    store.runs[RUN_ID] = run
    return run


def seed_started_task(store: FakeStore, *, sequence: int = 1, goal: str = "seeded task") -> RunTask:
    task = (
        RunTask.create(
            task_id=f"{RUN_ID}-task-{sequence:03d}",
            run_id=RUN_ID,
            sequence=sequence,
            goal=goal,
            created_at=NOW,
        )
        .plan(at=NOW)
        .begin_attempt(started_at=NOW)
    )
    store.tasks[task.id] = task.to_store()
    return task


def seed_planned_task(store: FakeStore, *, sequence: int = 1, goal: str = "seeded task") -> RunTask:
    task = RunTask.create(
        task_id=f"{RUN_ID}-task-{sequence:03d}",
        run_id=RUN_ID,
        sequence=sequence,
        goal=goal,
        created_at=NOW,
    ).plan(at=NOW)
    store.tasks[task.id] = task.to_store()
    return task


def seed_approval(store: FakeStore) -> CodingApproval:
    approval = CodingApproval(
        id="approval-1",
        run_id=RUN_ID,
        kind="edit",
        request={"summary": "seeded"},
        created_at=NOW.isoformat(),
    )
    store.approvals[approval.id] = approval
    return approval


async def test_start_executes_tasks_in_order_and_records_attempts() -> None:
    store = FakeStore()
    workspace = FakeWorkspace()
    executor = FakeExecutor()
    run = make_run(store, workspace, executor)

    result = await run.start(tasks=[spec("one"), spec("two"), spec("three")])

    assert [task_id for task_id, _ in executor.calls] == [TASK_1, TASK_2, TASK_3]
    assert [task.status for task in result.tasks] == ["committed", "committed", "committed"]
    assert [len(task.attempts) for task in result.tasks] == [1, 1, 1]
    assert [task.attempts[0].status for task in result.tasks] == ["committed", "committed", "committed"]
    assert [task.attempts[0].verifier_verdict for task in result.tasks] == ["pass", "pass", "pass"]
    assert result.status == "completed"
    assert result.branch == f"orchid-coding/{RUN_ID}"
    assert result.base_sha == BASE_SHA
    assert result.head_sha == HEAD_SHA
    assert result.last_committed_task_id == TASK_3
    assert result.diff == DIFF
    assert result.diff_stat == "1 file(s) changed, +1 -1"
    assert workspace.created == [RUN_ID]
    assert executor.disposed == 1
    stored = store.runs[RUN_ID]
    assert stored.status == "completed"
    assert stored.started_at is not None
    assert stored.finished_at is not None
    assert [store.tasks[task_id].attempts for task_id in (TASK_1, TASK_2, TASK_3)] == [1, 1, 1]


async def test_deadline_aborts_between_tasks_and_keeps_the_partial_diff() -> None:
    store = FakeStore()
    workspace = FakeWorkspace()
    clock = FakeClock()
    executor = FakeExecutor()

    async def burn_the_deadline(task: RunTask) -> None:
        if task.id == TASK_1:
            clock.advance(minutes=2)

    executor.on_execute = burn_the_deadline
    run = make_run(store, workspace, executor, clock=clock, deadline_minutes=1)

    result = await run.start(
        tasks=[
            spec("one"),
            CodingTaskSpec(goal="two", constraints=("keep api",), depends_on=(1,)),
        ]
    )

    assert result.status == "aborted"
    assert [task_id for task_id, _ in executor.calls] == [TASK_1]
    assert [task.status for task in result.tasks] == ["committed", "planned"]
    assert result.diff == DIFF
    assert result.detail == "deadline exceeded"
    assert result.last_committed_task_id == TASK_1
    assert executor.disposed == 1

    fresh = make_run(store, FakeWorkspace(), FakeExecutor())
    stored = await fresh.status()

    assert stored.status == "aborted"
    assert stored.diff == DIFF
    assert stored.last_committed_task_id == TASK_1
    assert [task.status for task in stored.tasks] == ["committed", "planned"]
    assert stored.tasks[1].constraints == ("keep api",)
    assert stored.tasks[1].depends_on == (TASK_1,)


async def test_cancellation_disposes_the_executor_and_keeps_the_partial_diff() -> None:
    store = FakeStore()
    workspace = FakeWorkspace()
    executor = FakeExecutor()
    run = make_run(store, workspace, executor)

    async def cancel_while_running(task: RunTask) -> None:
        if task.id == TASK_1:
            await run.cancel()

    executor.on_execute = cancel_while_running

    result = await run.start(tasks=[spec("one"), spec("two")])

    assert result.status == "aborted"
    assert [task_id for task_id, _ in executor.calls] == [TASK_1]
    assert [task.status for task in result.tasks] == ["committed", "planned"]
    assert result.diff == DIFF
    assert result.detail == "run cancelled"
    assert executor.disposed == 1
    assert workspace.snapshots == 1


async def test_cancel_after_a_pause_marks_the_stored_run_aborted() -> None:
    store = FakeStore()
    executor = FakeExecutor({TASK_1: TaskOutcome.paused(approval_id="approval-1", detail="approval")})
    run = make_run(store, FakeWorkspace(), executor)

    paused = await run.start(tasks=[spec("one"), spec("two")])
    assert paused.status == "paused"

    await run.cancel()
    stored = await run.status()

    assert stored.status == "aborted"
    assert stored.detail == "run cancelled"
    assert stored.diff == DIFF
    assert stored.approval_id is None


async def test_a_failed_task_yields_partial_and_stops_the_run() -> None:
    store = FakeStore()
    executor = FakeExecutor({TASK_2: TaskOutcome.failed(detail="pytest failed on the cursor edge case")})
    run = make_run(store, FakeWorkspace(), executor)

    result = await run.start(tasks=[spec("one"), spec("two"), spec("three")])

    assert result.status == "partial"
    assert [task_id for task_id, _ in executor.calls] == [TASK_1, TASK_2]
    assert [task.status for task in result.tasks] == ["committed", "failed", "planned"]
    assert result.tasks[1].attempts[0].status == "failed"
    assert "pytest failed on the cursor edge case" in (result.detail or "")
    assert result.last_committed_task_id == TASK_1
    assert executor.disposed == 1

    fresh = make_run(store, FakeWorkspace(), FakeExecutor())
    with pytest.raises(RunNotResumableError) as caught:
        await fresh.resume()
    assert caught.value.code == "run_not_resumable"


async def test_resume_starts_at_the_first_uncommitted_task_and_keeps_the_attempt_history() -> None:
    store = FakeStore()
    first_executor = FakeExecutor({TASK_2: TaskOutcome.paused(approval_id="approval-1", detail="destructive edit")})
    first_run = make_run(store, FakeWorkspace(), first_executor)

    paused = await first_run.start(
        tasks=[
            spec("one"),
            CodingTaskSpec(goal="two", constraints=("keep api",), depends_on=(1,)),
            CodingTaskSpec(goal="three", constraints=("keep docs",), depends_on=(2,)),
        ]
    )

    assert paused.status == "paused"
    assert paused.approval_id == "approval-1"
    assert [task_id for task_id, _ in first_executor.calls] == [TASK_1, TASK_2]
    assert [task.status for task in paused.tasks] == ["committed", "editing", "planned"]
    assert first_executor.disposed == 1

    read_back = await make_run(store, FakeWorkspace(), FakeExecutor()).status()
    assert read_back.status == "paused"
    assert read_back.tasks[1].last_attempt.status == "paused"
    assert read_back.tasks[1].constraints == ("keep api",)
    assert read_back.tasks[2].constraints == ("keep docs",)
    assert read_back.tasks[2].depends_on == (TASK_2,)

    second_workspace = FakeWorkspace()
    second_executor = FakeExecutor()
    resumed_run = make_run(store, second_workspace, second_executor)

    resumed = await resumed_run.resume(feedback="use the existing helper")

    assert resumed.status == "completed"
    assert [task_id for task_id, _ in second_executor.calls] == [TASK_2, TASK_3]
    assert [attempt_number for _, attempt_number in second_executor.calls] == [2, 1]
    assert second_executor.contexts[0].feedback == "use the existing helper"
    assert second_executor.contexts[1].feedback is None
    assert [task.status for task in resumed.tasks] == ["committed", "committed", "committed"]
    assert len(resumed.tasks[1].attempts) == 2
    assert resumed.tasks[1].attempts[0].status == "paused"
    assert resumed.tasks[1].attempts[1].status == "committed"
    assert resumed.tasks[2].constraints == ("keep docs",)
    assert second_workspace.loaded == [RUN_ID]
    assert second_executor.disposed == 1


async def test_budget_exhaustion_pauses_between_tasks_and_preserves_the_diff() -> None:
    store = FakeStore()
    workspace = FakeWorkspace()
    executor = FakeExecutor()
    budget = FakeBudget()
    run = make_run(store, workspace, executor, budget=budget)

    async def exhaust_budget(task: RunTask) -> None:
        if task.id == TASK_1:
            budget.exhausted = True

    executor.on_execute = exhaust_budget

    result = await run.start(tasks=[spec("one"), spec("two")])

    assert result.status == "paused"
    assert result.detail == "budget exhausted"
    assert [task_id for task_id, _ in executor.calls] == [TASK_1]
    assert [task.status for task in result.tasks] == ["committed", "planned"]
    assert result.diff == DIFF
    assert result.budget.exhausted is True
    assert executor.disposed == 1


async def test_an_executor_deadline_error_aborts_and_keeps_the_diff() -> None:
    store = FakeStore()
    workspace = FakeWorkspace()
    executor = FakeExecutor({TASK_1: DeadlineExceeded("deadline reached inside a tool call")})
    run = make_run(store, workspace, executor)

    result = await run.start(tasks=[spec("one"), spec("two")])

    assert result.status == "aborted"
    assert result.detail == "deadline exceeded"
    assert result.tasks[0].status == "editing"
    assert result.tasks[0].attempts[0].status == "cancelled"
    assert result.tasks[1].status == "planned"
    assert result.diff == DIFF
    assert executor.disposed == 1


async def test_a_lost_worktree_does_not_hide_the_run_outcome() -> None:
    store = FakeStore()
    workspace = FakeWorkspace()
    workspace.snapshot_error = RuntimeError("worktree gone")
    run = make_run(store, workspace, FakeExecutor())

    result = await run.start(tasks=[spec("one")])

    assert result.status == "completed"
    assert result.diff == ""
    assert "workspace snapshot failed" in (result.detail or "")
    stored = await run.status()
    assert stored.status == "completed"
    assert "worktree gone" in (stored.detail or "")


async def test_an_executor_defect_is_persisted_and_reraised_typed() -> None:
    store = FakeStore()
    executor = FakeExecutor({TASK_1: RuntimeError("boom")})
    run = make_run(store, FakeWorkspace(), executor)

    with pytest.raises(RunExecutionError) as caught:
        await run.start(tasks=[spec("one")])

    assert caught.value.code == "internal_error"
    stored = await run.status()
    assert stored.status == "failed"
    assert stored.tasks[0].status == "failed"
    assert "boom" in (stored.detail or "")
    assert executor.disposed == 1
    with pytest.raises(RunNotResumableError):
        await run.resume()


async def test_start_refuses_to_run_the_same_id_twice() -> None:
    store = FakeStore()
    run = make_run(store, FakeWorkspace(), FakeExecutor())

    await run.start(tasks=[spec("one")])

    with pytest.raises(RunStateError) as caught:
        await run.start(tasks=[spec("again")])

    assert caught.value.code == "invalid_run_state"


async def test_status_reads_the_store_without_creating_a_workspace() -> None:
    store = FakeStore()
    workspace = FakeWorkspace()
    run = make_run(store, workspace, FakeExecutor())
    await run.start(tasks=[spec("one")])

    read_workspace = FakeWorkspace()
    reader = make_run(store, read_workspace, FakeExecutor())
    status = await reader.status()

    assert isinstance(status, CodingRunResult)
    assert status.status == "completed"
    assert status.diff == DIFF
    assert read_workspace.created == []
    assert read_workspace.loaded == []


async def test_a_completed_run_read_back_keeps_attempts_constraints_and_dependencies() -> None:
    store = FakeStore()
    run = make_run(store, FakeWorkspace(), FakeExecutor())

    result = await run.start(
        tasks=[
            CodingTaskSpec(goal="one", acceptance=("pytest one",), constraints=("no dependencies",)),
            CodingTaskSpec(goal="two", constraints=("keep api",), depends_on=(1,)),
        ]
    )

    assert result.status == "completed"
    carrier = store.tasks[TASK_2]
    payload = dict(carrier.payload)
    payload["run"] = {**payload["run"], "last_committed_task_id": "missing-task"}
    store.tasks[TASK_2] = replace(carrier, payload=payload)

    read = await make_run(store, FakeWorkspace(), FakeExecutor()).status()

    assert read.status == "completed"
    assert [len(task.attempts) for task in read.tasks] == [1, 1]
    assert read.tasks[0].acceptance == ("pytest one",)
    assert read.tasks[0].constraints == ("no dependencies",)
    assert read.tasks[1].acceptance == ()
    assert read.tasks[1].constraints == ("keep api",)
    assert read.tasks[1].depends_on == (TASK_1,)
    assert read.last_committed_task_id == TASK_2
    assert read.diff == DIFF
    assert not ({"task", "attempts", "request", "run"} & set(read.tasks[1].payload))


async def test_all_tasks_are_persisted_while_the_run_is_planning() -> None:
    store = FakeStore()

    await make_run(store, FakeWorkspace(), FakeExecutor()).start(tasks=[spec("one"), spec("two"), spec("three")])

    assert store.created_task_statuses == ["planning", "planning", "planning"]
    assert store.runs[RUN_ID].status == "completed"


async def test_a_plan_interrupted_between_task_inserts_is_failed_and_not_resumable() -> None:
    store = FakeStore()
    workspace = FakeWorkspace()
    executor = FakeExecutor()
    store.fail_create_task_at = 2

    with pytest.raises(RuntimeError):
        await make_run(store, workspace, executor).start(tasks=[spec("one"), spec("two"), spec("three")])

    assert store.runs[RUN_ID].status == "failed"
    assert len(store.tasks) == 1
    assert workspace.disposed and workspace.disposed[0].run_id == RUN_ID
    assert executor.disposed == 1

    stored = await make_run(store, FakeWorkspace(), FakeExecutor()).status()
    assert stored.status == "failed"
    assert "task insert failed" in (stored.detail or "")
    assert [task.status for task in stored.tasks] == ["planned"]

    with pytest.raises(RunNotResumableError) as caught:
        await make_run(store, FakeWorkspace(), FakeExecutor()).resume()
    assert caught.value.code == "run_not_resumable"


async def test_resume_rejects_a_run_stuck_in_planning() -> None:
    store = FakeStore()
    seed_run(store, status="planning")

    with pytest.raises(RunNotResumableError) as caught:
        await make_run(store, FakeWorkspace(), FakeExecutor()).resume()

    assert caught.value.code == "run_not_resumable"
    assert store.runs[RUN_ID].status == "planning"


async def test_resume_does_not_reapply_the_creation_task_ceiling() -> None:
    store = FakeStore()
    first = make_run(
        store,
        FakeWorkspace(),
        FakeExecutor({TASK_2: TaskOutcome.paused(detail="needs approval")}),
        max_tasks=3,
    )
    paused = await first.start(tasks=[spec("one"), spec("two"), spec("three")])
    assert paused.status == "paused"

    resumed = await make_run(store, FakeWorkspace(), FakeExecutor(), max_tasks=1).resume()

    assert resumed.status == "completed"
    assert [task.status for task in resumed.tasks] == ["committed", "committed", "committed"]


async def test_resume_rejects_an_invalid_stored_plan_before_marking_running() -> None:
    store = FakeStore()
    seed_run(store, status="paused")
    bad = RunTask.create(
        task_id=TASK_1,
        run_id=RUN_ID,
        sequence=1,
        goal="one",
        depends_on=("missing-task",),
        created_at=NOW,
    ).plan(at=NOW)
    store.tasks[bad.id] = bad.to_store()

    with pytest.raises(RunNotResumableError) as caught:
        await make_run(store, FakeWorkspace(), FakeExecutor()).resume()

    assert caught.value.code == "run_not_resumable"
    assert store.runs[RUN_ID].status == "paused"


async def test_an_unexpected_terminal_write_failure_is_persisted_as_failed() -> None:
    store = FakeStore()
    store.fail_carrier_write = True
    run = make_run(store, FakeWorkspace(), FakeExecutor())

    with pytest.raises(RuntimeError):
        await run.start(tasks=[spec("one")])

    stored = await run.status()
    assert stored.status == "failed"
    assert "carrier write failed" in (stored.detail or "")


async def test_a_terminal_run_row_failure_is_reconciled_as_failed() -> None:
    store = FakeStore()
    store.fail_run_status = "completed"
    run = make_run(store, FakeWorkspace(), FakeExecutor())

    with pytest.raises(RuntimeError):
        await run.start(tasks=[spec("one")])

    stored = await run.status()
    assert stored.status == "failed"
    assert "run status update failed" in (stored.detail or "")


async def test_the_carrier_payload_is_written_before_the_terminal_run_row() -> None:
    store = FakeStore()

    await make_run(store, FakeWorkspace(), FakeExecutor()).start(tasks=[spec("one")])

    assert store.carrier_before_terminal is True


async def test_idle_cancel_closes_started_attempts_and_invalidates_the_approval() -> None:
    store = FakeStore()
    seed_run(store, status="paused")
    seed_started_task(store)
    approval = seed_approval(store)

    run = make_run(store, FakeWorkspace(), FakeExecutor())
    await run.cancel()
    stored = await run.status()

    assert stored.status == "aborted"
    assert stored.tasks[0].status == "editing"
    assert stored.tasks[0].last_attempt.status == "cancelled"
    assert store.approvals[approval.id].decision == "aborted"
    assert stored.diff == DIFF


@pytest.mark.parametrize(
    ("tasks", "max_tasks"),
    [
        ([], 12),
        ([CodingTaskSpec(goal="one"), CodingTaskSpec(goal="two")], 1),
        (
            [
                CodingTaskSpec(goal="one", depends_on=(2,)),
                CodingTaskSpec(goal="two", depends_on=(1,)),
            ],
            12,
        ),
    ],
)
async def test_a_plan_failure_cleans_up_and_persists_the_detail(tasks: list[CodingTaskSpec], max_tasks: int) -> None:
    store = FakeStore()
    workspace = FakeWorkspace()
    executor = FakeExecutor()
    run = make_run(store, workspace, executor, max_tasks=max_tasks)

    with pytest.raises((RunStateError, TaskLimitExceeded, TaskDependencyCycleError)):
        await run.start(tasks=tasks)

    assert store.runs[RUN_ID].status == "failed"
    assert workspace.disposed and workspace.disposed[0].run_id == RUN_ID
    assert executor.disposed == 1
    stored = await run.status()
    assert stored.status == "failed"
    assert stored.tasks == ()
    assert stored.detail


async def test_a_planner_failure_cleans_up_and_persists_the_detail() -> None:
    store = FakeStore()
    workspace = FakeWorkspace()
    executor = FakeExecutor()
    run = make_run(store, workspace, executor, planner=FailingPlanner())

    with pytest.raises(RuntimeError):
        await run.start()

    assert store.runs[RUN_ID].status == "failed"
    assert workspace.disposed and workspace.disposed[0].run_id == RUN_ID
    assert executor.disposed == 1
    stored = await run.status()
    assert stored.status == "failed"
    assert stored.tasks == ()
    assert stored.detail == "RuntimeError: planner exploded"


async def test_a_deadline_on_the_last_task_still_completes() -> None:
    clock = FakeClock()
    executor = FakeExecutor()

    async def burn_on_last(task: RunTask) -> None:
        if task.id == TASK_2:
            clock.advance(minutes=2)

    executor.on_execute = burn_on_last
    store = FakeStore()
    result = await make_run(store, FakeWorkspace(), executor, clock=clock, deadline_minutes=1).start(
        tasks=[spec("one"), spec("two")]
    )

    assert result.status == "completed"
    assert result.detail is None
    assert [task_id for task_id, _ in executor.calls] == [TASK_1, TASK_2]
    assert store.runs[RUN_ID].status == "completed"


async def test_budget_exhaustion_on_the_last_task_still_completes() -> None:
    budget = FakeBudget()
    executor = FakeExecutor()

    async def exhaust_on_last(task: RunTask) -> None:
        if task.id == TASK_2:
            budget.exhausted = True

    executor.on_execute = exhaust_on_last
    result = await make_run(FakeStore(), FakeWorkspace(), executor, budget=budget).start(
        tasks=[spec("one"), spec("two")]
    )

    assert result.status == "completed"
    assert result.detail is None
    assert [task_id for task_id, _ in executor.calls] == [TASK_1, TASK_2]


async def test_status_during_resume_ignores_the_previous_paused_outcome() -> None:
    store = FakeStore()
    first_executor = FakeExecutor({TASK_2: TaskOutcome.paused(approval_id="approval-1", detail="destructive edit")})
    paused = await make_run(store, FakeWorkspace(), first_executor).start(
        tasks=[spec("one"), spec("two"), spec("three")]
    )
    assert paused.status == "paused"

    captured: dict[str, Any] = {}
    second_executor = FakeExecutor()
    resumed_run = make_run(store, FakeWorkspace(), second_executor)

    async def capture(task: RunTask) -> None:
        if task.id == TASK_2:
            captured["status"] = await resumed_run.status()
            captured["carrier"] = dict(store.tasks[TASK_3].payload)

    second_executor.on_execute = capture
    resumed = await resumed_run.resume()

    during = captured["status"]
    assert during.status == "running"
    assert during.detail is None
    assert during.approval_id is None
    assert during.diff == ""
    assert during.last_committed_task_id == TASK_1
    assert "run" not in captured["carrier"]

    assert resumed.status == "completed"
    final = await resumed_run.status()
    assert final.detail is None
    assert final.approval_id is None
    assert final.diff == DIFF


async def test_resume_reconstructs_the_original_request_spec() -> None:
    original = CodingTaskSpec(
        goal="Add pagination",
        acceptance=("pytest tests/test_users.py",),
        target_paths=("src/app.py",),
        constraints=("no new dependency",),
    )
    store = FakeStore()
    first_executor = FakeExecutor({TASK_1: TaskOutcome.paused(detail="needs approval")})
    await make_run(store, FakeWorkspace(), first_executor, request=original).start(tasks=[spec("one"), spec("two")])

    second_executor = FakeExecutor()
    resumed = await make_run(
        store,
        FakeWorkspace(),
        second_executor,
        request=CodingTaskSpec(goal="a fallback the stored request must replace"),
    ).resume()

    assert resumed.status == "completed"
    assert second_executor.contexts[0].request == original


async def test_a_call_ceiling_signal_pauses_the_run_and_keeps_the_diff() -> None:
    store = FakeStore()
    executor = FakeExecutor({TASK_1: CallCeilingReached("per-task call ceiling reached")})

    result = await make_run(store, FakeWorkspace(), executor).start(tasks=[spec("one"), spec("two")])

    assert result.status == "paused"
    assert result.detail == "per-task call ceiling reached"
    assert result.tasks[0].status == "editing"
    assert result.tasks[0].last_attempt.status == "paused"
    assert result.diff == DIFF
    assert executor.disposed == 1
    stored = await make_run(store, FakeWorkspace(), FakeExecutor()).status()
    assert stored.status == "paused"
    assert stored.detail == "per-task call ceiling reached"


async def test_a_dispose_failure_keeps_the_result_and_reports_it() -> None:
    store = FakeStore()
    executor = FakeExecutor()
    executor.dispose_error = RuntimeError("sandbox stayed alive")

    result = await make_run(store, FakeWorkspace(), executor).start(tasks=[spec("one")])

    assert result.status == "completed"
    assert "executor disposal failed" in (result.detail or "")
    stored = await make_run(store, FakeWorkspace(), FakeExecutor()).status()
    assert stored.status == "completed"
    assert "executor disposal failed" in (stored.detail or "")


async def test_asyncio_cancellation_persists_aborted_before_reraising() -> None:
    store = FakeStore()
    executor = FakeExecutor({TASK_1: asyncio.CancelledError()})
    run = make_run(store, FakeWorkspace(), executor)

    with pytest.raises(asyncio.CancelledError):
        await run.start(tasks=[spec("one"), spec("two")])

    stored = await run.status()
    assert stored.status == "aborted"
    assert stored.tasks[0].status == "editing"
    assert stored.tasks[0].last_attempt.status == "cancelled"
    assert stored.diff == DIFF
    assert executor.disposed == 1


async def test_the_planner_is_called_once_and_the_session_persists_its_specs() -> None:
    store = FakeStore()
    planner = FakePlanner([spec("one"), spec("two")])

    result = await make_run(store, FakeWorkspace(), FakeExecutor(), planner=planner).start()

    assert planner.calls == 1
    assert [task.goal for task in result.tasks] == ["one", "two"]
    assert [store.tasks[TASK_1].goal, store.tasks[TASK_2].goal] == ["one", "two"]


async def test_workspace_creation_runs_off_the_event_loop() -> None:
    workspace = FakeWorkspace()

    await make_run(FakeStore(), workspace, FakeExecutor()).start(tasks=[spec("one")])

    assert workspace.create_thread is not None
    assert workspace.create_thread != threading.get_ident()


async def test_a_budget_snapshot_failure_degrades_without_stopping_the_run() -> None:
    store = FakeStore()
    budget = FakeBudget()
    budget.error = RuntimeError("quota ledger unavailable")

    result = await make_run(store, FakeWorkspace(), FakeExecutor(), budget=budget).start(tasks=[spec("one")])

    assert result.status == "completed"
    assert "budget snapshot failed" in (result.detail or "")
    stored = await make_run(store, FakeWorkspace(), FakeExecutor()).status()
    assert stored.status == "completed"
    assert "budget snapshot failed" in (stored.detail or "")


async def test_the_stored_diff_is_bounded() -> None:
    workspace = FakeWorkspace()
    workspace.diff = "diff --git a/x b/x\n" + "x" * 300_000
    store = FakeStore()

    result = await make_run(store, workspace, FakeExecutor()).start(tasks=[spec("one")])

    assert "... [diff truncated] ..." in result.diff
    assert len(result.diff) < 300_000
    stored = await make_run(store, FakeWorkspace(), FakeExecutor()).status()
    assert "... [diff truncated] ..." in stored.diff


async def test_status_maps_a_cancelled_stored_run_to_aborted() -> None:
    store = FakeStore()
    seed_run(store, status="cancelled")

    status = await make_run(store, FakeWorkspace(), FakeExecutor()).status()

    assert status.status == "aborted"


async def test_cancel_during_the_last_committed_task_still_completes() -> None:
    store = FakeStore()
    executor = FakeExecutor()
    run = make_run(store, FakeWorkspace(), executor)

    async def cancel_on_last(task: RunTask) -> None:
        if task.id == TASK_2:
            await run.cancel()

    executor.on_execute = cancel_on_last

    result = await run.start(tasks=[spec("one"), spec("two")])

    assert result.status == "completed"
    assert [task.status for task in result.tasks] == ["committed", "committed"]
    assert store.runs[RUN_ID].status == "completed"


async def test_cancel_on_a_planning_run_fails_it_and_blocks_resume() -> None:
    store = FakeStore()
    seed_run(store, status="planning")
    seed_planned_task(store)
    run = make_run(store, FakeWorkspace(), FakeExecutor())

    await run.cancel()
    stored = await run.status()

    assert stored.status == "failed"
    assert stored.detail == "planning interrupted; plan incomplete"
    assert [task.status for task in stored.tasks] == ["planned"]
    with pytest.raises(RunNotResumableError):
        await make_run(store, FakeWorkspace(), FakeExecutor()).resume()


async def test_cancel_wins_over_a_paused_task_outcome() -> None:
    store = FakeStore()
    executor = FakeExecutor({TASK_1: TaskOutcome.paused(approval_id="approval-1", detail="needs approval")})
    run = make_run(store, FakeWorkspace(), executor)

    async def cancel_then_pause(task: RunTask) -> None:
        await run.cancel()

    executor.on_execute = cancel_then_pause

    result = await run.start(tasks=[spec("one"), spec("two")])

    assert result.status == "aborted"
    assert result.approval_id is None
    assert result.detail == "run cancelled"
    assert result.tasks[0].status == "editing"
    assert result.tasks[0].last_attempt.status == "cancelled"
    assert result.tasks[1].status == "planned"
    stored = await make_run(store, FakeWorkspace(), FakeExecutor()).status()
    assert stored.status == "aborted"
    assert stored.approval_id is None


async def test_cancel_wins_over_a_failed_task_outcome() -> None:
    store = FakeStore()
    executor = FakeExecutor({TASK_1: TaskOutcome.failed(detail="implementation failed")})
    run = make_run(store, FakeWorkspace(), executor)

    async def cancel_then_fail(task: RunTask) -> None:
        await run.cancel()

    executor.on_execute = cancel_then_fail

    result = await run.start(tasks=[spec("one"), spec("two")])

    assert result.status == "aborted"
    assert result.approval_id is None
    assert result.detail == "run cancelled"
    assert result.tasks[0].last_attempt.status == "failed"
    assert result.tasks[1].status == "planned"


async def test_cancel_wins_over_a_pause_signal() -> None:
    store = FakeStore()
    executor = FakeExecutor({TASK_1: PauseRequested("need a human decision")})
    run = make_run(store, FakeWorkspace(), executor)

    async def cancel_then_pause(task: RunTask) -> None:
        await run.cancel()

    executor.on_execute = cancel_then_pause

    result = await run.start(tasks=[spec("one"), spec("two")])

    assert result.status == "aborted"
    assert result.approval_id is None
    assert result.detail == "run cancelled"
    assert result.tasks[0].last_attempt.status == "cancelled"


async def test_cancel_restores_the_stored_request_before_persisting() -> None:
    original = CodingTaskSpec(
        goal="original goal",
        acceptance=("pytest",),
        target_paths=("src/app.py",),
        constraints=("no new dependency",),
    )
    store = FakeStore()
    first_executor = FakeExecutor({TASK_1: TaskOutcome.paused(detail="needs approval")})
    await make_run(store, FakeWorkspace(), first_executor, request=original).start(tasks=[spec("one")])

    run = make_run(store, FakeWorkspace(), FakeExecutor(), request=CodingTaskSpec(goal="fallback goal"))
    await run.cancel()

    raw = store.tasks[TASK_1].payload
    assert raw["request"]["goal"] == "original goal"
    assert raw["request"]["constraints"] == ["no new dependency"]
    assert (await run.status()).status == "aborted"


async def test_abort_marks_the_pending_approval_resume_requested() -> None:
    store = FakeStore()
    seed_run(store, status="paused")
    seed_started_task(store)
    approval = seed_approval(store)

    await make_run(store, FakeWorkspace(), FakeExecutor()).cancel()

    resolved = store.approvals[approval.id]
    assert resolved.decision == "aborted"
    assert resolved.resume_requested_at is not None
    assert await store.find_unresumed_approvals() == []


async def test_a_partial_run_invalidates_a_pending_approval() -> None:
    store = FakeStore()
    first_executor = FakeExecutor({TASK_1: TaskOutcome.paused(detail="needs approval")})
    await make_run(store, FakeWorkspace(), first_executor).start(tasks=[spec("one"), spec("two")])
    approval = seed_approval(store)

    second_executor = FakeExecutor({TASK_1: TaskOutcome.failed(detail="implementation failed")})
    resumed = await make_run(store, FakeWorkspace(), second_executor).resume()

    assert resumed.status == "failed"
    resolved = store.approvals[approval.id]
    assert resolved.decision == "aborted"
    assert resolved.resume_requested_at is not None
    assert await store.find_unresumed_approvals() == []


async def test_start_cancellation_during_planning_fails_the_run() -> None:
    store = FakeStore()
    workspace = FakeWorkspace()
    executor = FakeExecutor()
    planner = RaisingPlanner(asyncio.CancelledError("cancelled while planning"))
    run = make_run(store, workspace, executor, planner=planner)

    with pytest.raises(asyncio.CancelledError):
        await run.start()

    assert store.runs[RUN_ID].status == "failed"
    assert workspace.disposed and workspace.disposed[0].run_id == RUN_ID
    assert executor.disposed == 1
    stored = await run.status()
    assert stored.status == "failed"
    assert "planning cancelled" in (stored.detail or "")
    with pytest.raises(RunNotResumableError):
        await make_run(store, FakeWorkspace(), FakeExecutor()).resume()


async def test_a_task_bearing_run_survives_a_decision_write_failure() -> None:
    store = FakeStore()
    store.fail_decision = True
    run = make_run(store, FakeWorkspace(), FakeExecutor())

    result = await run.start(tasks=[spec("one")])

    assert result.status == "completed"
    assert "outcome decision failed" in (result.detail or "")
    assert store.runs[RUN_ID].status == "completed"
    stored = await run.status()
    assert stored.status == "completed"
    assert "outcome decision failed" in (stored.detail or "")


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (PauseRequested("need a human decision"), "paused"),
        (RunCancelled("run cancelled"), "aborted"),
        (DeadlineExceeded("deadline reached"), "aborted"),
    ],
)
async def test_planner_control_signals_map_to_pause_or_abort(error: BaseException, expected: str) -> None:
    store = FakeStore()
    workspace = FakeWorkspace()
    executor = FakeExecutor()
    planner = RaisingPlanner(error)
    run = make_run(store, workspace, executor, planner=planner)

    result = await run.start()

    assert result.status == expected
    assert result.detail == str(error)
    assert store.runs[RUN_ID].status == expected
    if expected == "aborted":
        assert workspace.disposed
        assert executor.disposed == 1
    else:
        assert workspace.disposed == []
        assert executor.disposed == 1
    assert (await run.status()).status == expected


async def test_executor_reserved_payload_keys_are_not_persisted() -> None:
    store = FakeStore()
    executor = FakeExecutor(
        {
            TASK_1: TaskOutcome.committed(
                payload={
                    "run": {"bad": True},
                    "task": "bad",
                    "attempts": "bad",
                    "request": {"goal": "evil"},
                    "keep": 1,
                }
            )
        }
    )
    run = make_run(store, FakeWorkspace(), executor)

    await run.start(tasks=[spec("one")])

    raw = store.tasks[TASK_1].payload
    assert raw["keep"] == 1
    assert raw["task"] == {"constraints": [], "depends_on": []}
    assert isinstance(raw["attempts"], list)
    assert raw["request"]["goal"] == "Add pagination"
    assert "bad" not in raw["run"]
    read = await run.status()
    assert read.tasks[0].payload == {"keep": 1}


async def test_status_exposes_planning_distinctly() -> None:
    store = FakeStore()
    seed_run(store, status="planning")
    seed_planned_task(store)

    status = await make_run(store, FakeWorkspace(), FakeExecutor()).status()

    assert status.status == "planning"
    assert [task.status for task in status.tasks] == ["planned"]


def test_a_finished_attempt_cannot_precede_its_start() -> None:
    with pytest.raises(TaskStateError):
        TaskAttempt(number=1, started_at=NOW, status="failed", finished_at=NOW - timedelta(minutes=1))


def test_a_malformed_stored_attempt_payload_is_rejected() -> None:
    row = CodingTask(
        id=TASK_1,
        run_id=RUN_ID,
        sequence=1,
        goal="one",
        status="planned",
        created_at=NOW.isoformat(),
        updated_at=NOW.isoformat(),
        payload={"attempts": "not-a-list"},
    )

    with pytest.raises(TaskStateError):
        RunTask.from_stored(row)


def test_task_state_machine_rejects_skipping_verification_and_restarting_committed() -> None:
    task = RunTask.create(
        task_id=TASK_1,
        run_id=RUN_ID,
        sequence=1,
        goal="one",
        created_at=NOW,
    ).plan(at=NOW)
    editing = task.begin_attempt(started_at=NOW)

    with pytest.raises(TaskStateError):
        editing.commit(at=NOW)

    committed = editing.begin_verifying(at=NOW).commit(at=NOW, verifier_verdict="pass")

    with pytest.raises(TaskStateError):
        committed.begin_attempt(started_at=NOW)
    with pytest.raises(TaskStateError):
        committed.fail(at=NOW)


def test_scheduler_orders_dependencies_before_dependents_and_is_sequential() -> None:
    scheduler = Scheduler(max_tasks=4)
    tasks = [
        _task(1, TASK_1, depends_on=(TASK_3,)),
        _task(2, TASK_2),
        _task(3, TASK_3),
    ]

    ordered = scheduler.order(tasks)

    assert [task.id for task in ordered] == [TASK_2, TASK_3, TASK_1]
    assert scheduler.max_parallel == 1
    assert scheduler.next_task(ordered).id == TASK_2
    committed = [replace(ordered[0], status="committed"), ordered[1], ordered[2]]
    assert scheduler.next_task(committed).id == TASK_3


def test_scheduler_refuses_more_tasks_than_the_ceiling_and_dependency_cycles() -> None:
    scheduler = Scheduler(max_tasks=2)
    with pytest.raises(TaskLimitExceeded) as caught:
        scheduler.order([_task(1, TASK_1), _task(2, TASK_2), _task(3, TASK_3)])
    assert caught.value.code == "task_limit_exceeded"

    cycle = [_task(1, TASK_1, depends_on=(TASK_2,)), _task(2, TASK_2, depends_on=(TASK_1,))]
    with pytest.raises(TaskDependencyCycleError) as cycle_caught:
        Scheduler().order(cycle)
    assert cycle_caught.value.code == "task_dependency_cycle"

    with pytest.raises(SchedulerError):
        Scheduler().order([_task(1, TASK_1), _task(1, TASK_2)])


async def test_a_run_never_builds_a_chat_store_or_a_checkpointer(monkeypatch: pytest.MonkeyPatch) -> None:
    from orchid_ai import checkpointing
    from orchid_ai.persistence import factory as persistence_factory

    touched: list[str] = []

    def spy(name: str):
        def record(*args: Any, **kwargs: Any) -> Any:
            touched.append(name)
            raise AssertionError(f"chat infrastructure was used: {name}")

        return record

    monkeypatch.setattr(persistence_factory, "build_chat_storage", spy("chat_storage"))
    monkeypatch.setattr(checkpointing, "build_checkpointer", spy("checkpointer"))

    store = FakeStore()
    run = make_run(store, FakeWorkspace(), FakeExecutor())
    result = await run.start(tasks=[spec("one")])

    assert result.status == "completed"
    assert touched == []


def test_run_modules_import_no_framework_chat_or_checkpoint_module() -> None:
    run_root = Path(__file__).resolve().parents[2] / "src" / "orchid_coding" / "run"
    offenders: list[str] = []
    for path in sorted(run_root.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            modules: list[str] = []
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                modules = [node.module]
            for module in modules:
                if module.startswith(("orchid_ai", "langgraph", "checkpoint")):
                    offenders.append(f"{path.name} imports {module}")

    assert offenders == []


def _task(sequence: int, task_id: str, *, depends_on: tuple[str, ...] = ()) -> RunTask:
    return RunTask.create(
        task_id=task_id,
        run_id=RUN_ID,
        sequence=sequence,
        goal=f"task {sequence}",
        depends_on=depends_on,
        created_at=NOW,
    ).plan(at=NOW)
