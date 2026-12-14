"""Bloom coding target: one job attempt around one coding run session.

The runner owns no run lifecycle. It delegates to an injected run starter (the
P-018 facade), binds the job attempt to the coding run, refuses a live duplicate
through the heartbeat, and maps the coding result onto the unchanged
``JobStatus`` vocabulary: a paused run is a succeeded attempt, a failure is
failed, and an abort/cancellation is cancelled. It never emits a signal; the
host owns the trigger and the resume signal. :meth:`reconcile` is the one
exception: it calls an injected emitter callback for a decided-but-unannounced
approval, then marks the approval as announced so a second sweep is a no-op.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Protocol

from orchid_ai.events.bootstrap import OrchidJobRunner
from orchid_ai.events.processors.asyncio_pool import JobRun, JobStatus

from ..run.session import CodingRunResult, FeedbackInvalidError, FeedbackNotActiveError
from ..store.base import (
    CodingApproval,
    CodingDecision,
    CodingJobBinding,
    OrchidCodingStore,
)
from ..store.redacting import redacting_store
from .heartbeat import HeartbeatManager

__all__ = [
    "CodingJobRunner",
    "ResumeEmitter",
    "RunStarter",
    "RunnerError",
]

_RESUMABLE_DECISIONS = frozenset({"approve", "reject", "edit"})
_ACTIVE_STATUSES = frozenset({"running", "planning"})


class RunnerError(RuntimeError):
    """The runner was constructed or called with an unusable contract."""

    code = "coding_runner_invalid"


class RunStarter(Protocol):
    """The facade slice the runner needs; P-018 implements it."""

    async def start(self, coding_input: Mapping[str, Any]) -> CodingRunResult: ...

    async def resume(self, run_id: str, *, feedback: str | None = None) -> CodingRunResult: ...

    async def send_feedback(self, run_id: str, text: str, *, decision_id: str | None = None) -> None: ...


class ResumeEmitter(Protocol):
    """Emit the host's resume signal for one decided approval."""

    async def __call__(self, approval: CodingApproval) -> None: ...


def _now(clock: Any | None) -> datetime:
    if clock is None:
        return datetime.now(UTC)
    if callable(clock):
        value = clock()
    else:
        value = clock.now()
    return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


