"""Bloom coding runner, heartbeat and reconciliation."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from orchid_ai.core.events.job import JobRun, JobSpec, JobStatus

from orchid_coding.bloom import CodingJobRunner, HeartbeatManager, RunnerError
from orchid_coding.run.session import CodingRunResult
from orchid_coding.store import (
    CodingApproval,
    CodingRun,
    OrchidSQLiteCodingStore,
)

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
RUN_ID = "run-1"


class FakeClock:
    def __init__(self, now: datetime = NOW) -> None:
        self._now = now

    def now(self) -> datetime:
        return self._now


class FakeStarter:
    def __init__(
        self,
        *,
        start: CodingRunResult | BaseException | None = None,
        resume: CodingRunResult | BaseException | None = None,
    ) -> None:
        self.start_result = start
        self.resume_result = resume
        self.start_calls: list[dict[str, Any]] = []
        self.resume_calls: list[tuple[str, str | None]] = []

    async def start(self, coding_input: dict[str, Any]) -> CodingRunResult:
        self.start_calls.append(dict(coding_input))
        if isinstance(self.start_result, BaseException):
            raise self.start_result
        assert isinstance(self.start_result, CodingRunResult)
        return self.start_result

    async def resume(self, run_id: str, *, feedback: str | None = None) -> CodingRunResult:
        self.resume_calls.append((run_id, feedback))
        if isinstance(self.resume_result, BaseException):
            raise self.resume_result
        assert isinstance(self.resume_result, CodingRunResult)
        return self.resume_result


class SlowStarter(FakeStarter):
    def __init__(self, *, resume: Any = None, delay: float = 0.05) -> None:
        super().__init__(resume=resume)
        self.delay = delay

    async def resume(self, run_id: str, *, feedback: str | None = None) -> CodingRunResult:
        self.resume_calls.append((run_id, feedback))
        await asyncio.sleep(self.delay)
        if isinstance(self.resume_result, BaseException):
            raise self.resume_result
        assert isinstance(self.resume_result, CodingRunResult)
        return self.resume_result


class FakeEmitter:
    def __init__(self) -> None:
        self.calls: list[CodingApproval] = []

    async def __call__(self, approval: CodingApproval) -> None:
        self.calls.append(approval)


@pytest_asyncio.fixture
async def store(tmp_path: Path) -> Any:
    coding_store = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    await coding_store.open()
    yield coding_store
    await coding_store.close()


def _spec(
    *,
    coding_input: dict[str, Any] | None = None,
    coding_run_id: str | None = None,
    target: str = "coding",
) -> JobSpec:
    return JobSpec(
        trigger_id="coding-task",
        signal_id=uuid.uuid4(),
        agent_name="coding",
        prompt="",
        identity_claim={"mode": "service_account", "service_account": "coding"},
        correlation_id=None,
        parallelism_key="tenant",
        target=target,  # type: ignore[arg-type]
        coding_input=coding_input,
        coding_run_id=coding_run_id,
    )


def _job(spec: JobSpec, *, attempt: int = 1) -> JobRun:
    return JobRun(
        run_id=uuid.uuid4(),
        spec=spec,
        attempt_number=attempt,
        status=JobStatus.RUNNING,
        queued_at=NOW,
    )


def _result(
    status: str = "completed",
    *,
    run_id: str = RUN_ID,
    approval_id: str | None = None,
    detail: str | None = None,
) -> CodingRunResult:
    return CodingRunResult(
        run_id=run_id,
        status=status,  # type: ignore[arg-type]
        branch="feat/run-1",
        base_sha="a" * 40,
        head_sha="b" * 40,
        tasks=(),
        diff="",
        diff_stat="1 file changed",
        detail=detail,
        approval_id=approval_id,
    )


async def _seed_run(
    store: OrchidSQLiteCodingStore,
    *,
    run_id: str = RUN_ID,
    status: str = "running",
) -> CodingRun:
    return await store.create_run(
        CodingRun(
            id=run_id,
            goal="Add pagination",
            status=status,
            workspace_path=f"/fake/{run_id}",
            created_at=NOW.isoformat(),
            updated_at=NOW.isoformat(),
            branch=f"feat/{run_id}",
        )
    )


def _runner(
    store: OrchidSQLiteCodingStore,
    starter: FakeStarter,
    *,
    emitter: FakeEmitter | None = None,
    clock: FakeClock | None = None,
) -> tuple[CodingJobRunner, HeartbeatManager, FakeClock]:
    clock = clock or FakeClock()
    heartbeat = HeartbeatManager(store, heartbeat_seconds=30, clock=clock, host="test", pid=7)
    runner = CodingJobRunner(
        store,
        run_starter=starter,
        heartbeat=heartbeat,
        resume_emitter=emitter,
        clock=clock,
    )
    return runner, heartbeat, clock


# ── Runner mapping ────────────────────────────────────────────────────────


async def test_a_completed_coding_job_maps_to_succeeded(store: OrchidSQLiteCodingStore) -> None:
    await _seed_run(store)
    starter = FakeStarter(start=_result())
    runner, heartbeat, _ = _runner(store, starter)
    job = _job(_spec(coding_input={"goal": "Add pagination"}))

    await runner.run(job, auth=None)

    assert job.status is JobStatus.SUCCEEDED
    assert job.result == {
        "coding_run_id": RUN_ID,
        "status": "completed",
        "branch": "feat/run-1",
        "head_sha": "b" * 40,
        "diff_stat": "1 file changed",
    }
    assert starter.start_calls == [{"goal": "Add pagination"}]
    binding = await store.get_job_binding(str(job.run_id), 1)
    assert binding is not None
    assert binding.run_id == RUN_ID
    assert await heartbeat.latest(RUN_ID) is not None


async def test_a_paused_run_is_a_succeeded_attempt(store: OrchidSQLiteCodingStore) -> None:
    await _seed_run(store)
    starter = FakeStarter(start=_result("paused", approval_id="approval-1"))
    runner, _, _ = _runner(store, starter)
    job = _job(_spec(coding_input={"goal": "Add pagination"}))

    await runner.run(job, auth=None)

    assert job.status is JobStatus.SUCCEEDED
    assert job.result == {
        "coding_run_id": RUN_ID,
        "status": "paused",
        "approval_id": "approval-1",
    }


async def test_a_resume_attempt_uses_the_run_and_the_approval_feedback(
    store: OrchidSQLiteCodingStore,
) -> None:
    await _seed_run(store, status="paused")
    await store.create_approval(
        CodingApproval(
            id="approval-1",
            run_id=RUN_ID,
            task_id="task-1",
            kind="command",
            request={"summary": "run the test"},
            created_at=NOW.isoformat(),
        )
    )
    await store.decide_approval("approval-1", "reject", at=NOW.isoformat(), feedback="use the existing helper")
    starter = FakeStarter(resume=_result())
    runner, _, _ = _runner(store, starter)
    job = _job(_spec(coding_run_id=RUN_ID), attempt=2)

    await runner.run(job, auth=None)

    assert starter.resume_calls == [(RUN_ID, "use the existing helper")]
    assert job.status is JobStatus.SUCCEEDED
    binding = await store.get_job_binding(str(job.run_id), 2)
    assert binding is not None
    assert binding.run_id == RUN_ID


async def test_a_paused_run_with_a_fresh_heartbeat_still_resumes(
    store: OrchidSQLiteCodingStore,
) -> None:
    await _seed_run(store, status="paused")
    starter = FakeStarter(resume=_result())
    runner, heartbeat, _ = _runner(store, starter)
    await heartbeat.beat(RUN_ID)
    job = _job(_spec(coding_run_id=RUN_ID), attempt=2)

    await runner.run(job, auth=None)

    assert starter.resume_calls == [(RUN_ID, None)]
    assert job.status is JobStatus.SUCCEEDED


async def test_a_lost_start_heartbeat_does_not_replace_a_completed_result(
    store: OrchidSQLiteCodingStore,
    monkeypatch: Any,
) -> None:
    await _seed_run(store)

    async def failing(heartbeat: Any) -> Any:
        raise RuntimeError("sqlite is locked")

    monkeypatch.setattr(store, "write_heartbeat", failing)
    starter = FakeStarter(start=_result())
    runner, heartbeat, _ = _runner(store, starter)
    job = _job(_spec(coding_input={"goal": "Add pagination"}))

    await runner.run(job, auth=None)

    assert job.status is JobStatus.SUCCEEDED
    assert job.result is not None
    assert job.result["status"] == "completed"
    assert heartbeat.last_error is not None


async def test_a_lost_heartbeat_does_not_replace_a_completed_result(
    store: OrchidSQLiteCodingStore,
    monkeypatch: Any,
) -> None:
    await _seed_run(store, status="paused")
    original = store.write_heartbeat
    calls = 0

    async def failing(heartbeat) -> Any:
        nonlocal calls
        calls += 1
        if calls >= 2:
            raise RuntimeError("sqlite is locked")
        return await original(heartbeat)

    monkeypatch.setattr(store, "write_heartbeat", failing)
    starter = SlowStarter(resume=_result())
    runner, heartbeat, _ = _runner(store, starter)
    job = _job(_spec(coding_run_id=RUN_ID), attempt=2)

    await runner.run(job, auth=None)

    assert job.status is JobStatus.SUCCEEDED
    assert job.result is not None
    assert job.result["status"] == "completed"
    assert heartbeat.last_error is not None
    assert "locked" in str(heartbeat.last_error)


async def test_a_lost_heartbeat_does_not_swallow_a_cancelled_resume(
    store: OrchidSQLiteCodingStore,
    monkeypatch: Any,
) -> None:
    await _seed_run(store, status="paused")
    original = store.write_heartbeat
    calls = 0

    async def failing(heartbeat) -> Any:
        nonlocal calls
        calls += 1
        if calls >= 2:
            raise RuntimeError("sqlite is locked")
        return await original(heartbeat)

    monkeypatch.setattr(store, "write_heartbeat", failing)
    starter = SlowStarter(resume=asyncio.CancelledError())
    runner, heartbeat, _ = _runner(store, starter)
    job = _job(_spec(coding_run_id=RUN_ID), attempt=2)

    with pytest.raises(asyncio.CancelledError):
        await runner.run(job, auth=None)

    assert job.status is JobStatus.CANCELLED
    assert heartbeat.last_error is not None


async def test_a_live_heartbeat_refuses_a_duplicate(store: OrchidSQLiteCodingStore) -> None:
    await _seed_run(store, status="running")
    starter = FakeStarter(resume=_result())
    runner, heartbeat, _ = _runner(store, starter)
    await heartbeat.beat(RUN_ID)
    job = _job(_spec(coding_run_id=RUN_ID), attempt=2)

    await runner.run(job, auth=None)

    assert starter.resume_calls == []
    assert job.status is JobStatus.SUCCEEDED
    assert job.result == {
        "coding_run_id": RUN_ID,
        "status": "duplicate_refused",
        "reason": "live_heartbeat",
    }
    decisions = await store.list_decisions(RUN_ID)
    assert any(decision.point == "job_duplicate" for decision in decisions)


async def test_a_stale_heartbeat_takes_ownership_and_resumes(
    store: OrchidSQLiteCodingStore,
) -> None:
    await _seed_run(store, status="running")
    starter = FakeStarter(resume=_result())
    clock = FakeClock()
    runner, heartbeat, _ = _runner(store, starter, clock=clock)
    await heartbeat.beat(RUN_ID, at=NOW - timedelta(seconds=120))
    job = _job(_spec(coding_run_id=RUN_ID), attempt=2)

    await runner.run(job, auth=None)

    assert starter.resume_calls == [(RUN_ID, None)]
    assert job.status is JobStatus.SUCCEEDED
    latest = await heartbeat.latest(RUN_ID)
    assert latest is not None
    assert latest.beat_at == NOW.isoformat()
    assert latest.host == "test"
    assert latest.pid == 7


async def test_an_aborted_run_is_cancelled_and_keeps_the_branch(
    store: OrchidSQLiteCodingStore,
) -> None:
    await _seed_run(store, status="running")
    starter = FakeStarter(start=_result("aborted"))
    runner, _, _ = _runner(store, starter)
    job = _job(_spec(coding_input={"goal": "Add pagination"}))

    await runner.run(job, auth=None)

    assert job.status is JobStatus.CANCELLED
    assert job.result is None
    stored = await store.get_run(RUN_ID)
    assert stored is not None
    assert stored.branch == "feat/run-1"


async def test_an_asyncio_cancellation_cancels_the_job(store: OrchidSQLiteCodingStore) -> None:
    await _seed_run(store)

    class CancelledStarter(FakeStarter):
        async def start(self, coding_input: dict[str, Any]) -> CodingRunResult:
            raise asyncio.CancelledError

    runner, _, _ = _runner(store, CancelledStarter())
    job = _job(_spec(coding_input={"goal": "Add pagination"}))

    with pytest.raises(asyncio.CancelledError):
        await runner.run(job, auth=None)

    assert job.status is JobStatus.CANCELLED
    assert job.finished_at is not None


async def test_a_partial_run_is_a_failed_job(store: OrchidSQLiteCodingStore) -> None:
    await _seed_run(store)
    starter = FakeStarter(start=_result("partial", detail="deadline exceeded"))
    runner, _, _ = _runner(store, starter)
    job = _job(_spec(coding_input={"goal": "Add pagination"}))

    await runner.run(job, auth=None)

    assert job.status is JobStatus.FAILED
    assert "partial" in (job.error or "")


async def test_a_starter_failure_is_a_failed_job(store: OrchidSQLiteCodingStore) -> None:
    starter = FakeStarter(start=RuntimeError("provider exploded"))
    runner, _, _ = _runner(store, starter)
    job = _job(_spec(coding_input={"goal": "Add pagination"}))

    await runner.run(job, auth=None)

    assert job.status is JobStatus.FAILED
    assert "provider exploded" in (job.error or "")
    assert job.result is None


async def test_missing_coding_input_and_wrong_target_fail(store: OrchidSQLiteCodingStore) -> None:
    runner, _, _ = _runner(store, FakeStarter(start=_result()))

    missing = _job(_spec())
    await runner.run(missing, auth=None)
    wrong = _job(_spec(coding_input={"goal": "x"}, target="agent"))
    await runner.run(wrong, auth=None)

    assert missing.status is JobStatus.FAILED
    assert wrong.status is JobStatus.FAILED


async def test_paused_without_an_approval_is_a_failed_job(store: OrchidSQLiteCodingStore) -> None:
    await _seed_run(store)
    runner, _, _ = _runner(store, FakeStarter(start=_result("paused")))
    job = _job(_spec(coding_input={"goal": "x"}))

    await runner.run(job, auth=None)

    assert job.status is JobStatus.FAILED
    assert job.error == "paused_without_approval"


# ── Heartbeat ─────────────────────────────────────────────────────────────


async def test_heartbeat_liveness_uses_twice_the_interval(
    store: OrchidSQLiteCodingStore,
) -> None:
    await _seed_run(store)
    clock = FakeClock()
    heartbeat = HeartbeatManager(store, heartbeat_seconds=30, clock=clock)

    written = await heartbeat.beat(RUN_ID)

    assert heartbeat.is_live(written, at=NOW + timedelta(seconds=60))
    assert not heartbeat.is_live(written, at=NOW + timedelta(seconds=61))


# ── Reconciliation ────────────────────────────────────────────────────────


async def test_reconciliation_emits_once_and_marks_the_approval(
    store: OrchidSQLiteCodingStore,
) -> None:
    await _seed_run(store)
    await store.create_approval(
        CodingApproval(
            id="approval-1",
            run_id=RUN_ID,
            task_id="task-1",
            kind="command",
            request={"summary": "run the test"},
            created_at=NOW.isoformat(),
        )
    )
    await store.decide_approval("approval-1", "approve", at=NOW.isoformat())
    emitter = FakeEmitter()
    runner, _, _ = _runner(store, FakeStarter(), emitter=emitter)

    first = await runner.reconcile()
    second = await runner.reconcile()

    assert first == 1
    assert second == 0
    assert [approval.id for approval in emitter.calls] == ["approval-1"]
    approvals = await store.list_approvals(RUN_ID)
    assert approvals[0].resume_requested_at is not None


async def test_reconciliation_skips_an_aborted_approval(
    store: OrchidSQLiteCodingStore,
) -> None:
    await _seed_run(store)
    await store.create_approval(
        CodingApproval(
            id="approval-1",
            run_id=RUN_ID,
            task_id="task-1",
            kind="command",
            request={"summary": "run the test"},
            created_at=NOW.isoformat(),
        )
    )
    await store.decide_approval("approval-1", "aborted", at=NOW.isoformat())
    emitter = FakeEmitter()
    runner, _, _ = _runner(store, FakeStarter(), emitter=emitter)

    assert await runner.reconcile() == 0
    assert emitter.calls == []


async def test_reconciliation_without_an_emitter_is_typed(
    store: OrchidSQLiteCodingStore,
) -> None:
    runner, _, _ = _runner(store, FakeStarter())

    with pytest.raises(RunnerError):
        await runner.reconcile()
