"""CLI feedback command, interrupted active-run REPL and async pause visibility."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, Self

from typer.testing import CliRunner

from orchid_coding.cli.app import build_app
from orchid_coding.cli.repl import CodingRepl
from orchid_coding.facade import CodingFacadeError
from orchid_coding.run.pause import CodingApprovalRequest
from orchid_coding.run.task import CodingTaskSpec
from tests.cli.test_repl import (
    FakeApprovals,
    FakeAsk,
    FakeStore,
    Scripted,
    make_result,
)

RUNNER = CliRunner()


class FakeFacade:
    def __init__(self, *, error: CodingFacadeError | None = None) -> None:
        self.sent: list[tuple[str, str]] = []
        self.keys: list[str | None] = []
        self.error = error

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def send_feedback(
        self,
        run_id: str,
        text: str,
        *,
        idempotency_key: str | None = None,
    ) -> None:
        if self.error is not None:
            raise self.error
        self.sent.append((run_id, text))
        self.keys.append(idempotency_key)


def _app(facade: FakeFacade):
    return build_app(facade_factory=lambda _config, _repository: facade)


class LiveFacade:
    """A facade exposing the async live-run slice used by the REPL."""

    def __init__(
        self,
        *,
        feedback_to_finish: int = 1,
        paused: bool = False,
        pending: CodingApprovalRequest | None = None,
    ) -> None:
        self.feedback_to_finish = feedback_to_finish
        self.paused = paused
        self.pending = pending
        self.calls: list[str] = []
        self.specs: list[CodingTaskSpec] = []
        self.feedbacks: list[tuple[str, str]] = []
        self.start_calls = 0
        self.done = asyncio.Event()
        self.entered = 0
        self.exited = 0

    async def __aenter__(self) -> Self:
        self.entered += 1
        return self

    async def __aexit__(self, *args: object) -> None:
        self.exited += 1

    def start_run_task(self, spec: CodingTaskSpec) -> tuple[str, asyncio.Task[Any]]:
        self.calls.append("start_run_task")
        self.start_calls += 1
        self.specs.append(spec)
        run_id = "run-live"

        async def execute() -> Any:
            await self.done.wait()
            if self.paused:
                return make_result(run_id=run_id, status="paused", approval_id="approval-1")
            return make_result(run_id=run_id, status="completed")

        return run_id, asyncio.create_task(execute())

    async def send_feedback(self, run_id: str, text: str) -> None:
        self.calls.append("send_feedback")
        self.feedbacks.append((run_id, text))
        if len(self.feedbacks) >= self.feedback_to_finish:
            self.done.set()

    async def status(self, run_id: str) -> Any:
        self.calls.append("status")
        return make_result(run_id=run_id, status="paused" if self.paused else "running")

    async def pending_approval(self, run_id: str) -> CodingApprovalRequest | None:
        self.calls.append("pending_approval")
        return self.pending

    async def resume(self, run_id: str, decision: object) -> Any:
        self.calls.append("resume")
        return make_result(run_id=run_id, status="completed")

    async def abort(self, run_id: str) -> None:
        self.calls.append("abort")


def _repl_harness(
    tmp_path: Path,
    inputs: list[str],
    facade: LiveFacade,
    *,
    approvals: FakeApprovals | None = None,
) -> tuple[CodingRepl, Scripted, Path]:
    repository = tmp_path / "repository"
    repository.mkdir()
    (repository / "README.md").write_text("initial\n", encoding="utf-8")
    home = tmp_path / "home"
    home.mkdir()
    scripted = Scripted(inputs)
    repl = CodingRepl(
        repository,
        home=home,
        repository_resolver=lambda _path: repository,
        store=FakeStore(),
        facade=facade,
        ask_responder=FakeAsk(),
        approvals=approvals,
        input_func=scripted.input,
        output=scripted.output,
    )
    return repl, scripted, repository


def test_the_feedback_command_delivers_to_the_active_run() -> None:
    facade = FakeFacade()

    result = RUNNER.invoke(_app(facade), ["feedback", "run-1", "use the existing helper"])

    assert result.exit_code == 0
    assert facade.sent == [("run-1", "use the existing helper")]
    assert "feedback sent: run-1" in result.output


def test_the_feedback_command_supports_json() -> None:
    facade = FakeFacade()

    result = RUNNER.invoke(_app(facade), ["feedback", "run-1", "steer", "--json"])

    assert result.exit_code == 0
    assert json.loads(result.output)["status"] == "feedback_sent"


def test_the_feedback_command_forwards_an_idempotency_key() -> None:
    facade = FakeFacade()

    result = RUNNER.invoke(
        _app(facade),
        ["feedback", "run-1", "steer", "--idempotency-key", "retry-1"],
    )

    assert result.exit_code == 0
    assert facade.sent == [("run-1", "steer")]
    assert facade.keys == ["retry-1"]


def test_feedback_not_active_is_a_three_exit() -> None:
    facade = FakeFacade(error=CodingFacadeError("feedback_not_active", "no active task"))

    result = RUNNER.invoke(_app(facade), ["feedback", "run-1", "steer"])

    assert result.exit_code == 3
    assert "feedback_not_active" in result.output
    assert facade.sent == []


def test_the_repl_delivers_feedback_while_the_async_run_is_active(tmp_path: Path) -> None:
    facade = LiveFacade()
    repl, scripted, _repository = _repl_harness(
        tmp_path,
        ["/task Fix", "y", "steer while active", "/quit", "k"],
        facade,
    )

    assert repl.run() == 0
    assert facade.start_calls == 1
    assert [spec.goal for spec in facade.specs] == ["Fix"]
    assert facade.feedbacks == [("run-live", "steer while active")]
    assert "feedback sent to run run-live" in scripted.text
    assert "run run-live: completed" in scripted.text
    assert "a second run" not in scripted.text.lower()


def test_the_repl_shows_status_and_pending_approval_during_an_async_run(tmp_path: Path) -> None:
    pending = CodingApprovalRequest(
        run_id="run-live",
        task_id="task-1",
        kind="command",
        summary="approve the deployment command",
        risk="high",
    )
    facade = LiveFacade(feedback_to_finish=2, pending=pending)
    repl, scripted, _repository = _repl_harness(
        tmp_path,
        ["/task Fix", "y", "first steering", "/status", "second steering", "/quit", "k"],
        facade,
    )

    assert repl.run() == 0
    assert facade.start_calls == 1
    assert facade.feedbacks == [
        ("run-live", "first steering"),
        ("run-live", "second steering"),
    ]
    assert "status" in facade.calls
    assert "run run-live: running" in scripted.text
    assert "pending approval: command" in scripted.text
    assert "approve the deployment command" in scripted.text


def test_the_repl_reports_an_async_pause_as_paused_not_failed(tmp_path: Path) -> None:
    pending = CodingApprovalRequest(
        run_id="run-live",
        task_id="task-1",
        kind="command",
        summary="approve the verification command",
        risk="high",
    )
    facade = LiveFacade(paused=True, pending=pending)
    approvals = FakeApprovals(None)
    repl, scripted, _repository = _repl_harness(
        tmp_path,
        ["/task Fix", "y", "steer", "/quit", "k"],
        facade,
        approvals=approvals,
    )

    assert repl.run() == 0
    assert facade.start_calls == 1
    assert "run run-live: paused" in scripted.text
    assert "run run-live: failed" not in scripted.text
    assert "remains paused" in scripted.text
    assert approvals.calls


class ResumingLiveFacade(LiveFacade):
    """A paused live run whose resume stays active until another feedback arrives."""

    def __init__(self, pending: CodingApprovalRequest) -> None:
        super().__init__(feedback_to_finish=1, paused=True, pending=pending)
        self.resume_done = asyncio.Event()
        self.resume_calls = 0

    async def resume(self, run_id: str, decision: object) -> Any:
        self.calls.append("resume")
        self.resume_calls += 1
        await self.resume_done.wait()
        return make_result(run_id=run_id, status="completed")

    async def send_feedback(self, run_id: str, text: str) -> None:
        self.calls.append("send_feedback")
        self.feedbacks.append((run_id, text))
        if len(self.feedbacks) == 1:
            self.done.set()
        elif len(self.feedbacks) >= 2:
            self.resume_done.set()


def test_the_repl_accepts_feedback_while_a_resumed_run_is_active(tmp_path: Path) -> None:
    pending = CodingApprovalRequest(
        run_id="run-live",
        task_id="task-1",
        kind="command",
        summary="approve the verification command",
        risk="high",
    )
    facade = ResumingLiveFacade(pending)
    repl, scripted, _repository = _repl_harness(
        tmp_path,
        ["/task Fix", "y", "steer", "a", "feedback during resume", "/quit", "k"],
        facade,
    )

    assert repl.run() == 0
    assert facade.start_calls == 1
    assert facade.resume_calls == 1
    assert facade.feedbacks == [
        ("run-live", "steer"),
        ("run-live", "feedback during resume"),
    ]
    assert "resuming run run-live" in scripted.text
    assert "feedback sent to run run-live" in scripted.text
    assert "run run-live: completed" in scripted.text


class FailingResumeFacade(LiveFacade):
    """A paused live run whose approval resume fails with a conflict."""

    def __init__(self, pending: CodingApprovalRequest) -> None:
        super().__init__(feedback_to_finish=1, paused=True, pending=pending)
        self.resume_calls = 0

    async def resume(self, run_id: str, decision: object) -> Any:
        self.calls.append("resume")
        self.resume_calls += 1
        raise CodingFacadeError("approval_conflict", "decision conflict")


def test_a_failed_repl_resume_keeps_the_run_paused_and_resumable(tmp_path: Path) -> None:
    pending = CodingApprovalRequest(
        run_id="run-live",
        task_id="task-1",
        kind="command",
        summary="approve the verification command",
        risk="high",
    )
    facade = FailingResumeFacade(pending)
    repl, scripted, _repository = _repl_harness(
        tmp_path,
        ["/task Fix", "y", "steer", "a", "/task Second", "/quit", "k"],
        facade,
    )

    assert repl.run() == 0
    assert facade.start_calls == 1
    assert facade.resume_calls == 1
    assert "resume failed (approval_conflict): decision conflict" in scripted.text
    assert "remains paused" in scripted.text
    assert "nothing was discarded" in scripted.text
    assert "run failed" not in scripted.text
    assert "a run is already active" in scripted.text
    assert repl._active_run_id == "run-live"
