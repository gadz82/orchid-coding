"""Task value objects and the per-task state machine.

A task is immutable: every transition returns a new value and is checked, so a
committed task cannot silently run again and an interrupted attempt stays
visible. Attempts live on the task because a resumed run must be able to show
what was tried, how it ended, and what the verifier said.

The store does not have a column for every in-memory field. Constraints,
dependencies and attempt records travel in the stored task payload under the
reserved ``task``, ``attempts``, ``request`` and ``run`` keys. The in-memory
payload carries only executor keys; the session adds the reserved keys at the
store boundary so an executor cannot clobber them.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, Literal, Self

from ..store.base import CodingTask

__all__ = [
    "AttemptStatus",
    "CodingTaskSpec",
    "RunTask",
    "TaskAttempt",
    "TaskOutcome",
    "TaskOutcomeStatus",
    "TaskStateError",
    "TaskStatus",
]

TaskStatus = Literal["pending", "planned", "editing", "verifying", "committed", "failed"]
AttemptStatus = Literal["started", "committed", "failed", "paused", "cancelled"]
TaskOutcomeStatus = Literal["committed", "failed", "paused"]

_TASK_STATUSES: frozenset[str] = frozenset({"pending", "planned", "editing", "verifying", "committed", "failed"})
_ATTEMPT_STATUSES: frozenset[str] = frozenset({"started", "committed", "failed", "paused", "cancelled"})
_OUTCOME_STATUSES: frozenset[str] = frozenset({"committed", "failed", "paused"})
_RESERVED_PAYLOAD_KEYS: frozenset[str] = frozenset({"task", "attempts", "request", "run"})
_TRANSITIONS: dict[str, frozenset[str]] = {
    "pending": frozenset({"planned", "failed"}),
    "planned": frozenset({"editing", "failed"}),
    "editing": frozenset({"verifying", "failed", "planned"}),
    "verifying": frozenset({"committed", "failed", "planned"}),
    "committed": frozenset(),
    "failed": frozenset(),
}


class TaskStateError(RuntimeError):
    """A transition or attempt update was requested in the wrong state."""

    code = "invalid_task_transition"


def _iso(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat()


def _datetime(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def _as_task_status(value: str) -> TaskStatus:
    if value not in _TASK_STATUSES:
        raise TaskStateError(f"unknown task status {value!r}; accepted: {', '.join(sorted(_TASK_STATUSES))}")
    return value  # type: ignore[return-value]


def _as_attempt_status(value: str) -> AttemptStatus:
    if value not in _ATTEMPT_STATUSES:
        raise TaskStateError(f"unknown attempt status {value!r}; accepted: {', '.join(sorted(_ATTEMPT_STATUSES))}")
    return value  # type: ignore[return-value]


def _str_tuple(value: Any, label: str) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)) or any(not isinstance(item, str) for item in value):
        raise TaskStateError(f"{label} must be a list of strings")
    return tuple(value)


@dataclass(frozen=True, slots=True)
class CodingTaskSpec:
    """The operator's goal, or one step emitted by the planner.

    ``depends_on`` refers to 1-based task sequence numbers in the same plan; the
    run session resolves them to task ids before scheduling. The facade's public
    spec leaves it empty.
    """

    goal: str
    acceptance: tuple[str, ...] = ()
    target_paths: tuple[str, ...] = ()
    constraints: tuple[str, ...] = ()
    depends_on: tuple[int, ...] = ()

    def __post_init__(self) -> None:
        if not self.goal or not self.goal.strip():
            raise ValueError("task goal must be non-empty")
        object.__setattr__(self, "acceptance", tuple(self.acceptance))
        object.__setattr__(self, "target_paths", tuple(self.target_paths))
        object.__setattr__(self, "constraints", tuple(self.constraints))
        object.__setattr__(self, "depends_on", tuple(int(dependency) for dependency in self.depends_on))
        if any(dependency < 1 for dependency in self.depends_on):
            raise ValueError("task dependencies are 1-based sequence numbers")

    def as_dict(self) -> dict[str, Any]:
        """Render the spec for the durable request record on the first task."""

        return {
            "goal": self.goal,
            "acceptance": list(self.acceptance),
            "target_paths": list(self.target_paths),
            "constraints": list(self.constraints),
            "depends_on": list(self.depends_on),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        return cls(
            goal=str(data["goal"]),
            acceptance=tuple(str(value) for value in data.get("acceptance", ())),
            target_paths=tuple(str(value) for value in data.get("target_paths", ())),
            constraints=tuple(str(value) for value in data.get("constraints", ())),
            depends_on=tuple(int(value) for value in data.get("depends_on", ())),
        )


@dataclass(frozen=True, slots=True)
class TaskAttempt:
    """One executor invocation for a task."""

    number: int
    started_at: datetime
    status: AttemptStatus = "started"
    finished_at: datetime | None = None
    verifier_verdict: str | None = None
    detail: str | None = None

    def __post_init__(self) -> None:
        _as_attempt_status(self.status)
        if self.number < 1:
            raise TaskStateError("attempt numbers start at 1")
        if self.status == "started" and self.finished_at is not None:
            raise TaskStateError("a started attempt cannot have a finish time")
        if self.status != "started" and self.finished_at is None:
            raise TaskStateError("a finished attempt needs a finish time")
        if self.finished_at is not None and self.finished_at < self.started_at:
            raise TaskStateError("attempt finish time cannot precede its start time")

    def finish(
        self,
        status: AttemptStatus,
        *,
        at: datetime,
        verifier_verdict: str | None = None,
        detail: str | None = None,
    ) -> TaskAttempt:
        """Close a started attempt exactly once."""

        if self.status != "started":
            raise TaskStateError(f"attempt {self.number} already finished as {self.status}")
        if status == "started":
            raise TaskStateError("finishing an attempt requires a terminal attempt status")
        return replace(
            self,
            status=status,
            finished_at=at,
            verifier_verdict=verifier_verdict if verifier_verdict is not None else self.verifier_verdict,
            detail=detail if detail is not None else self.detail,
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "number": self.number,
            "started_at": _iso(self.started_at),
            "finished_at": _iso(self.finished_at) if self.finished_at is not None else None,
            "status": self.status,
            "verifier_verdict": self.verifier_verdict,
            "detail": self.detail,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TaskAttempt:
        return cls(
            number=int(data["number"]),
            started_at=_datetime(str(data["started_at"])),
            status=_as_attempt_status(str(data.get("status", "started"))),
            finished_at=_datetime(str(data["finished_at"])) if data.get("finished_at") else None,
            verifier_verdict=data.get("verifier_verdict"),
            detail=data.get("detail"),
        )


@dataclass(frozen=True, slots=True)
class RunTask:
    """An ordered task and everything the run knows about its attempts.

    The payload carries executor keys only; the session adds the reserved
    ``task``, ``attempts``, ``request`` and ``run`` keys at the store boundary.
    """

    id: str
    run_id: str
    sequence: int
    goal: str
    status: TaskStatus
    created_at: str
    updated_at: str
    acceptance: tuple[str, ...] = ()
    target_paths: tuple[str, ...] = ()
    constraints: tuple[str, ...] = ()
    depends_on: tuple[str, ...] = ()
    attempts: tuple[TaskAttempt, ...] = ()
    verifier_verdict: str | None = None
    payload: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.id or not self.run_id:
            raise TaskStateError("a task needs an id and a run id")
        if self.sequence < 1:
            raise TaskStateError("task sequence numbers start at 1")
        _as_task_status(self.status)
        object.__setattr__(self, "acceptance", tuple(self.acceptance))
        object.__setattr__(self, "target_paths", tuple(self.target_paths))
        object.__setattr__(self, "constraints", tuple(self.constraints))
        object.__setattr__(self, "depends_on", tuple(self.depends_on))
        object.__setattr__(self, "attempts", tuple(self.attempts))
        object.__setattr__(self, "payload", dict(self.payload))

    @property
    def last_attempt(self) -> TaskAttempt | None:
        return self.attempts[-1] if self.attempts else None

    @property
    def next_attempt_number(self) -> int:
        return len(self.attempts) + 1

    @property
    def current_attempt_number(self) -> int | None:
        return self.last_attempt.number if self.last_attempt is not None else None

    @classmethod
    def create(
        cls,
        *,
        task_id: str,
        run_id: str,
        sequence: int,
        goal: str,
        acceptance: tuple[str, ...] = (),
        target_paths: tuple[str, ...] = (),
        constraints: tuple[str, ...] = (),
        depends_on: tuple[str, ...] = (),
        created_at: datetime,
    ) -> Self:
        stamp = _iso(created_at)
        return cls(
            id=task_id,
            run_id=run_id,
            sequence=sequence,
            goal=goal,
            status="pending",
            created_at=stamp,
            updated_at=stamp,
            acceptance=acceptance,
            target_paths=target_paths,
            constraints=constraints,
            depends_on=depends_on,
        )

    @classmethod
    def from_stored(cls, task: CodingTask) -> Self:
        stored = dict(task.payload)
        session = stored.get("task")
        task_data = session if isinstance(session, Mapping) else {}
        raw_attempts = stored.get("attempts", [])
        if not isinstance(raw_attempts, list):
            raise TaskStateError(f"task {task.id} has a malformed attempts payload")
        if any(not isinstance(attempt, Mapping) for attempt in raw_attempts):
            raise TaskStateError(f"task {task.id} has a malformed attempt record")
        attempts = tuple(TaskAttempt.from_dict(attempt) for attempt in raw_attempts)
        return cls(
            id=task.id,
            run_id=task.run_id,
            sequence=task.sequence,
            goal=task.goal,
            status=_as_task_status(task.status),
            created_at=task.created_at,
            updated_at=task.updated_at,
            acceptance=_str_tuple(task.acceptance, "task acceptance"),
            target_paths=_str_tuple(task.target_paths, "task target_paths"),
            constraints=_str_tuple(task_data.get("constraints", []), "task constraints"),
            depends_on=_str_tuple(task_data.get("depends_on", []), "task depends_on"),
            attempts=attempts,
            verifier_verdict=task.verifier_verdict,
            payload={key: value for key, value in stored.items() if key not in _RESERVED_PAYLOAD_KEYS},
        )

    def _transition(self, target: TaskStatus, *, at: datetime) -> Self:
        if target not in _TRANSITIONS[self.status]:
            raise TaskStateError(f"task {self.id} cannot move from {self.status} to {target}")
        return replace(self, status=target, updated_at=_iso(at))

    def plan(self, *, at: datetime) -> Self:
        """Record that the task has an approved plan; the implementation has not started."""

        return self._transition("planned", at=at)

    def begin_attempt(self, *, started_at: datetime) -> Self:
        """Start a new executor attempt and move the task into editing."""

        if self.status not in {"pending", "planned"}:
            raise TaskStateError(f"task {self.id} cannot start an attempt from {self.status}")
        planned = self if self.status == "planned" else self._transition("planned", at=started_at)
        editing = planned._transition("editing", at=started_at)
        attempt = TaskAttempt(number=planned.next_attempt_number, started_at=started_at)
        return replace(editing, attempts=(*planned.attempts, attempt), updated_at=_iso(started_at))

    def begin_verifying(self, *, at: datetime) -> Self:
        """Record that editing is finished and verification is running."""

        return self._transition("verifying", at=at)

    def commit(
        self,
        *,
        at: datetime,
        verifier_verdict: str | None = None,
        payload: Mapping[str, Any] | None = None,
    ) -> Self:
        """Close a verified task as committed."""

        committed = self._transition("committed", at=at)
        return committed._finish_attempt("committed", at=at, verifier_verdict=verifier_verdict, payload=payload)

    def fail(
        self,
        *,
        at: datetime,
        detail: str | None = None,
        verifier_verdict: str | None = None,
        payload: Mapping[str, Any] | None = None,
    ) -> Self:
        """Close a task as failed, finalising a started attempt when there is one."""

        failed = self._transition("failed", at=at)
        if failed.last_attempt is not None and failed.last_attempt.status == "started":
            failed = failed._finish_attempt(
                "failed", at=at, verifier_verdict=verifier_verdict, detail=detail, payload=payload
            )
        elif payload:
            failed = replace(failed, payload={**failed.payload, **payload})
        return failed

    def pause(
        self,
        *,
        at: datetime,
        detail: str | None = None,
        verifier_verdict: str | None = None,
        payload: Mapping[str, Any] | None = None,
    ) -> Self:
        """Stop at a human boundary without claiming the task either way."""

        if self.status not in {"editing", "verifying"}:
            raise TaskStateError(f"task {self.id} cannot pause from {self.status}")
        return self._finish_attempt("paused", at=at, verifier_verdict=verifier_verdict, detail=detail, payload=payload)

    def cancel_attempt(self, *, at: datetime, detail: str | None = None) -> Self:
        """Close the in-flight attempt after a cancellation or deadline stop."""

        if self.status not in {"editing", "verifying"} or self.last_attempt is None:
            raise TaskStateError(f"task {self.id} has no attempt to cancel in status {self.status}")
        if self.last_attempt.status != "started":
            return self
        return self._finish_attempt("cancelled", at=at, detail=detail)

    def reset_for_resume(self, *, at: datetime) -> Self:
        """Return an interrupted task to the queue so a new attempt can run."""

        if self.status in {"planned", "pending"}:
            return self
        reset = self._transition("planned", at=at)
        if reset.last_attempt is not None and reset.last_attempt.status == "started":
            reset = reset._finish_attempt("cancelled", at=at, detail="interrupted attempt")
        return reset

    def _finish_attempt(
        self,
        status: AttemptStatus,
        *,
        at: datetime,
        verifier_verdict: str | None = None,
        detail: str | None = None,
        payload: Mapping[str, Any] | None = None,
    ) -> Self:
        if not self.attempts:
            raise TaskStateError(f"task {self.id} has no attempt to finish")
        attempts = (
            *self.attempts[:-1],
            self.attempts[-1].finish(status, at=at, verifier_verdict=verifier_verdict, detail=detail),
        )
        return replace(
            self,
            attempts=attempts,
            verifier_verdict=verifier_verdict if verifier_verdict is not None else self.verifier_verdict,
            payload={**self.payload, **payload} if payload else self.payload,
            updated_at=_iso(at),
        )

    def payload_for_store(self) -> dict[str, Any]:
        payload = {key: value for key, value in self.payload.items() if key not in _RESERVED_PAYLOAD_KEYS}
        payload["task"] = {"constraints": list(self.constraints), "depends_on": list(self.depends_on)}
        payload["attempts"] = [attempt.as_dict() for attempt in self.attempts]
        return payload

    def to_store(self) -> CodingTask:
        return CodingTask(
            id=self.id,
            run_id=self.run_id,
            sequence=self.sequence,
            goal=self.goal,
            status=self.status,
            created_at=self.created_at,
            updated_at=self.updated_at,
            acceptance=self.acceptance,
            target_paths=self.target_paths,
            attempts=len(self.attempts),
            verifier_verdict=self.verifier_verdict,
            payload=self.payload_for_store(),
        )


@dataclass(frozen=True, slots=True)
class TaskOutcome:
    """What an executor returns for one task: a committed step, a failure or a pause.

    The executor owns retries inside a task; the run session records one attempt
    per ``execute`` call and aggregates the terminal outcome into the run status.
    """

    status: TaskOutcomeStatus
    verifier_verdict: str | None = None
    detail: str | None = None
    approval_id: str | None = None
    payload: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.status not in _OUTCOME_STATUSES:
            raise ValueError(
                f"unknown task outcome status {self.status!r}; accepted: {', '.join(sorted(_OUTCOME_STATUSES))}"
            )
        object.__setattr__(self, "payload", dict(self.payload))

    @classmethod
    def committed(
        cls,
        *,
        verifier_verdict: str | None = None,
        detail: str | None = None,
        payload: Mapping[str, Any] | None = None,
    ) -> Self:
        return cls(
            status="committed",
            verifier_verdict=verifier_verdict,
            detail=detail,
            payload=payload or {},
        )

    @classmethod
    def failed(
        cls,
        *,
        detail: str | None = None,
        verifier_verdict: str | None = None,
        payload: Mapping[str, Any] | None = None,
    ) -> Self:
        return cls(
            status="failed",
            verifier_verdict=verifier_verdict,
            detail=detail,
            payload=payload or {},
        )

    @classmethod
    def paused(
        cls,
        *,
        approval_id: str | None = None,
        detail: str | None = None,
        verifier_verdict: str | None = None,
        payload: Mapping[str, Any] | None = None,
    ) -> Self:
        return cls(
            status="paused",
            approval_id=approval_id,
            verifier_verdict=verifier_verdict,
            detail=detail,
            payload=payload or {},
        )
