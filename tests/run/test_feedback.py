"""Live feedback: active delivery, audit, Bloom bridge and inactive refusal."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from orchid_coding.bloom.runner import CodingJobRunner, RunnerError
from orchid_coding.facade import CodingFacadeError
from orchid_coding.run.session import CodingTaskSpec, FeedbackNotActiveError, OrchidCodingRun
from orchid_coding.store import CodingRun
from tests.cli.test_commands import FakeSandbox, _make_facade


class RecordingSession:
    def __init__(self) -> None:
        self.sent: list[str] = []

    def send_feedback(self, text: str) -> None:
        self.sent.append(text)


class FeedbackStarter:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    async def send_feedback(self, run_id: str, text: str) -> None:
        self.sent.append((run_id, text))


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


def test_an_active_session_queues_the_typed_message() -> None:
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

    assert session._feedback == "use the existing helper\nkeep the public API"


@pytest.mark.asyncio
async def test_the_facade_refuses_feedback_when_no_run_is_active(tmp_path, monkeypatch) -> None:
    facade = _make_facade(tmp_path, monkeypatch, sandbox=FakeSandbox())
    try:
        with pytest.raises(CodingFacadeError) as caught:
            await facade.send_feedback("missing", "steer")
    finally:
        await facade.close()

    assert caught.value.code == "feedback_not_active"


@pytest.mark.asyncio
async def test_the_facade_records_delivered_feedback_without_a_second_run(tmp_path, monkeypatch) -> None:
    facade = _make_facade(tmp_path, monkeypatch, sandbox=FakeSandbox())
    await facade._ensure_open()
    await facade.store.create_run(
        CodingRun(
            id="run-1",
            goal="Fix",
            status="running",
            workspace_path="/tmp/run-1",
            created_at="2026-12-14T10:00:00+00:00",
            updated_at="2026-12-14T10:00:00+00:00",
        )
    )
    session = RecordingSession()
    facade._active_sessions["run-1"] = session
    try:
        await facade.send_feedback("run-1", "use the existing helper")
        decisions = await facade.store.list_decisions("run-1")
        runs = await facade.store.list_runs()
    finally:
        await facade.close()

    assert session.sent == ["use the existing helper"]
    assert decisions[-1].point == "feedback"
    assert decisions[-1].outcome == "use the existing helper"
    assert [run.id for run in runs] == ["run-1"]


@pytest.mark.asyncio
async def test_bloom_feedback_forwarding_never_starts_a_job() -> None:
    starter = FeedbackStarter()
    runner = CodingJobRunner(SimpleNamespace(), run_starter=starter)

    await runner.send_feedback("run-1", "steer")

    assert starter.sent == [("run-1", "steer")]


@pytest.mark.asyncio
async def test_bloom_refuses_a_starter_without_feedback() -> None:
    runner = CodingJobRunner(SimpleNamespace(), run_starter=SimpleNamespace())

    with pytest.raises(RunnerError):
        await runner.send_feedback("run-1", "steer")
