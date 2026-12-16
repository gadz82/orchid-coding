"""Durable run events: sanitization, recorder, lifecycle and orchestration wiring."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from langchain_core.messages import AIMessage

from orchid_coding.config.schema import (
    CodingConfig,
    EventsConfig,
    LimitsConfig,
    ReviewConfig,
    RoleConfig,
    RolesConfig,
)
from orchid_coding.edit.ir import EditResult
from orchid_coding.facade import OrchidCodingAgent
from orchid_coding.run.events import (
    APPROVAL_DECIDED,
    APPROVAL_PENDING,
    EDIT_APPLIED,
    EDIT_FAILED,
    EDIT_PROPOSED,
    REVIEW_OUTCOME,
    RUN_ABORTED,
    RUN_CANCELLED,
    RUN_COMPLETED,
    RUN_DEADLINE,
    RUN_ERROR,
    RUN_FAILED,
    RUN_PARTIAL,
    RUN_PAUSED,
    RUN_QUEUED,
    RUN_RESUMED,
    RUN_STARTED,
    TASK_FINISHED,
    TASK_STARTED,
    VERIFICATION_RESULT,
    VERIFICATION_STARTED,
    RunEventRecorder,
    clip_event_text,
    edit_event_payload,
    event_json,
    run_event_payload,
    sanitize_event_payload,
    task_event_payload,
    verification_event_payload,
)
from orchid_coding.run.orchestrator import CodingOrchestrator
from orchid_coding.run.pause import (
    CodingApprovalDecision,
    CodingApprovalRequest,
    PauseManager,
)
from orchid_coding.run.session import OrchidCodingRun, RunExecutionError
from orchid_coding.run.task import CodingTaskSpec, TaskOutcome
from orchid_coding.store import CodingRun, OrchidSQLiteCodingStore
from tests.cli.test_commands import RecordingEmitter
from tests.run.test_orchestrator import (
    FakeApplier,
    FakeApplierFactory,
    FakeClock,
    FakeModelFactory,
    FakePauseManager,
    FakeSandbox,
    FakeStore,
    _context,
    _fail,
    _implementer_json,
    _ok,
    _real_assembler,
    _roles,
    _task,
)
from tests.run.test_review_flow import _reviewed
from tests.run.test_session import (
    FakeClock as SessionFakeClock,
)
from tests.run.test_session import (
    FakeExecutor as SessionFakeExecutor,
)
from tests.run.test_session import (
    FakeWorkspace as SessionFakeWorkspace,
)
from tests.run.test_session import (
    make_run,
)
from tests.run.test_session import (
    spec as session_spec,
)

SECRET = "sk-" + "a" * 24
IMPLEMENTER_MODEL = "implementer-model"
REVIEWER_MODEL = "reviewer-model"


class RecordingRecorder:
    def __init__(self) -> None:
        self.events: list[tuple[str, str, dict[str, Any]]] = []

    async def emit(self, run_id: str, event_type: str, payload: Any = None, *, at: str | None = None) -> None:
        del at
        self.events.append((run_id, event_type, dict(payload or {})))

    def types(self) -> list[str]:
        return [event_type for _, event_type, _ in self.events]


class RecordingNotifier:
    def __init__(self) -> None:
        self.events: list[Any] = []

    async def notify(self, event: Any) -> None:
        self.events.append(event)


class FailingStore:
    async def append_run_event(self, *args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("event storage down")


class MissingStore:
    pass


# ── Sanitization and builders ──────────────────────────────────


def test_payload_sanitization_redacts_bounds_omits_unsafe_fields_and_is_json_safe() -> None:
    payload = sanitize_event_payload(
        {
            "detail": f"token {SECRET} /fake/worktrees/run-1/src/app.py " + "x" * 900,
            "workspace_path": "/fake/worktrees/run-1",
            "worktree_path": "/fake/worktrees/run-1",
            "diff": "diff --git a/src/app.py b/src/app.py",
            "new_text": "def build():\n    return 1\n",
            "stdout": "raw output",
            "stderr": "raw error",
            "content": "raw content",
            "prompt": "system prompt",
            "nested": {"api_key": SECRET, "stdout": "drop me", "safe": [1, True, None]},
            "path": "/fake/worktrees/run-1/src/app.py",
            "bad_float": float("nan"),
            "unknown": object(),
            "large": "y" * 1000,
        }
    )

    assert SECRET not in json.dumps(payload)
    assert "sk-" not in json.dumps(payload)
    assert len(payload["detail"]) <= 500
    assert len(payload["large"]) <= 500
    assert payload["detail"].endswith("...")
    assert "/fake/worktrees" not in payload["detail"]
    assert "app.py" in payload["detail"]
    assert payload["path"] == "app.py"
    for omitted in ("workspace_path", "worktree_path", "diff", "new_text", "stdout", "stderr", "content", "prompt"):
        assert omitted not in payload
    assert "stdout" not in payload["nested"]
    assert "api_key" in payload["nested"] and SECRET not in str(payload["nested"])
    assert payload["nested"]["safe"] == [1, True, None]
    assert payload["bad_float"] is None
    assert isinstance(payload["unknown"], str)
    json.dumps(payload)  # must remain JSON-serializable


def test_payload_builders_are_compact_and_event_json_is_canonical() -> None:
    assert clip_event_text("abc", limit=4) == "abc"
    assert clip_event_text("abcdef", limit=4) == "a..."
    assert clip_event_text(f"token {SECRET}") == "token [REDACTED:openai-key]"

    run_payload = run_event_payload("completed", detail="done", report_path="/tmp/reports/run-1.md")
    assert run_payload["status"] == "completed"
    assert run_payload["detail"] == "done"
    assert run_payload["report_path"] == "run-1.md"

    task_payload = task_event_payload("task-1", 2, 3, status="committed", verdict="pass", detail="ok")
    assert task_payload["task_id"] == "task-1"
    assert task_payload["sequence"] == 2
    assert task_payload["attempt"] == 3
    assert task_payload["status"] == "committed"
    assert task_payload["verdict"] == "pass"
    assert task_payload["verifier_verdict"] == "pass"

    edit_payload = edit_event_payload(
        "task-1",
        "src/app.py",
        "replace",
        symbol="build",
        kind="function",
        rationale="fix",
        before_hash="a" * 64,
        after_hash="b" * 64,
    )
    assert edit_payload["path"] == "src/app.py"
    assert edit_payload["before_hash"] == "a" * 12
    assert "new_text" not in edit_payload

    verification = verification_event_payload(
        "task-1",
        "pytest -q",
        argv=["pytest", "-q"],
        exit_code=1,
        duration_ms=12,
        timed_out=False,
        output_excerpt=f"failure {SECRET} " + "z" * 1000 + " /fake/worktrees/run-1/src/app.py",
    )
    assert verification["exit_code"] == 1
    assert verification["duration_ms"] == 12
    assert verification["timed_out"] is False
    assert len(verification["output_excerpt"]) <= 500
    assert SECRET not in verification["output_excerpt"]
    assert "/fake/worktrees" not in verification["output_excerpt"]

    from orchid_coding.store import CodingRunEvent

    event = CodingRunEvent(
        run_id="run-1",
        seq=1,
        event_type="run.completed",
        payload={"status": "completed"},
        created_at="2026-01-01T00:00:00+00:00",
    )
    encoded = event_json(event)
    assert encoded == json.dumps(
        {
            "run_id": "run-1",
            "seq": 1,
            "type": "run.completed",
            "timestamp": "2026-01-01T00:00:00+00:00",
            "payload": {"status": "completed"},
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )


# ── Recorder ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_recorder_emits_sanitized_events_with_retention_and_notifies(tmp_path: Path) -> None:
    store = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    await store.open()
    notifier = RecordingNotifier()
    clock = FakeClock(datetime(2026, 1, 1, 12, 0, tzinfo=UTC))
    recorder = RunEventRecorder(store, retention_limit=2, notifier=notifier, clock=clock)
    try:
        first = await recorder.emit(
            "run-1",
            "run.started",
            {"status": "running", "detail": f"secret {SECRET} " + "x" * 900},
        )
        second = await recorder.emit("run-1", "task.started", {"task_id": "task-1"})
        third = await recorder.emit("run-1", "run.completed", {"status": "completed"})
        listed = await store.list_run_events("run-1")
    finally:
        await store.close()

    assert [first.seq, second.seq, third.seq] == [1, 2, 3]
    assert first.created_at == "2026-01-01T12:00:00+00:00"
    assert SECRET not in str(first.payload)
    assert len(first.payload["detail"]) <= 500
    assert [item.seq for item in listed] == [2, 3]
    assert [event.seq for event in notifier.events] == [1, 2, 3]


@pytest.mark.asyncio
async def test_recorder_swallows_append_and_notifier_failures(tmp_path: Path) -> None:
    recorder = RunEventRecorder(FailingStore(), notifier=RecordingNotifier())  # type: ignore[arg-type]
    assert await recorder.emit("run-1", "run.started", {"status": "running"}) is None
    missing = RunEventRecorder(MissingStore())  # type: ignore[arg-type]
    assert await missing.emit("run-1", "run.started", {"status": "running"}) is None

    store = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    await store.open()
    try:

        class BrokenNotifier:
            async def notify(self, event: Any) -> None:
                raise RuntimeError("subscriber down")

        recorder = RunEventRecorder(store, notifier=BrokenNotifier())
        event = await recorder.emit("run-1", "run.started", {"status": "running"})
        listed = await store.list_run_events("run-1")
    finally:
        await store.close()

    assert event is not None and event.seq == 1
    assert [item.seq for item in listed] == [1]


# ── Session lifecycle ─────────────────────────────────────────


def _session(
    run_id: str,
    store: OrchidSQLiteCodingStore,
    workspace: Any,
    executor: Any,
    *,
    clock: Any | None = None,
    deadline_minutes: int = 90,
) -> OrchidCodingRun:
    return OrchidCodingRun(
        run_id=run_id,
        spec=session_spec("one"),
        store=store,
        workspace=workspace,
        executor=executor,
        clock=clock or SessionFakeClock(),
        planner=None,
        budget=None,
        max_tasks=12,
        deadline_minutes=deadline_minutes,
        cancel_poll_seconds=0.01,
    )


@pytest.mark.asyncio
async def test_session_emits_started_completed_and_resumed_events(tmp_path: Path) -> None:
    store = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    await store.open()
    try:
        run = _session("run-1", store, SessionFakeWorkspace(), SessionFakeExecutor())
        result = await run.start(tasks=[session_spec("one")])
        started = await store.list_run_events("run-1")

        paused_executor = SessionFakeExecutor({"run-2-task-001": _session_paused()})
        paused_run = _session("run-2", store, SessionFakeWorkspace(), paused_executor)
        paused = await paused_run.start(tasks=[session_spec("one")])
        after_pause = await store.list_run_events("run-2")
        resumed_run = _session("run-2", store, SessionFakeWorkspace(), SessionFakeExecutor())
        completed = await resumed_run.resume()
        after_resume = await store.list_run_events("run-2")
    finally:
        await store.close()

    assert result.status == "completed"
    assert [event.event_type for event in started] == [RUN_STARTED, RUN_COMPLETED]
    assert [event.seq for event in started] == [1, 2]
    assert started[0].payload["status"] == "running"
    assert started[1].payload["status"] == "completed"
    assert paused.status == "paused"
    assert [event.event_type for event in after_pause] == [RUN_STARTED, RUN_PAUSED]
    assert after_pause[1].payload["approval_id"] == "approval-pause"
    assert completed.status == "completed"
    assert [event.event_type for event in after_resume] == [
        RUN_STARTED,
        RUN_PAUSED,
        RUN_RESUMED,
        RUN_COMPLETED,
    ]
    assert [event.seq for event in after_resume] == [1, 2, 3, 4]


def _session_paused():
    from orchid_coding.run.task import TaskOutcome

    return TaskOutcome.paused(approval_id="approval-pause", detail="approval required")


@pytest.mark.asyncio
async def test_session_emits_deadline_cancellation_and_error_events(tmp_path: Path) -> None:
    store = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    await store.open()
    try:
        clock = SessionFakeClock()
        executor = SessionFakeExecutor()

        async def burn_deadline(task: Any) -> None:
            if task.sequence == 1:
                clock.advance(minutes=2)

        executor.on_execute = burn_deadline
        deadline_run = make_run(
            store,
            SessionFakeWorkspace(),
            executor,
            clock=clock,
            deadline_minutes=1,
        )
        deadline_result = await deadline_run.start(tasks=[session_spec("one"), session_spec("two")])
        deadline_events = await store.list_run_events("run-1")

        # A second store keeps each lifecycle scenario's event sequence independent.
        other_store = OrchidSQLiteCodingStore(tmp_path / "other.db")
        await other_store.open()
        try:
            cancel_executor = SessionFakeExecutor()
            cancel_run = make_run(other_store, SessionFakeWorkspace(), cancel_executor)

            async def cancel_during(task: Any) -> None:
                if task.sequence == 1:
                    await cancel_run.cancel()

            cancel_executor.on_execute = cancel_during
            cancel_result = await cancel_run.start(tasks=[session_spec("one"), session_spec("two")])
            cancel_events = await other_store.list_run_events("run-1")

            failed_store = OrchidSQLiteCodingStore(tmp_path / "failed.db")
            await failed_store.open()
            try:
                failing = SessionFakeExecutor({"run-1-task-001": RuntimeError("boom")})
                failed_run = make_run(failed_store, SessionFakeWorkspace(), failing)
                with pytest.raises(RunExecutionError):
                    await failed_run.start(tasks=[session_spec("one")])
                failed_result = await failed_run.status()
                failed_events = await failed_store.list_run_events("run-1")
            finally:
                await failed_store.close()
        finally:
            await other_store.close()
    finally:
        await store.close()

    assert deadline_result.status == "aborted"
    assert [event.event_type for event in deadline_events] == [RUN_STARTED, RUN_DEADLINE, RUN_ABORTED]
    assert deadline_events[1].payload["detail"] == "deadline exceeded"
    assert deadline_events[2].payload["status"] == "aborted"

    assert cancel_result.status == "aborted"
    assert [event.event_type for event in cancel_events] == [RUN_STARTED, RUN_CANCELLED]
    assert cancel_events[1].payload["status"] == "aborted"

    assert failed_result.status == "failed"
    assert [event.event_type for event in failed_events] == [RUN_STARTED, RUN_ERROR, RUN_FAILED]
    assert "boom" in str(failed_events[1].payload)
    assert failed_events[2].payload["status"] == "failed"


@pytest.mark.asyncio
async def test_session_emits_partial_for_a_failed_task_after_a_committed_task(tmp_path: Path) -> None:
    store = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    await store.open()
    try:
        executor = SessionFakeExecutor({"run-1-task-002": TaskOutcome.failed(detail="tests failed")})
        run = _session("run-1", store, SessionFakeWorkspace(), executor)
        result = await run.start(tasks=[session_spec("one"), session_spec("two")])
        events = await store.list_run_events("run-1")
    finally:
        await store.close()

    assert result.status == "partial"
    assert [event.event_type for event in events] == [RUN_STARTED, RUN_PARTIAL]
    assert events[1].payload["status"] == "partial"
    assert "tests failed" in events[1].payload["detail"]


@pytest.mark.asyncio
async def test_session_event_append_failure_never_changes_the_run_outcome(tmp_path: Path) -> None:
    store = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    await store.open()

    class FailingRecorder:
        async def emit(self, run_id: str, event_type: str, payload: Any = None, *, at: str | None = None) -> None:
            raise RuntimeError("event sink down")

    run = OrchidCodingRun(
        run_id="run-1",
        spec=CodingTaskSpec(goal="one"),
        store=store,
        workspace=SessionFakeWorkspace(),
        executor=SessionFakeExecutor(),
        clock=FakeClock(),
        planner=None,
        budget=None,
        max_tasks=12,
        deadline_minutes=90,
        cancel_poll_seconds=0.01,
        recorder=FailingRecorder(),
    )
    try:
        result = await run.start(tasks=[session_spec("one")])
    finally:
        await store.close()

    assert result.status == "completed"


# ── Orchestrator events ───────────────────────────────────────


def _orchestrator_with_recorder(
    store: FakeStore,
    factory: FakeModelFactory,
    sandbox: FakeSandbox,
    recorder: RecordingRecorder,
    *,
    limits: LimitsConfig | None = None,
    pause_manager: FakePauseManager | None = None,
    applier_factory: FakeApplierFactory | None = None,
    roles: Any = None,
    review_config: ReviewConfig | None = None,
) -> CodingOrchestrator:
    return CodingOrchestrator(
        roles=roles or _roles(),
        model_factory=factory,
        store=store,
        sandbox=sandbox,
        applier_factory=applier_factory or FakeApplierFactory(),
        pause_manager=pause_manager,
        limits=limits or LimitsConfig(),
        clock=FakeClock(),
        assembler_factory=_real_assembler,
        review_config=review_config,
        recorder=recorder,
    )


@pytest.mark.asyncio
async def test_orchestrator_emits_task_edit_and_verification_events(tmp_path: Path) -> None:
    recorder = RecordingRecorder()
    store = FakeStore()
    factory = FakeModelFactory({IMPLEMENTER_MODEL: [AIMessage(content=_implementer_json())]})
    sandbox = FakeSandbox([_ok(stdout="all good")])
    orchestrator = _orchestrator_with_recorder(store, factory, sandbox, recorder)

    outcome = await orchestrator.execute(_task(), _context(tmp_path))

    assert outcome.status == "committed"
    types = recorder.types()
    assert types[:6] == [
        TASK_STARTED,
        EDIT_PROPOSED,
        EDIT_APPLIED,
        VERIFICATION_STARTED,
        VERIFICATION_RESULT,
        TASK_FINISHED,
    ]
    by_type = {event_type: payload for _, event_type, payload in recorder.events}
    assert by_type[TASK_STARTED]["task_id"] == "run-1-task-001"
    assert by_type[TASK_STARTED]["sequence"] == 1
    assert by_type[TASK_STARTED]["attempt"] == 1
    assert by_type[EDIT_PROPOSED]["path"] == "src/app.py"
    assert by_type[EDIT_PROPOSED]["op"] == "replace"
    assert by_type[EDIT_PROPOSED]["symbol"] == "build"
    assert by_type[EDIT_PROPOSED]["kind"] == "function"
    assert by_type[EDIT_APPLIED]["before_hash"] == "b" * 12
    assert by_type[EDIT_APPLIED]["after_hash"] == "c" * 12
    assert "new_text" not in by_type[EDIT_APPLIED]
    assert by_type[VERIFICATION_RESULT]["exit_code"] == 0
    assert by_type[VERIFICATION_RESULT]["duration_ms"] == 1
    assert by_type[VERIFICATION_RESULT]["output_excerpt"] == "all good"
    assert by_type[TASK_FINISHED]["status"] == "committed"
    assert by_type[TASK_FINISHED]["verdict"] == "pass"
    serialized = json.dumps([payload for _, _, payload in recorder.events])
    assert str(tmp_path) not in serialized
    assert "def build" not in serialized


@pytest.mark.asyncio
async def test_orchestrator_emits_bounded_redacted_verification_failure_and_task_finish(tmp_path: Path) -> None:
    recorder = RecordingRecorder()
    factory = FakeModelFactory({IMPLEMENTER_MODEL: [AIMessage(content=_implementer_json())]})
    sandbox = FakeSandbox([_fail(stderr=f"boom {SECRET} " + "z" * 1200)])
    orchestrator = _orchestrator_with_recorder(
        FakeStore(),
        factory,
        sandbox,
        recorder,
        limits=LimitsConfig(max_attempts_per_task=1),
        pause_manager=FakePauseManager(),
    )

    outcome = await orchestrator.execute(_task(), _context(tmp_path))

    assert outcome.status == "paused"
    types = recorder.types()
    assert VERIFICATION_RESULT in types
    assert TASK_FINISHED in types
    result_payload = next(payload for _, event_type, payload in recorder.events if event_type == VERIFICATION_RESULT)
    assert result_payload["exit_code"] == 1
    assert len(result_payload["output_excerpt"]) <= 500
    assert SECRET not in result_payload["output_excerpt"]
    assert "[REDACTED:" in result_payload["output_excerpt"]
    finished = next(payload for _, event_type, payload in recorder.events if event_type == TASK_FINISHED)
    assert finished["status"] == "paused"
    assert "attempt ceiling" in finished["detail"]


@pytest.mark.asyncio
async def test_orchestrator_emits_edit_failure_event_without_applying(tmp_path: Path) -> None:
    recorder = RecordingRecorder()
    factory = FakeModelFactory({IMPLEMENTER_MODEL: [AIMessage(content=_implementer_json())]})
    applier = FakeApplier([EditResult(ok=False, error_code="stale_anchor", error_detail="stale anchor")])
    orchestrator = _orchestrator_with_recorder(
        FakeStore(),
        factory,
        FakeSandbox(),
        recorder,
        limits=LimitsConfig(max_attempts_per_task=1),
        pause_manager=FakePauseManager(),
        applier_factory=FakeApplierFactory(applier),
    )

    outcome = await orchestrator.execute(_task(), _context(tmp_path))

    assert outcome.status == "paused"
    types = recorder.types()
    assert EDIT_PROPOSED in types
    assert EDIT_FAILED in types
    assert EDIT_APPLIED not in types
    failed = next(payload for _, event_type, payload in recorder.events if event_type == EDIT_FAILED)
    assert failed["error_code"] == "stale_anchor"
    assert "stale anchor" in failed["detail"]


@pytest.mark.asyncio
async def test_orchestrator_emits_review_outcome_event_with_model_and_bounded_rationale(tmp_path: Path) -> None:
    recorder = RecordingRecorder()
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.py").write_text("def build():\n    return 0\n", encoding="utf-8")
    factory = FakeModelFactory(
        {
            IMPLEMENTER_MODEL: [AIMessage(content=_implementer_json(new_text="def build():\n    return 1\n"))],
            REVIEWER_MODEL: [
                AIMessage(content=json.dumps({"decision": "approve", "rationale": "looks good " + "r" * 900}))
            ],
        }
    )
    orchestrator = _orchestrator_with_recorder(
        FakeStore(),
        factory,
        FakeSandbox([_ok()]),
        recorder,
        roles=_reviewed(),
        review_config=ReviewConfig(mode="always"),
    )

    outcome = await orchestrator.execute(_task(), _context(root))

    assert outcome.status == "committed"
    review = next(payload for _, event_type, payload in recorder.events if event_type == REVIEW_OUTCOME)
    assert review["decision"] == "approve"
    assert review["model"] == REVIEWER_MODEL
    assert review["task_id"] == "run-1-task-001"
    assert review["attempt"] == 1
    assert len(review["rationale"]) <= 500


# ── Pause manager and facade wiring ───────────────────────────


@pytest.mark.asyncio
async def test_pause_manager_emits_approval_pending_and_decided_once(tmp_path: Path) -> None:
    store = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    await store.open()
    clock = FakeClock()
    manager = PauseManager(store, clock=clock)
    run = await store.create_run(
        CodingRun(
            id="run-1",
            goal="Fix",
            status="running",
            workspace_path="/fake/worktrees/run-1",
            created_at=clock.now().isoformat(),
            updated_at=clock.now().isoformat(),
        )
    )
    try:
        outcome = await manager.pause(
            run,
            CodingApprovalRequest(
                run_id="run-1",
                task_id="run-1-task-001",
                kind="edit",
                summary="approve edit",
                risk="medium",
            ),
        )
        assert outcome.approval is not None
        pending = await store.list_run_events("run-1")
        decision = await manager.decide(
            "run-1",
            outcome.approval.id,
            CodingApprovalDecision(decision="approve", remember=True),
        )
        assert decision.status == "decided"
        decided = await store.list_run_events("run-1")
        await manager.decide(
            "run-1",
            outcome.approval.id,
            CodingApprovalDecision(decision="approve", remember=True),
        )
        after_idempotent = await store.list_run_events("run-1")
    finally:
        await store.close()

    assert [event.event_type for event in pending] == [APPROVAL_PENDING]
    assert pending[0].payload["approval_id"] == outcome.approval.id
    assert pending[0].payload["kind"] == "edit"
    assert pending[0].payload["summary"] == "approve edit"
    assert pending[0].payload["risk"] == "medium"
    assert [event.event_type for event in decided] == [APPROVAL_PENDING, APPROVAL_DECIDED]
    assert decided[1].payload["decision"] == "approve"
    assert decided[1].payload["remember"] is True
    assert [event.event_type for event in after_idempotent] == [APPROVAL_PENDING, APPROVAL_DECIDED]


@pytest.mark.asyncio
async def test_facade_submit_emits_queued_event_and_failure_emits_terminal_failed(tmp_path: Path) -> None:
    store = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    config = CodingConfig(
        events=EventsConfig(retention_events=20),
        roles=RolesConfig(
            planner=RoleConfig(agent="planner-agent"),
            implementer=RoleConfig(agent="implementer-agent"),
            verifier=RoleConfig(agent="verifier-agent"),
        ),
    )
    notifier = RecordingNotifier()
    facade = OrchidCodingAgent(
        config=config,
        roles=_roles(),
        store=store,
        workspace=object(),  # type: ignore[arg-type]
        signal_emitter=RecordingEmitter(),
        clock=FakeClock(),
        event_notifier=notifier,
    )
    try:
        await facade._ensure_open()
        run_id = await facade.submit(CodingTaskSpec(goal="Fix"))
        queued = await store.list_run_events(run_id)
        await facade.record_submission_failure("failed-run", {"goal": "Fix"}, "dispatch failed")
        failed = await store.list_run_events("failed-run")
    finally:
        await facade.close()

    assert [event.event_type for event in queued] == [RUN_QUEUED]
    assert queued[0].payload["status"] == "queued"
    assert [event.event_type for event in notifier.events] == [RUN_QUEUED, RUN_FAILED]
    assert [event.event_type for event in failed] == [RUN_FAILED]
    assert failed[0].payload["status"] == "failed"
    assert failed[0].payload["detail"] == "dispatch failed"