# ORCHID-MEM: 01a26996-00c6-7f9c-9d74-4529173c0a7a — Bloom runner: bind one job attempt to one coding run, heartbeat and reconcile.
class CodingJobRunner(OrchidJobRunner):
    """Run one Bloom attempt for a coding signal or an approval resume."""

    def __init__(
        self,
        store: OrchidCodingStore,
        *,
        run_starter: RunStarter,
        heartbeat: HeartbeatManager | None = None,
        resume_emitter: ResumeEmitter | None = None,
        clock: Any | None = None,
    ) -> None:
        self._store = redacting_store(store)
        self._starter = run_starter
        self._heartbeat = heartbeat or HeartbeatManager(self._store, heartbeat_seconds=30, clock=clock)
        self._resume_emitter = resume_emitter
        self._clock = clock

    async def run(self, run: JobRun, *, auth: Any) -> None:
        """Execute one attempt; every path leaves the job in a terminal status."""

        spec = run.spec
        run.started_at = _now(self._clock)
        run.error = None
        run.result = None
        try:
            if spec.target != "coding":
                self._fail(run, f"not_a_coding_job: target {spec.target!r}")
                return
            if spec.coding_run_id:
                await self._resume(run, spec.coding_run_id)
                return
            if spec.coding_input is None:
                self._fail(run, "missing_coding_input")
                return
            await self._start(run, spec.coding_input)
        except asyncio.CancelledError:
            run.status = JobStatus.CANCELLED
            run.finished_at = _now(self._clock)
            raise
        except Exception as exc:  # noqa: BLE001 - the runner contract reports failures on the run
            self._fail(run, f"{type(exc).__name__}: {exc}")

    async def send_feedback(
        self,
        run_id: str,
        text: str,
        *,
        idempotency_key: str | None = None,
    ) -> None:
        """Deliver a Bloom feedback signal to an active run; never starts a run."""

        if not isinstance(text, str) or not text.strip():
            raise FeedbackInvalidError("feedback must be a non-empty string")
        coding_run = await self._store.get_run(run_id)
        if coding_run is None or coding_run.status not in _ACTIVE_STATUSES:
            raise FeedbackNotActiveError(f"coding run {run_id!r} is not active; feedback was not delivered")
        decision_id = (
            _feedback_decision_id(run_id, idempotency_key) if idempotency_key is not None else uuid.uuid4().hex
        )
        if idempotency_key is not None:
            existing = await self._store.list_decisions(run_id)
            if any(item.id == decision_id for item in existing):
                return
        sender = getattr(self._starter, "send_feedback", None)
        if not callable(sender):
            raise RunnerError("the coding run starter does not support live feedback")
        if _accepts_keyword(sender, "decision_id"):
            await sender(run_id, text.strip(), decision_id=decision_id)
            return
        await sender(run_id, text.strip())
        await self._record_feedback(run_id, text.strip(), decision_id=decision_id)

    async def handle_feedback_signal(self, signal: Any, *, auth: Any = None) -> str:
        """Process one ``coding.feedback.requested`` signal idempotently."""

        signal_type = getattr(signal, "type", None)
        if signal_type not in {"coding.feedback.requested", "coding.feedback"}:
            raise RunnerError(f"not a coding feedback signal: {signal_type!r}")
        payload = getattr(signal, "payload", None)
        if not isinstance(payload, Mapping):
            raise RunnerError("the coding feedback signal payload must be a mapping")
        run_id = payload.get("run_id")
        text = payload.get("text")
        if not isinstance(run_id, str) or not run_id.strip():
            raise RunnerError("the coding feedback signal needs a non-empty run_id")
        if not isinstance(text, str) or not text.strip():
            raise FeedbackInvalidError("the coding feedback signal needs non-empty text")
        key = getattr(signal, "dedupe_key", None)
        if not isinstance(key, str) or not key.strip():
            key = payload.get("idempotency_key")
        if not isinstance(key, str) or not key.strip():
            key = hashlib.sha256(f"{run_id}:{text.strip()}".encode()).hexdigest()
        decision_id = _feedback_decision_id(run_id, key)
        existing = await self._store.list_decisions(run_id)
        if any(item.id == decision_id for item in existing):
            return "duplicate"
        await self.send_feedback(run_id, text, idempotency_key=key)
        return "delivered"

    async def _record_feedback(self, run_id: str, text: str, *, decision_id: str) -> None:
        tasks = await self._store.list_tasks(run_id)
        task_id = next(
            (task.id for task in tasks if task.status in {"editing", "verifying"}),
            None,
        )
        await self._store.record_decision(
            CodingDecision(
                id=decision_id,
                run_id=run_id,
                task_id=task_id,
                point="feedback",
                provider="(human)",
                outcome=text,
                created_at=_iso(_now(self._clock)),
            )
        )

    async def _start(self, run: JobRun, coding_input: Mapping[str, Any]) -> None:
        result = await self._starter.start(dict(coding_input))
        await self._bind(run, result.run_id)
        self._heartbeat.clear_error()
        try:
            await self._heartbeat.beat(result.run_id)
        except Exception as exc:  # noqa: BLE001 - a lost heartbeat must not replace the run result
            self._heartbeat.record_error(exc)
        self._apply_result(run, result)

    async def _resume(self, run: JobRun, run_id: str) -> None:
        coding_run = await self._store.get_run(run_id)
        if coding_run is None:
            self._fail(run, f"run_not_found: {run_id}")
            return
        await self._bind(run, run_id)
        if coding_run.status in _ACTIVE_STATUSES:
            latest = await self._heartbeat.latest(run_id)
            if self._heartbeat.is_live(latest):
                await self._record_duplicate(run_id)
                run.status = JobStatus.SUCCEEDED
                run.result = {
                    "coding_run_id": run_id,
                    "status": "duplicate_refused",
                    "reason": "live_heartbeat",
                }
                run.finished_at = _now(self._clock)
                return
        await self._heartbeat.take_ownership(run_id)
        feedback = await self._latest_feedback(run_id)
        async with self._heartbeat.monitor(run_id):
            result = await self._starter.resume(run_id, feedback=feedback)
        self._apply_result(run, result)

    async def _latest_feedback(self, run_id: str) -> str | None:
        approvals = await self._store.list_approvals(run_id)
        if not approvals:
            return None
        return approvals[-1].feedback or None

    async def _bind(self, run: JobRun, run_id: str) -> None:
        await self._store.bind_job(
            CodingJobBinding(
                run_id=run_id,
                job_run_id=str(run.run_id),
                attempt_number=run.attempt_number,
                trigger_id=run.spec.trigger_id,
                bound_at=_iso(_now(self._clock)),
            )
        )

    async def _record_duplicate(self, run_id: str) -> None:
        await self._store.record_decision(
            CodingDecision(
                id=uuid.uuid4().hex,
                run_id=run_id,
                point="job_duplicate",
                provider="(rule)",
                outcome="duplicate_refused",
                created_at=_iso(_now(self._clock)),
                fallback=False,
            )
        )

    def _apply_result(self, run: JobRun, result: CodingRunResult) -> None:
        run.finished_at = _now(self._clock)
        if result.status == "completed":
            run.status = JobStatus.SUCCEEDED
            run.result = {
                "coding_run_id": result.run_id,
                "status": "completed",
                "branch": result.branch,
                "head_sha": result.head_sha,
                "diff_stat": result.diff_stat,
            }
            return
        if result.status == "paused":
            if result.approval_id is None:
                self._fail(run, "paused_without_approval")
                return
            run.status = JobStatus.SUCCEEDED
            run.result = {
                "coding_run_id": result.run_id,
                "status": "paused",
                "approval_id": result.approval_id,
            }
            return
        if result.status in {"aborted", "cancelled"}:
            run.status = JobStatus.CANCELLED
            return
        if result.status == "partial":
            self._fail(run, f"partial: {result.detail or 'run stopped before completion'}")
            return
        self._fail(run, f"coding run ended {result.status!r}: {result.detail or ''}".strip())

    def _fail(self, run: JobRun, error: str) -> None:
        run.status = JobStatus.FAILED
        run.error = error
        run.result = None
        run.finished_at = _now(self._clock)

    async def reconcile(self) -> int:
        """Emit the missing resume signal for decided approvals, exactly once."""

        if self._resume_emitter is None:
            raise RunnerError("no resume emitter is configured for reconciliation")
        approvals = await self._store.find_unresumed_approvals()
        emitted = 0
        for approval in approvals:
            if approval.decision not in _RESUMABLE_DECISIONS:
                continue
            await self._resume_emitter(approval)
            await self._store.mark_resume_requested(approval.id, at=_iso(_now(self._clock)))
            emitted += 1
        return emitted


def _feedback_decision_id(run_id: str, idempotency_key: str) -> str:
    digest = hashlib.sha256(f"{run_id}:{idempotency_key}".encode()).hexdigest()[:32]
    return f"feedback-{digest}"


def _accepts_keyword(callable_: Any, name: str) -> bool:
    try:
        parameters = inspect.signature(callable_).parameters
    except (TypeError, ValueError):
        return False
    return name in parameters
