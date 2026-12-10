"""Run-session, task state machine and scheduler tests with controlled fakes.

Everything here is local: no git worktree, no Docker, no model and no CLI. The
adapters are replaced at their ports, and the store fake refuses any call the
session was not expected to make.
"""

from __future__ import annotations

import ast
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from orchid_coding.run import (
    BudgetSnapshot,
    CodingRunResult,
    CodingTaskSpec,
    DeadlineExceeded,
    OrchidCodingRun,
    RunContext,
    RunExecutionError,
    RunNotResumableError,
    RunStateError,
    RunTask,
    Scheduler,
    SchedulerError,
    TaskDependencyCycleError,
    TaskLimitExceeded,
    TaskOutcome,
    TaskStateError,
    WorkspaceSnapshot,
)
from orchid_coding.store import CodingRun, CodingTask, OrchidCodingStore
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
        self.calls: list[str] = []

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
        run = self.runs[run_id]
        self.runs[run_id] = replace(run, **changes, updated_at=at)
        return self.runs[run_id]

    async def get_run(self, run_id: str) -> CodingRun | None:
        self.calls.append("get_run")
        return self.runs.get(run_id)

    async def create_task(self, task: CodingTask) -> CodingTask:
        self.calls.append("create_task")
        assert task.id not in self.tasks, f"duplicate task {task.id}"
        self.tasks[task.id] = task
        return task

    async def update_task(self, task_id: str, *, at: str, **changes: Any) -> CodingTask:
        self.calls.append("update_task")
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


_UNUSED_STORE_METHODS = (
    "list_runs",
    "record_edit",
    "list_edits",
    "create_approval",
    "get_pending_approval",
    "decide_approval",
    "list_approvals",
    "mark_resume_requested",
    "find_unresumed_approvals",
    "record_usage",
    "usage_windows",
    "record_context_manifest",
    "list_context_manifests",
    "record_decision",
    "list_decisions",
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
        self.snapshots = 0
        self.snapshot_error: Exception | None = None

    def create(self, run_id: str) -> OrchidWorkspace:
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
        return WorkspaceSnapshot(diff=DIFF, head_sha=HEAD_SHA)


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


class FakeBudget:
    def __init__(self) -> None:
        self.exhausted = False
        self.snapshots = 0

    async def snapshot(self) -> BudgetSnapshot:
        self.snapshots += 1
        return BudgetSnapshot(calls=self.snapshots, prompt_tokens=10, completion_tokens=5, exhausted=self.exhausted)


def make_run(
    store: FakeStore,
    workspace: FakeWorkspace | None = None,
    executor: FakeExecutor | None = None,
    *,
    clock: FakeClock | None = None,
    budget: FakeBudget | None = None,
    deadline_minutes: int = 90,
    max_tasks: int = 12,
) -> OrchidCodingRun:
    return OrchidCodingRun(
        run_id=RUN_ID,
        spec=CodingTaskSpec(
            goal="Add pagination",
            acceptance=("pytest tests/test_users.py",),
            target_paths=("src/app.py",),
            constraints=("no new dependency",),
        ),
        store=store,
        workspace=workspace or FakeWorkspace(),
        executor=executor or FakeExecutor(),
        clock=clock or FakeClock(),
        budget=budget,
        max_tasks=max_tasks,
        deadline_minutes=deadline_minutes,
        cancel_poll_seconds=0.01,
    )


def spec(goal: str, *, depends_on: tuple[int, ...] = ()) -> CodingTaskSpec:
    return CodingTaskSpec(goal=goal, depends_on=depends_on)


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

    result = await run.start(tasks=[spec("one"), spec("two")])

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


async def test_resume_starts_at_the_first_uncommitted_task_and_keeps_the_attempt_history() -> None:
    store = FakeStore()
    first_executor = FakeExecutor({TASK_2: TaskOutcome.paused(approval_id="approval-1", detail="destructive edit")})
    first_run = make_run(store, FakeWorkspace(), first_executor)

    paused = await first_run.start(tasks=[spec("one"), spec("two"), spec("three")])

    assert paused.status == "paused"
    assert paused.approval_id == "approval-1"
    assert [task_id for task_id, _ in first_executor.calls] == [TASK_1, TASK_2]
    assert [task.status for task in paused.tasks] == ["committed", "editing", "planned"]
    assert first_executor.disposed == 1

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
