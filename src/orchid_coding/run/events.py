"""Durable run-event contract, payload sanitizers and the best-effort recorder.

This module depends on the standard library, the shared redaction policy and the
store port only; it never imports ``orchid_ai`` or LangGraph. Event payloads are
already compact before they reach the store and the redacting store applies the
same boundary again on write. Emission is deliberately best effort: an event
storage or publication failure is logged and suppressed so progress observability
never changes a run outcome, ordering, quota or cancellation behavior.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import math
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import PurePosixPath
from typing import Any, Final, Protocol

from ..security.redaction import redact_value
from ..store.base import CodingRunEvent, OrchidCodingStore

__all__ = [
    "APPROVAL_DECIDED",
    "APPROVAL_PENDING",
    "COUNCIL_DECISION",
    "COUNCIL_FALLBACK",
    "COUNCIL_PROPOSAL",
    "COUNCIL_STARTED",
    "DEFAULT_EVENT_RETENTION",
    "EDIT_APPLIED",
    "EDIT_FAILED",
    "EDIT_PROPOSED",
    "EVENT_TYPES",
    "MAX_EVENT_STRING",
    "REVIEW_OUTCOME",
    "RUN_ABORTED",
    "RUN_CANCELLED",
    "RUN_COMPLETED",
    "RUN_DEADLINE",
    "RUN_ERROR",
    "RUN_FAILED",
    "RUN_PARTIAL",
    "RUN_PAUSED",
    "RUN_QUEUED",
    "RUN_RESUMED",
    "RUN_STARTED",
    "TASK_FINISHED",
    "TASK_STARTED",
    "TERMINAL_EVENT_TYPES",
    "VERIFICATION_RESULT",
    "VERIFICATION_STARTED",
    "EventClock",
    "InProcessRunEventNotifier",
    "NullRunEventNotifier",
    "RunEventNotifier",
    "RunEventRecorder",
    "SystemEventClock",
    "approval_event_payload",
    "clip_event_text",
    "council_decision_payload",
    "council_fallback_payload",
    "council_proposal_payload",
    "council_started_payload",
    "edit_event_payload",
    "event_json",
    "review_event_payload",
    "run_event_payload",
    "sanitize_event_payload",
    "task_event_payload",
    "verification_event_payload",
]

logger = logging.getLogger(__name__)

DEFAULT_EVENT_RETENTION: Final[int] = 5000
MAX_EVENT_STRING: Final[int] = 500

RUN_QUEUED: Final[str] = "run.queued"
RUN_STARTED: Final[str] = "run.started"
RUN_RESUMED: Final[str] = "run.resumed"
RUN_PAUSED: Final[str] = "run.paused"
RUN_COMPLETED: Final[str] = "run.completed"
RUN_PARTIAL: Final[str] = "run.partial"
RUN_FAILED: Final[str] = "run.failed"
RUN_ABORTED: Final[str] = "run.aborted"
RUN_CANCELLED: Final[str] = "run.cancelled"
RUN_ERROR: Final[str] = "run.error"
RUN_DEADLINE: Final[str] = "run.deadline"
TASK_STARTED: Final[str] = "task.started"
TASK_FINISHED: Final[str] = "task.finished"
EDIT_PROPOSED: Final[str] = "edit.proposed"
EDIT_APPLIED: Final[str] = "edit.applied"
EDIT_FAILED: Final[str] = "edit.failed"
VERIFICATION_STARTED: Final[str] = "verification.started"
VERIFICATION_RESULT: Final[str] = "verification.result"
REVIEW_OUTCOME: Final[str] = "review.outcome"
APPROVAL_PENDING: Final[str] = "approval.pending"
APPROVAL_DECIDED: Final[str] = "approval.decided"
COUNCIL_STARTED: Final[str] = "council.started"
COUNCIL_PROPOSAL: Final[str] = "council.proposal"
COUNCIL_DECISION: Final[str] = "council.decision"
COUNCIL_FALLBACK: Final[str] = "council.fallback"

EVENT_TYPES: Final[frozenset[str]] = frozenset(
    {
        RUN_QUEUED,
        RUN_STARTED,
        RUN_RESUMED,
        RUN_PAUSED,
        RUN_COMPLETED,
        RUN_PARTIAL,
        RUN_FAILED,
        RUN_ABORTED,
        RUN_CANCELLED,
        RUN_ERROR,
        RUN_DEADLINE,
        TASK_STARTED,
        TASK_FINISHED,
        EDIT_PROPOSED,
        EDIT_APPLIED,
        EDIT_FAILED,
        VERIFICATION_STARTED,
        VERIFICATION_RESULT,
        REVIEW_OUTCOME,
        APPROVAL_PENDING,
        APPROVAL_DECIDED,
        COUNCIL_STARTED,
        COUNCIL_PROPOSAL,
        COUNCIL_DECISION,
        COUNCIL_FALLBACK,
    }
)
TERMINAL_EVENT_TYPES: Final[frozenset[str]] = frozenset(
    {RUN_COMPLETED, RUN_PARTIAL, RUN_FAILED, RUN_ABORTED, RUN_CANCELLED}
)

# Keys whose values are intentionally never persisted in progress events:
# raw diffs, model output, source bodies and absolute worktree paths.
_OMIT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "context_content",
        "content",
        "diff",
        "messages",
        "model_output",
        "new_text",
        "output",
        "prompt",
        "raw_model_output",
        "raw_output",
        "source",
        "stderr",
        "stdout",
        "workspace_path",
        "worktree",
        "worktree_path",
    }
)
_ABS_PATH = re.compile(r"(?<![\w:])/(?:[A-Za-z0-9_.\-]+/)+[A-Za-z0-9_.\-]+")
_WIN_ABS_PATH = re.compile(r"\b[A-Za-z]:\\(?:[^\\\s]+\\)*[^\\\s]+")


class EventClock(Protocol):
    """Minimal clock seam used for event timestamps."""

    def now(self) -> datetime: ...


class SystemEventClock:
    """Wall clock for production event timestamps."""

    def now(self) -> datetime:
        return datetime.now(UTC)


def clip_event_text(value: Any, limit: int = MAX_EVENT_STRING) -> str:
    """Return redacted, bounded text no longer than ``limit`` characters."""

    limit = max(limit, 4)
    text = value if isinstance(value, str) else str(value)
    redacted = redact_value(text)
    if not isinstance(redacted, str):
        redacted = str(redacted)
    if len(redacted) <= limit:
        return redacted
    return redacted[: limit - 3] + "..."


def _scrub_absolute_paths(text: str) -> str:
    if text.startswith("/") and "\n" not in text:
        name = PurePosixPath(text.replace("\\", "/")).name
        return name or "."
    text = _ABS_PATH.sub(lambda match: PurePosixPath(match.group(0)).name or ".", text)
    return _WIN_ABS_PATH.sub(lambda match: match.group(0).rsplit("\\", 1)[-1], text)


def _sanitize_value(value: Any, limit: int) -> Any:
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        return clip_event_text(_scrub_absolute_paths(value), limit)
    if isinstance(value, Mapping):
        sanitized: dict[str, Any] = {}
        for raw_key, item in value.items():
            key = clip_event_text(str(raw_key), min(limit, 120))
            lowered = str(raw_key).strip().lower()
            if lowered in _OMIT_KEYS or key.strip().lower() in _OMIT_KEYS:
                continue
            sanitized[key] = _sanitize_value(item, limit)
        return sanitized
    if isinstance(value, (list, tuple)):
        return [_sanitize_value(item, limit) for item in value]
    return clip_event_text(str(value), limit)


def sanitize_event_payload(
    payload: Mapping[str, Any] | None = None,
    *,
    limit: int = MAX_EVENT_STRING,
) -> dict[str, Any]:
    """Return a JSON-safe, secret-redacted, bounded copy of an event payload."""

    if payload is None:
        return {}
    if not isinstance(payload, Mapping):
        return {"value": _sanitize_value(payload, limit)}
    sanitized = _sanitize_value(payload, limit)
    return sanitized if isinstance(sanitized, dict) else {}


def _compact(mapping: Mapping[str, Any]) -> dict[str, Any]:
    return sanitize_event_payload({key: value for key, value in mapping.items() if value is not None})


def run_event_payload(
    status: str,
    *,
    detail: str | None = None,
    approval_id: str | None = None,
    report_path: str | None = None,
) -> dict[str, Any]:
    """Build the payload for one lifecycle/terminal run event."""

    return _compact(
        {
            "status": status,
            "detail": detail,
            "approval_id": approval_id,
            "report_path": report_path,
        }
    )


def task_event_payload(
    task_id: str,
    sequence: int,
    attempt: int,
    *,
    status: str | None = None,
    verdict: str | None = None,
    detail: str | None = None,
) -> dict[str, Any]:
    """Build a task attempt start/finish payload."""

    return _compact(
        {
            "task_id": task_id,
            "sequence": sequence,
            "attempt": attempt,
            "status": status,
            "verdict": verdict,
            "verifier_verdict": verdict,
            "detail": detail,
        }
    )


def edit_event_payload(
    task_id: str | None,
    path: str,
    op: str,
    *,
    symbol: str = "",
    kind: str = "",
    rationale: str | None = None,
    detail: str | None = None,
    before_hash: str | None = None,
    after_hash: str | None = None,
    error_code: str | None = None,
    resolved_by: str | None = None,
) -> dict[str, Any]:
    """Build an edit proposed/applied/failed payload without source bodies."""

    return _compact(
        {
            "task_id": task_id,
            "path": path,
            "op": op,
            "symbol": symbol,
            "kind": kind,
            "rationale": rationale,
            "detail": detail,
            "before_hash": before_hash[:12] if before_hash else None,
            "after_hash": after_hash[:12] if after_hash else None,
            "error_code": error_code,
            "resolved_by": resolved_by,
        }
    )


def verification_event_payload(
    task_id: str,
    command: str,
    *,
    argv: Sequence[str] = (),
    exit_code: int | None = None,
    duration_ms: int | None = None,
    timed_out: bool = False,
    output_excerpt: str | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    """Build a verification start/result payload with a bounded output excerpt."""

    excerpt = clip_event_text(output_excerpt) if output_excerpt else None
    if excerpt:
        excerpt = _scrub_absolute_paths(excerpt)
    return _compact(
        {
            "task_id": task_id,
            "command": command,
            "argv": list(argv),
            "exit_code": exit_code,
            "duration_ms": duration_ms,
            "timed_out": timed_out if exit_code is not None else None,
            "output_excerpt": excerpt,
            "error": error,
        }
    )


def review_event_payload(
    task_id: str,
    attempt: int,
    decision: str,
    model: str,
    *,
    rationale: str | None = None,
    risk: str | None = None,
) -> dict[str, Any]:
    """Build a reviewer outcome payload."""

    return _compact(
        {
            "task_id": task_id,
            "attempt": attempt,
            "decision": decision,
            "model": model,
            "rationale": rationale,
            "risk": risk,
        }
    )


def approval_event_payload(
    approval_id: str,
    kind: str,
    *,
    task_id: str | None = None,
    summary: str | None = None,
    risk: str | None = None,
    decision: str | None = None,
    remember: bool | None = None,
) -> dict[str, Any]:
    """Build an approval pending/decided payload."""

    return _compact(
        {
            "approval_id": approval_id,
            "kind": kind,
            "task_id": task_id,
            "summary": summary,
            "risk": risk,
            "decision": decision,
            "remember": remember,
        }
    )


def council_started_payload(
    pipeline: str,
    proposers: Sequence[Mapping[str, Any]],
    judge: Mapping[str, Any],
) -> dict[str, Any]:
    """Build compact council-start metadata (no prompts or credentials)."""

    return _compact(
        {
            "pipeline": pipeline,
            "proposers": [
                {
                    "agent": clip_event_text(item.get("agent", ""), 120),
                    "model": clip_event_text(item.get("model", ""), 120),
                }
                for item in proposers[:8]
                if isinstance(item, Mapping)
            ],
            "judge": {
                "agent": clip_event_text(judge.get("agent", ""), 120),
                "model": clip_event_text(judge.get("model", ""), 120),
            },
        }
    )


def council_proposal_payload(
    index: int,
    agent: str,
    model: str,
    summary: str,
) -> dict[str, Any]:
    """Build one bounded proposal event payload (summary only, never raw output)."""

    return _compact(
        {
            "index": index,
            "agent": clip_event_text(agent, 120),
            "model": clip_event_text(model, 120),
            "summary": clip_event_text(summary, 300),
        }
    )


def council_decision_payload(
    label: str,
    confidence: float | None,
    rationale: str | None,
    model: str,
    *,
    fallback: bool = False,
) -> dict[str, Any]:
    """Build compact judge/selection decision metadata."""

    return _compact(
        {
            "label": clip_event_text(label, 120),
            "confidence": confidence,
            "rationale": clip_event_text(rationale, 300) if rationale is not None else None,
            "model": clip_event_text(model, 120),
            "fallback": bool(fallback),
        }
    )


def council_fallback_payload(reason: str, detail: str | None = None) -> dict[str, Any]:
    """Build compact fallback metadata (reason and bounded detail)."""

    return _compact(
        {
            "reason": clip_event_text(reason, 120),
            "detail": clip_event_text(detail, 300) if detail else None,
        }
    )


class RunEventNotifier(Protocol):
    """Publication seam notified after a durable event append succeeds."""

    async def notify(self, event: CodingRunEvent) -> None: ...


class NullRunEventNotifier:
    """Default no-op notifier."""

    async def notify(self, event: CodingRunEvent) -> None:
        return None


class InProcessRunEventNotifier:
    """Asyncio wake-up adapter for in-process stream watchers."""

    def __init__(self) -> None:
        self._event = asyncio.Event()
        self._last: CodingRunEvent | None = None

    @property
    def last_event(self) -> CodingRunEvent | None:
        return self._last

    async def notify(self, event: CodingRunEvent) -> None:
        self._last = event
        self._event.set()

    async def wait(self, timeout: float | None = None) -> bool:
        try:
            if timeout is None:
                await self._event.wait()
            else:
                await asyncio.wait_for(self._event.wait(), timeout)
        except TimeoutError:
            return False
        finally:
            self._event.clear()
        return True


# ORCHID-MEM: 01a27fb4-435d-7798-8d81-a0b4fbfebb11 — Durable run-event recorder: sanitized bounded payloads, retention and best-effort notification.
class RunEventRecorder:
    """Append sanitized events to the store and notify an optional notifier."""

    def __init__(
        self,
        store: OrchidCodingStore,
        *,
        retention_limit: int = DEFAULT_EVENT_RETENTION,
        notifier: Any | None = None,
        clock: EventClock | None = None,
    ) -> None:
        if not isinstance(retention_limit, int) or isinstance(retention_limit, bool) or retention_limit < 1:
            raise ValueError("retention_limit must be a positive integer")
        self._store = store
        self._retention_limit = retention_limit
        self._notifier = notifier
        self._clock = clock or SystemEventClock()

    @property
    def retention_limit(self) -> int:
        return self._retention_limit

    def _timestamp(self) -> str:
        now = self._clock.now()
        if now.tzinfo is None:
            now = now.replace(tzinfo=UTC)
        return now.astimezone(UTC).isoformat()

    async def emit(
        self,
        run_id: str,
        event_type: str,
        payload: Mapping[str, Any] | None = None,
        *,
        at: str | None = None,
    ) -> CodingRunEvent | None:
        """Best-effort append + notify; failures are logged and never raised."""

        append = getattr(self._store, "append_run_event", None)
        if not callable(append):
            logger.warning("coding event store cannot append events; dropping %s for %s", event_type, run_id)
            return None
        try:
            safe_type = clip_event_text(event_type, 120)
            safe_payload = sanitize_event_payload(payload)
            stamp = at or self._timestamp()
            event = await append(
                run_id,
                safe_type,
                safe_payload,
                at=stamp,
                retention_limit=self._retention_limit,
            )
        except Exception:
            logger.warning("coding event append failed for %s %s", run_id, event_type, exc_info=True)
            return None
        await self._notify(event, run_id=run_id, event_type=event_type)
        return event

    async def _notify(self, event: CodingRunEvent, *, run_id: str, event_type: str) -> None:
        if self._notifier is None:
            return
        method = getattr(self._notifier, "notify", None)
        if not callable(method):
            method = getattr(self._notifier, "publish", None)
        if not callable(method):
            logger.warning("coding event notifier has no notify method for %s %s", run_id, event_type)
            return
        try:
            result = method(event)
            if inspect.isawaitable(result):
                await result
        except Exception:
            logger.warning("coding event notification failed for %s %s", run_id, event_type, exc_info=True)


def event_json(event: CodingRunEvent) -> str:
    """Return canonical compact JSON for one durable event envelope."""

    return json.dumps(
        {
            "run_id": event.run_id,
            "seq": event.seq,
            "type": event.event_type,
            "timestamp": event.created_at,
            "payload": dict(event.payload),
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )
