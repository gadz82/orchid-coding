"""Live feedback: active delivery, audit, sync refusal, Bloom signal and durable CLI path."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar

import pytest
from langchain_core.messages import AIMessage
from pydantic import PrivateAttr
from typer.testing import CliRunner

import orchid_coding.facade as facade_module
from orchid_coding.bloom.runner import CodingJobRunner, RunnerError
from orchid_coding.cli.app import build_app
from orchid_coding.facade import CodingFacadeError, OrchidCodingAgent
from orchid_coding.run.pause import CodingApprovalDecision, CodingApprovalRequest
from orchid_coding.run.session import (
    CodingTaskSpec,
    FeedbackInvalidError,
    FeedbackNotActiveError,
    OrchidCodingRun,
)
from orchid_coding.run.task import RunTask, TaskOutcome
from tests.cli.test_commands import FakeGit, FakeSandbox, _write_config
from tests.run.test_orchestrator import (
    IMPLEMENTER_MODEL,
    ScriptedChatModel,
    _implementer_json,
    _ok,
    _orchestrator,
)
from tests.run.test_orchestrator import (
    FakeSandbox as OrchestratorSandbox,
)
from tests.run.test_orchestrator import (
    FakeStore as OrchestratorStore,
)
from tests.run.test_orchestrator import (
    _context as _orch_context,
)
from tests.run.test_orchestrator import (
    _task as _orch_task,
)

RUNNER = CliRunner()


async def _wait_for(predicate: Any, *, timeout: float = 3.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError("timed out waiting for feedback test condition")
        await asyncio.sleep(0.01)


class BlockingOrchestrator:
    """A facade planner/executor that waits for a test-controlled release."""

    instances: ClassVar[list[BlockingOrchestrator]] = []
    pause_first: ClassVar[bool] = False

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.feedback: list[str | None] = []
        self.executed = 0
        self.paused = False
        self.disposed = 0
        type(self).instances.append(self)

    async def plan(self, context: Any) -> list[CodingTaskSpec]:
        return [context.request]

    async def execute(self, task: RunTask, context: Any) -> TaskOutcome:
        self.executed += 1
        self.started.set()
        await self.release.wait()
        if type(self).pause_first and not self.paused:
            self.paused = True
            type(self).pause_first = False
            store = self.kwargs["store"]
            manager = self.kwargs["pause_manager"]
            run = await store.get_run(task.run_id)
            assert run is not None
            outcome = await manager.pause(
                run,
                CodingApprovalRequest(
                    run_id=run.id,
                    task_id=task.id,
                    kind="command",
                    summary="approve the command",
                    risk="high",
                ),
            )
            assert outcome.approval is not None
            return TaskOutcome.paused(approval_id=outcome.approval.id, detail="approval required")
        live = context.feedback_take() if context.feedback_take is not None else context.feedback
        self.feedback.append(live)
        return TaskOutcome.committed(verifier_verdict="pass")

    async def dispose(self) -> None:
        self.disposed += 1
        sandbox = self.kwargs.get("sandbox")
        if sandbox is not None:
            await sandbox.dispose()


@pytest.fixture(autouse=True)
def _reset_feedback_fakes() -> None:
    BlockingOrchestrator.instances.clear()
    BlockingOrchestrator.pause_first = False
    FakeGit.instances.clear()


def _build_facade(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    orchestrator_cls: type[Any] = BlockingOrchestrator,
    store: Any | None = None,
    signal_emitter: Any | None = None,
    sandbox: Any | None = None,
) -> tuple[OrchidCodingAgent, Path]:
    config = _write_config(tmp_path)
    monkeypatch.setattr(facade_module, "WorkspaceGit", FakeGit)
    monkeypatch.setattr(facade_module, "CodingOrchestrator", orchestrator_cls)
    facade = OrchidCodingAgent.from_config_path(
        config,
        store=store,
        sandbox=sandbox or FakeSandbox(),
        signal_emitter=signal_emitter,
    )
    return facade, config


async def _start_live_run(
    facade: OrchidCodingAgent, run_id: str = "run-live"
) -> tuple[str, asyncio.Task[Any], BlockingOrchestrator]:
    task = asyncio.create_task(facade.start({"run_id": run_id, "goal": "Fix the parser", "acceptance": []}))
    await _wait_for(lambda: bool(BlockingOrchestrator.instances) and BlockingOrchestrator.instances[0].started.is_set())
    return run_id, task, BlockingOrchestrator.instances[0]


def test_feedback_is_refused_without_an_active_session() -> None:
    session = OrchidCodingRun(
        run_id="run-1",
        spec=CodingTaskSpec(goal="Fix"),
        store=SimpleNamespace(),
        workspace=SimpleNamespace(),
        executor=SimpleNamespace(),
    )

    with pytest.raises(FeedbackNotActiveError) as caught:
        session.send_feedback("steer")

    assert caught.value.code == "feedback_not_active"


def test_blank_feedback_is_a_typed_validation_error() -> None:
    session = OrchidCodingRun(
        run_id="run-1",
        spec=CodingTaskSpec(goal="Fix"),
        store=SimpleNamespace(),
        workspace=SimpleNamespace(),
        executor=SimpleNamespace(),
    )
    session._active = True

    with pytest.raises(FeedbackInvalidError) as caught:
        session.send_feedback("   ")

    assert caught.value.code == "feedback_invalid"


def test_an_active_session_queues_and_consumes_typed_messages() -> None:
    session = OrchidCodingRun(
        run_id="run-1",
        spec=CodingTaskSpec(goal="Fix"),
        store=SimpleNamespace(),
        workspace=SimpleNamespace(),
        executor=SimpleNamespace(),
    )
    session._active = True

    session.send_feedback("use the existing helper")
    session.send_feedback("keep the public API")

    assert session.take_feedback() == "use the existing helper\nkeep the public API"
    assert session.take_feedback() is None


@pytest.mark.asyncio
async def test_the_session_hands_a_live_queue_to_the_current_task(tmp_path: Path) -> None:
    from orchid_coding.store import OrchidSQLiteCodingStore

    seen: list[str | None] = []
    active_ids: list[str | None] = []
    started = asyncio.Event()
    release = asyncio.Event()

    class GatedExecutor:
        async def execute(self, task: RunTask, context: Any) -> TaskOutcome:
            active_ids.append(session.active_task_id)
            started.set()
            await release.wait()
            value = context.feedback_take() if context.feedback_take is not None else context.feedback
            seen.append(value)
            return TaskOutcome.committed(verifier_verdict="pass")

        async def dispose(self) -> None:
            return None

    class Workspace:
        def create(self, run_id: str) -> Any:
            return SimpleNamespace(
                run_id=run_id,
                root=tmp_path,
                base_ref="main",
                base_sha="a" * 40,
                branch=f"feat/{run_id}",
            )

        def load(self, run: Any) -> Any:
            return self.create(run.id)

        def snapshot(self, workspace: Any) -> Any:
            return SimpleNamespace(diff="", head_sha=None)

        def dispose(self, workspace: Any) -> None:
            return None

    store = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    await store.open()
    session = OrchidCodingRun(
        run_id="run-1",
        spec=CodingTaskSpec(goal="Fix"),
        store=store,
        workspace=Workspace(),
        executor=GatedExecutor(),
    )
    try:
        running = asyncio.create_task(session.start(tasks=[CodingTaskSpec(goal="Fix")]))
        await asyncio.wait_for(started.wait(), timeout=3.0)
        session.send_feedback("live steering")
        release.set()
        result = await running
    finally:
        await store.close()

    assert result.status == "completed"
    assert seen == ["live steering"]
    assert active_ids == ["run-1-task-001"]


@pytest.mark.asyncio
async def test_the_facade_refuses_feedback_when_no_run_is_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    facade, _ = _build_facade(tmp_path, monkeypatch)
    try:
        with pytest.raises(CodingFacadeError) as caught:
            await facade.send_feedback("missing", "steer")
    finally:
        await facade.close()

    assert caught.value.code == "feedback_not_active"
    assert caught.value.exit_code == 3


@pytest.mark.asyncio
async def test_blank_facade_feedback_is_feedback_invalid(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    facade, _ = _build_facade(tmp_path, monkeypatch)
    try:
        with pytest.raises(CodingFacadeError) as caught:
            await facade.send_feedback("run-1", "  ")
    finally:
        await facade.close()

    assert caught.value.code == "feedback_invalid"
    assert caught.value.exit_code == 2


@pytest.mark.asyncio
async def test_sync_run_refuses_feedback_and_keeps_blocking_semantics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    facade, _ = _build_facade(tmp_path, monkeypatch)
    try:
        running = asyncio.create_task(facade.run(CodingTaskSpec(goal="Fix the parser")))
        await _wait_for(
            lambda: bool(BlockingOrchestrator.instances) and BlockingOrchestrator.instances[0].started.is_set()
        )
        orchestrator = BlockingOrchestrator.instances[0]
        runs = await facade.store.list_runs()
        assert len(runs) == 1
        run_id = runs[0].id

        with pytest.raises(CodingFacadeError) as caught:
            await facade.send_feedback(run_id, "steer the sync run")

        assert caught.value.code == "feedback_not_active"
        orchestrator.release.set()
        result = await running
        assert result.status == "completed"
        assert orchestrator.feedback == [None]
        decisions = await facade.store.list_decisions(run_id)
        assert [decision for decision in decisions if decision.point == "feedback"] == []
        assert len(await facade.store.list_runs()) == 1
        await facade.report(run_id)
    finally:
        await facade.close()


@pytest.mark.asyncio
async def test_live_feedback_reaches_the_active_task_and_is_audited(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    facade, _ = _build_facade(tmp_path, monkeypatch)
    try:
        run_id, running, orchestrator = await _start_live_run(facade)
        await facade.send_feedback(run_id, "use the existing helper")
        orchestrator.release.set()
        result = await running
        assert result.status == "completed"
        assert orchestrator.feedback == ["use the existing helper"]
        stored_tasks = await facade.store.list_tasks(run_id)
        decisions = await facade.store.list_decisions(run_id)
        feedback = [decision for decision in decisions if decision.point == "feedback"]
        assert len(feedback) == 1
        assert feedback[0].task_id == stored_tasks[0].id
        assert feedback[0].outcome == "use the existing helper"
        report = await facade.report(run_id)
        assert "feedback" in report.markdown
        assert "use the existing helper" in report.markdown
        summary = json.loads(report.to_json())
        assert any(item["point"] == "feedback" for item in summary["decisions"])
        assert len(await facade.store.list_runs()) == 1
        assert FakeGit.instances[0].created == [run_id]
    finally:
        await facade.close()


@pytest.mark.asyncio
async def test_live_feedback_is_redacted_in_the_audit_and_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    facade, _ = _build_facade(tmp_path, monkeypatch)
    secret = "sk-" + "b" * 24
    try:
        run_id, running, orchestrator = await _start_live_run(facade, run_id="run-secret")
        await facade.send_feedback(run_id, f"rotate the {secret} key")
        orchestrator.release.set()
        await running
        decisions = await facade.store.list_decisions(run_id)
        feedback = next(decision for decision in decisions if decision.point == "feedback")
        assert secret not in feedback.outcome
        assert "[REDACTED:" in feedback.outcome
        report = await facade.report(run_id)
        assert secret not in report.markdown
        assert secret not in report.to_json()
    finally:
        await facade.close()


@pytest.mark.asyncio
async def test_unconsumed_feedback_survives_a_pause_and_steers_the_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    BlockingOrchestrator.pause_first = True
    facade, _ = _build_facade(tmp_path, monkeypatch)
    try:
        run_id, running, first = await _start_live_run(facade, run_id="run-pause")
        await facade.send_feedback(run_id, "steer before pause")
        first.release.set()
        paused = await running
        assert paused.status == "paused"

        resume_task = asyncio.create_task(facade.resume(run_id, CodingApprovalDecision(decision="approve")))
        await _wait_for(
            lambda: len(BlockingOrchestrator.instances) >= 2 and BlockingOrchestrator.instances[1].started.is_set()
        )
        second = BlockingOrchestrator.instances[1]
        second.release.set()
        resumed = await resume_task
        assert resumed.status == "completed"
        assert second.feedback == ["steer before pause"]
        decisions = await facade.store.list_decisions(run_id)
        assert len([decision for decision in decisions if decision.point == "feedback"]) == 1
        assert FakeGit.instances[0].created == [run_id]
        assert FakeGit.instances[0].loaded == [run_id]
    finally:
        await facade.close()


@pytest.mark.asyncio
async def test_bloom_feedback_is_idempotent_and_validates_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    facade, _ = _build_facade(tmp_path, monkeypatch)
    try:
        run_id, running, orchestrator = await _start_live_run(facade, run_id="run-bloom")
        runner = CodingJobRunner(facade.store, run_starter=facade)
        await runner.send_feedback(run_id, "steer via bloom", idempotency_key="key-1")
        await runner.send_feedback(run_id, "steer via bloom", idempotency_key="key-1")
        signal = SimpleNamespace(
            type="coding.feedback.requested",
            payload={"run_id": run_id, "text": "signal steering"},
            dedupe_key="signal-1",
        )
        assert await runner.handle_feedback_signal(signal) == "delivered"
        assert await runner.handle_feedback_signal(signal) == "duplicate"
        unsupported = CodingJobRunner(facade.store, run_starter=SimpleNamespace())
        with pytest.raises(RunnerError):
            await unsupported.send_feedback(run_id, "late")
        orchestrator.release.set()
        result = await running
        assert result.status == "completed"
        assert orchestrator.feedback == ["steer via bloom\nsignal steering"]
        decisions = await facade.store.list_decisions(run_id)
        assert len([decision for decision in decisions if decision.point == "feedback"]) == 2

        with pytest.raises(FeedbackNotActiveError) as caught:
            await runner.send_feedback(run_id, "too late")
        assert caught.value.code == "feedback_not_active"
        with pytest.raises(RunnerError):
            await runner.handle_feedback_signal(SimpleNamespace(type="other", payload={}))
    finally:
        await facade.close()


@pytest.mark.asyncio
async def test_runner_records_feedback_when_the_starter_has_no_decision_sink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    facade, _ = _build_facade(tmp_path, monkeypatch)
    try:
        run_id, running, orchestrator = await _start_live_run(facade, run_id="run-runner")
        seen: list[tuple[str, str]] = []

        class Starter:
            async def start(self, coding_input: Any) -> Any:
                raise AssertionError("feedback must not start a run")

            async def resume(self, run_id: str, *, feedback: str | None = None) -> Any:
                raise AssertionError("feedback must not resume a run")

            async def send_feedback(self, run_id: str, text: str) -> None:
                seen.append((run_id, text))

        runner = CodingJobRunner(facade.store, run_starter=Starter())
        await runner.send_feedback(run_id, "steer the starter", idempotency_key="dup")
        await runner.send_feedback(run_id, "steer the starter", idempotency_key="dup")
        assert seen == [(run_id, "steer the starter")]
        decisions = await facade.store.list_decisions(run_id)
        feedback = [decision for decision in decisions if decision.point == "feedback"]
        assert len(feedback) == 1
        assert feedback[0].task_id is not None
        orchestrator.release.set()
        await running
    finally:
        await facade.close()


class _RecordingEmitter:
    def __init__(self) -> None:
        self.envelopes: list[Any] = []

    async def emit(self, envelope: Any) -> Any:
        self.envelopes.append(envelope)
        return envelope


@pytest.mark.asyncio
async def test_submit_feedback_emits_an_idempotent_bloom_signal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    emitter = _RecordingEmitter()
    facade, _ = _build_facade(tmp_path, monkeypatch, signal_emitter=emitter)
    try:
        dedupe = await facade.submit_feedback("run-1", "steer", idempotency_key="k-1")
        envelope = emitter.envelopes[0]
        assert envelope.type == "coding.feedback.requested"
        assert envelope.payload["run_id"] == "run-1"
        assert envelope.payload["text"] == "steer"
        assert envelope.payload["idempotency_key"] == "k-1"
        assert envelope.dedupe_key == dedupe
        assert envelope.source == "coding"
    finally:
        await facade.close()


@pytest.mark.asyncio
async def test_cli_feedback_reaches_a_live_run_in_another_facade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    facade, config_path = _build_facade(tmp_path, monkeypatch)
    other = OrchidCodingAgent.from_config_path(config_path, sandbox=FakeSandbox())
    try:
        run_id, running, orchestrator = await _start_live_run(facade, run_id="run-cli")
        app = build_app(facade_factory=lambda _config, _repository: other)

        result = await asyncio.to_thread(
            RUNNER.invoke,
            app,
            ["feedback", run_id, "steer from the CLI process", "--json"],
        )

        assert result.exit_code == 0, result.output
        assert json.loads(result.output)["status"] == "feedback_sent"
        session = facade._active_sessions[run_id]
        await _wait_for(lambda: bool(session._feedback), timeout=3.0)
        orchestrator.release.set()
        finished = await running
        assert finished.status == "completed"
        assert orchestrator.feedback == ["steer from the CLI process"]
        stored_tasks = await facade.store.list_tasks(run_id)
        decisions = await facade.store.list_decisions(run_id)
        feedback = [decision for decision in decisions if decision.point == "feedback"]
        assert len(feedback) == 1
        assert feedback[0].task_id == stored_tasks[0].id
    finally:
        await facade.close()
        await other.close()


@pytest.mark.asyncio
async def test_cli_feedback_refuses_a_sync_run_without_a_live_channel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    facade, config_path = _build_facade(tmp_path, monkeypatch)
    other = OrchidCodingAgent.from_config_path(config_path, sandbox=FakeSandbox())
    try:
        running = asyncio.create_task(facade.run(CodingTaskSpec(goal="Fix the parser")))
        await _wait_for(
            lambda: bool(BlockingOrchestrator.instances) and BlockingOrchestrator.instances[0].started.is_set()
        )
        orchestrator = BlockingOrchestrator.instances[0]
        runs = await facade.store.list_runs()
        run_id = runs[0].id
        app = build_app(facade_factory=lambda _config, _repository: other)
        result = await asyncio.to_thread(RUNNER.invoke, app, ["feedback", run_id, "steer"])
        assert result.exit_code == 3
        assert "feedback_not_active" in result.output
        orchestrator.release.set()
        await running
        decisions = await facade.store.list_decisions(run_id)
        assert [decision for decision in decisions if decision.point == "feedback"] == []
    finally:
        await facade.close()
        await other.close()


@pytest.mark.asyncio
async def test_signal_and_direct_feedback_share_one_idempotency_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    emitter = _RecordingEmitter()
    facade, _ = _build_facade(tmp_path, monkeypatch, signal_emitter=emitter)
    try:
        run_id, running, orchestrator = await _start_live_run(facade, run_id="run-idem")
        dedupe = await facade.submit_feedback(run_id, "steer same", idempotency_key="k-1")
        envelope = emitter.envelopes[0]
        assert dedupe == envelope.dedupe_key
        runner = CodingJobRunner(facade.store, run_starter=facade)
        assert await runner.handle_feedback_signal(envelope) == "delivered"
        await facade.send_feedback(run_id, "steer same", idempotency_key="k-1")
        assert await runner.handle_feedback_signal(envelope) == "duplicate"
        orchestrator.release.set()
        await running
        assert orchestrator.feedback == ["steer same"]
        decisions = await facade.store.list_decisions(run_id)
        feedback = [decision for decision in decisions if decision.point == "feedback"]
        assert len(feedback) == 1
    finally:
        await facade.close()


@pytest.mark.asyncio
async def test_unconsumed_feedback_survives_a_resume_from_a_new_facade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    BlockingOrchestrator.pause_first = True
    facade, config_path = _build_facade(tmp_path, monkeypatch)
    other = OrchidCodingAgent.from_config_path(config_path, sandbox=FakeSandbox())
    try:
        run_id, running, first = await _start_live_run(facade, run_id="run-carry")
        await facade.send_feedback(run_id, "carry across processes")
        first.release.set()
        paused = await running
        assert paused.status == "paused"

        resume_task = asyncio.create_task(other.resume(run_id, CodingApprovalDecision(decision="approve")))
        await _wait_for(
            lambda: len(BlockingOrchestrator.instances) >= 2 and BlockingOrchestrator.instances[1].started.is_set()
        )
        second = BlockingOrchestrator.instances[1]
        second.release.set()
        resumed = await resume_task
        assert resumed.status == "completed"
        assert second.feedback == ["carry across processes"]
    finally:
        await facade.close()
        await other.close()


@pytest.mark.asyncio
async def test_failed_planning_cleans_up_the_live_feedback_channel(tmp_path: Path) -> None:
    from orchid_coding.store import OrchidSQLiteCodingStore

    class RaisingPlanner:
        async def plan(self, context: Any) -> Any:
            raise RuntimeError("planner exploded")

        async def execute(self, task: RunTask, context: Any) -> TaskOutcome:
            raise AssertionError("execute must not run after a planning failure")

        async def dispose(self) -> None:
            return None

    class Workspace:
        def create(self, run_id: str) -> Any:
            return SimpleNamespace(
                run_id=run_id,
                root=tmp_path,
                base_ref="main",
                base_sha="a" * 40,
                branch=f"feat/{run_id}",
            )

        def load(self, run: Any) -> Any:
            return self.create(run.id)

        def snapshot(self, workspace: Any) -> Any:
            return SimpleNamespace(diff="", head_sha=None)

        def dispose(self, workspace: Any) -> None:
            return None

    store = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    await store.open()
    session = OrchidCodingRun(
        run_id="run-plan-fail",
        spec=CodingTaskSpec(goal="Fix"),
        store=store,
        workspace=Workspace(),
        executor=RaisingPlanner(),
        planner=RaisingPlanner(),
        live_feedback=True,
        feedback_poll_seconds=0.01,
        heartbeat_interval_seconds=0.01,
    )
    try:
        with pytest.raises(RuntimeError, match="planner exploded"):
            await session.start()
        await asyncio.sleep(0.05)
        assert session._active is False
        assert session._live_tasks == []
        assert all(task.done() for task in session._marker_tasks) is True
        stored = await store.get_run("run-plan-fail")
        assert stored is not None
        assert stored.status == "failed"
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_cancelled_planning_cleans_up_the_live_feedback_channel(tmp_path: Path) -> None:
    from orchid_coding.store import OrchidSQLiteCodingStore

    started = asyncio.Event()

    class BlockingPlanner:
        async def plan(self, context: Any) -> Any:
            started.set()
            await asyncio.Event().wait()

        async def execute(self, task: RunTask, context: Any) -> TaskOutcome:
            raise AssertionError("execute must not run after a cancelled planning")

        async def dispose(self) -> None:
            return None

    class Workspace:
        def create(self, run_id: str) -> Any:
            return SimpleNamespace(
                run_id=run_id,
                root=tmp_path,
                base_ref="main",
                base_sha="a" * 40,
                branch=f"feat/{run_id}",
            )

        def load(self, run: Any) -> Any:
            return self.create(run.id)

        def snapshot(self, workspace: Any) -> Any:
            return SimpleNamespace(diff="", head_sha=None)

        def dispose(self, workspace: Any) -> None:
            return None

    store = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    await store.open()
    session = OrchidCodingRun(
        run_id="run-plan-cancel",
        spec=CodingTaskSpec(goal="Fix"),
        store=store,
        workspace=Workspace(),
        executor=BlockingPlanner(),
        planner=BlockingPlanner(),
        live_feedback=True,
        feedback_poll_seconds=0.01,
        heartbeat_interval_seconds=0.01,
    )
    try:
        running = asyncio.create_task(session.start())
        await asyncio.wait_for(started.wait(), timeout=3.0)
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        await asyncio.sleep(0.05)
        assert session._active is False
        assert session._live_tasks == []
        stored = await store.get_run("run-plan-cancel")
        assert stored is not None
        assert stored.status == "failed"
        assert await store.latest_heartbeat("run-plan-cancel") is not None
        await asyncio.sleep(0.05)
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_polled_feedback_is_not_replayed_after_consumption_and_resume(tmp_path: Path) -> None:
    from orchid_coding.store import CodingDecision, OrchidSQLiteCodingStore

    class Workspace:
        def create(self, run_id: str) -> Any:
            return SimpleNamespace(
                run_id=run_id,
                root=tmp_path,
                base_ref="main",
                base_sha="a" * 40,
                branch=f"feat/{run_id}",
            )

        def load(self, run: Any) -> Any:
            return self.create(run.id)

        def snapshot(self, workspace: Any) -> Any:
            return SimpleNamespace(diff="", head_sha=None)

        def dispose(self, workspace: Any) -> None:
            return None

    started = asyncio.Event()
    release = asyncio.Event()
    first_seen: list[str | None] = []
    second_seen: list[str | None] = []

    class FirstExecutor:
        async def execute(self, task: RunTask, context: Any) -> TaskOutcome:
            started.set()
            await release.wait()
            first_seen.append(context.feedback_take() if context.feedback_take is not None else context.feedback)
            return TaskOutcome.paused(approval_id="approval-1", detail="approval required")

        async def dispose(self) -> None:
            return None

    class SecondExecutor:
        async def execute(self, task: RunTask, context: Any) -> TaskOutcome:
            second_seen.append(context.feedback_take() if context.feedback_take is not None else context.feedback)
            return TaskOutcome.committed(verifier_verdict="pass")

        async def dispose(self) -> None:
            return None

    store = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    await store.open()
    try:
        first = OrchidCodingRun(
            run_id="run-polled",
            spec=CodingTaskSpec(goal="Fix"),
            store=store,
            workspace=Workspace(),
            executor=FirstExecutor(),
            live_feedback=True,
            feedback_poll_seconds=10.0,
            heartbeat_interval_seconds=10.0,
        )
        running = asyncio.create_task(first.start(tasks=[CodingTaskSpec(goal="Fix")]))
        await asyncio.wait_for(started.wait(), timeout=3.0)
        await store.record_decision(
            CodingDecision(
                id="fb-external-1",
                run_id="run-polled",
                task_id="run-polled-task-001",
                point="feedback",
                provider="(human)",
                outcome="steer from another process",
                created_at="2026-12-14T10:00:00+00:00",
            )
        )
        assert await first.poll_feedback() == 1
        assert first._feedback_decision_ids == ["fb-external-1"]
        release.set()
        paused = await running
        assert paused.status == "paused"
        assert first_seen == ["steer from another process"]
        decisions = await store.list_decisions("run-polled")
        markers = [decision for decision in decisions if decision.point == "feedback_consumed"]
        assert [marker.outcome for marker in markers] == ["fb-external-1"]

        second = OrchidCodingRun(
            run_id="run-polled",
            spec=CodingTaskSpec(goal="Fix"),
            store=store,
            workspace=Workspace(),
            executor=SecondExecutor(),
            live_feedback=True,
            feedback_poll_seconds=10.0,
            heartbeat_interval_seconds=10.0,
        )
        resumed = await second.resume()
        assert resumed.status == "completed"
        assert second_seen == [None]
    finally:
        await store.close()


class _GatedModel(ScriptedChatModel):
    _gate_started: asyncio.Event | None = PrivateAttr(default=None)
    _gate_release: asyncio.Event | None = PrivateAttr(default=None)
    _gated: bool = PrivateAttr(default=False)

    def install_gate(self, started: asyncio.Event, release: asyncio.Event) -> None:
        self._gate_started = started
        self._gate_release = release

    async def _agenerate(
        self,
        messages: Any,
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> Any:
        if not self._gated and self._gate_started is not None:
            self._gated = True
            self._gate_started.set()
            assert self._gate_release is not None
            await self._gate_release.wait()
        return await super()._agenerate(messages, stop=stop, run_manager=run_manager, **kwargs)


def _message_text(messages: Any) -> str:
    return "\n".join(str(message.content) for message in messages)


@pytest.mark.asyncio
async def test_the_real_orchestrator_consumes_feedback_on_the_next_role_turn(tmp_path: Path) -> None:
    root = tmp_path / "worktree"
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.py").write_text("def build():\n    return 0\n", encoding="utf-8")
    store = OrchestratorStore()
    model = _GatedModel(
        IMPLEMENTER_MODEL,
        [
            AIMessage(content="not valid json"),
            AIMessage(content=_implementer_json()),
        ],
    )
    gate_started = asyncio.Event()
    gate_release = asyncio.Event()
    model.install_gate(gate_started, gate_release)
    sandbox = OrchestratorSandbox([_ok()])
    orchestrator = _orchestrator(store, lambda _model_id: model, sandbox)
    queue: list[str] = []

    def take_feedback() -> str | None:
        if not queue:
            return None
        value = "\n".join(queue)
        queue.clear()
        return value

    context = replace(_orch_context(root), feedback_take=take_feedback)
    execution = asyncio.create_task(orchestrator.execute(_orch_task(1), context))
    await gate_started.wait()
    queue.append("use the existing helper")
    gate_release.set()
    outcome = await execution

    assert outcome.status == "committed"
    calls = model.calls
    assert len(calls) == 2
    assert "use the existing helper" not in _message_text(calls[0])
    assert "use the existing helper" in _message_text(calls[1])


@pytest.mark.asyncio
async def test_facade_does_not_start_a_second_run_for_feedback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    facade, _ = _build_facade(tmp_path, monkeypatch)
    try:
        run_id, running, orchestrator = await _start_live_run(facade, run_id="run-single")
        await facade.send_feedback(run_id, "steer")
        orchestrator.release.set()
        await running
        assert len(await facade.store.list_runs()) == 1
        assert FakeGit.instances[0].created == ["run-single"]
    finally:
        await facade.close()
