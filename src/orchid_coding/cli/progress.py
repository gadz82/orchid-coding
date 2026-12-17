"""CLI/REPL live progress rendering and ``watch`` stream helpers.

The module is read-only over the facade event/status seams: it renders bounded
human progress lines with the semantic CLI theme, emits canonical JSON-lines
for machine consumers, and follows durable run events with cursor reconnect and
bounded backoff. It never mutates run state, starts a model call or imports the
HTTP API/store.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import math
import re
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from ..run.events import (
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
    TERMINAL_EVENT_TYPES,
    VERIFICATION_RESULT,
    VERIFICATION_STARTED,
)
from ..security.redaction import redact_secrets, redact_value
from .render import ColorMode, render_metadata, render_status, status_token
from .theme import paint

__all__ = [
    "DEFAULT_POLL_INTERVAL",
    "MAX_RECONNECTS",
    "STOP_EVENT_TYPES",
    "event_json_line",
    "iter_live_run_events",
    "iter_run_events",
    "render_final_status",
    "render_no_events",
    "render_progress_event",
    "status_fallback_envelope",
    "status_fallback_line",
    "watch_exit_code",
    "watch_run",
]

DEFAULT_POLL_INTERVAL = 0.25
MAX_RECONNECTS = 5
_MAX_BACKOFF_SECONDS = 2.0
_MAX_FIELD_CHARS = 160
_MAX_FIELD_KEYS = 8
STOP_EVENT_TYPES: frozenset[str] = frozenset(TERMINAL_EVENT_TYPES | {RUN_PAUSED})
_TERMINAL_STATUSES: frozenset[str] = frozenset({"completed", "partial", "failed", "aborted", "cancelled"})
_NON_RETRYABLE_CODES: frozenset[str] = frozenset(
    {"run_not_found", "config_invalid", "facade_closed", "invalid_argument"}
)
_EVENT_STATUS: dict[str, str] = {
    RUN_COMPLETED: "completed",
    RUN_PARTIAL: "partial",
    RUN_FAILED: "failed",
    RUN_ABORTED: "aborted",
    RUN_CANCELLED: "cancelled",
    RUN_PAUSED: "paused",
}
_EVENT_FIELDS: dict[str, tuple[str, ...]] = {
    RUN_QUEUED: ("status", "detail", "approval_id"),
    RUN_STARTED: ("status", "detail", "report_path"),
    RUN_RESUMED: ("status", "detail", "approval_id"),
    RUN_PAUSED: ("status", "detail", "approval_id", "report_path"),
    RUN_COMPLETED: ("status", "detail", "approval_id", "report_path"),
    RUN_PARTIAL: ("status", "detail", "approval_id", "report_path"),
    RUN_FAILED: ("status", "detail", "approval_id", "report_path"),
    RUN_ABORTED: ("status", "detail", "approval_id", "report_path"),
    RUN_CANCELLED: ("status", "detail", "approval_id", "report_path"),
    RUN_ERROR: ("detail", "error_code", "status"),
    RUN_DEADLINE: ("detail", "status"),
    TASK_STARTED: ("task_id", "sequence", "attempt", "status"),
    TASK_FINISHED: ("task_id", "sequence", "attempt", "status", "verdict", "detail"),
    EDIT_PROPOSED: ("task_id", "path", "op", "symbol", "kind", "rationale"),
    EDIT_APPLIED: ("task_id", "path", "op", "symbol", "kind", "detail"),
    EDIT_FAILED: ("task_id", "path", "op", "symbol", "error_code", "detail"),
    VERIFICATION_STARTED: ("task_id", "command", "argv"),
    VERIFICATION_RESULT: (
        "task_id",
        "command",
        "exit_code",
        "duration_ms",
        "timed_out",
        "error",
    ),
    REVIEW_OUTCOME: ("task_id", "attempt", "decision", "model", "risk", "rationale"),
    APPROVAL_PENDING: ("approval_id", "kind", "task_id", "risk", "summary"),
    APPROVAL_DECIDED: ("approval_id", "kind", "task_id", "decision", "remember"),
}
_ANSI_ESCAPE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\))")
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_WHITESPACE = re.compile(r"\s+")
_SPACED_POSIX_PATH = re.compile(r"(?<![\w./:-])/(?:[^/\n\"'<>|;,]+/)+[^/\n\"'<>|;,]*\.[A-Za-z0-9]{1,12}\b")
_SPACED_POSIX_PATH_NO_EXT = re.compile(r"(?<![\w./:-])/(?:[^/\n\"'<>|;,]+/){2,}[^/\n\"'<>|;,]+")
_POSIX_PATH = re.compile(r"(?<![\w./:-])/(?:[^\s\"'<>|;,]+)")
_SPACED_WINDOWS_PATH = re.compile(
    r"(?:(?:[A-Za-z]:\\+|\\+)(?:[^\\\n\"'<>|;,]+\\+)*[^\\\n\"'<>|;,]*\.[A-Za-z0-9]{1,12}\b)"
)
_SPACED_WINDOWS_PATH_NO_EXT = re.compile(r"(?:(?:[A-Za-z]:\\+|\\+)(?:[^\\\n\"'<>|;,]+\\+)+[^\s\\\"'<>|;,]+)")
_WINDOWS_PATH = re.compile(r"(?:(?:[A-Za-z]:\\+|\\+)[^\s\"'<>|;,]+)")
_OMIT_PAYLOAD_KEYS: frozenset[str] = frozenset(
    {
        "content",
        "context_content",
        "diff",
        "messages",
        "model_output",
        "new_text",
        "output",
        "output_excerpt",
        "prompt",
        "raw_model_output",
        "raw_output",
        "source",
        "stderr",
        "stdout",
        "workspace_path",
        "worktree",
        "worktree_path",
        "before_text",
        "after_text",
        "body",
        "patch",
        "raw_diff",
    }
)


def _clip(value: Any, limit: int = _MAX_FIELD_CHARS) -> str:
    text = "" if value is None else str(value)
    return text[:limit] if len(text) <= limit else text[: limit - 3] + "..."


def _basename(path: str) -> str:
    cleaned = path.replace("\\", "/").rstrip("/")
    return cleaned.rsplit("/", 1)[-1] or "."


def _scrub_paths(text: str) -> str:
    # Windows paths (including JSON-escaped double backslashes) and spaced
    # POSIX paths are scrubbed before the generic single-segment fallback.
    for pattern in (
        _SPACED_WINDOWS_PATH,
        _SPACED_WINDOWS_PATH_NO_EXT,
        _WINDOWS_PATH,
        _SPACED_POSIX_PATH,
        _SPACED_POSIX_PATH_NO_EXT,
        _POSIX_PATH,
    ):
        text = pattern.sub(lambda match: _basename(match.group(0)), text)
    return text


def _sanitize_text(value: Any, limit: int = _MAX_FIELD_CHARS) -> str:
    text = "" if value is None else str(value)
    text = _ANSI_ESCAPE.sub("", text)
    text = redact_secrets(text)[0]
    text = _scrub_paths(text)
    text = _CONTROL_CHARS.sub(" ", text)
    text = _WHITESPACE.sub(" ", text).strip()
    return _clip(text, limit)


def _plain_value(value: Any, limit: int = _MAX_FIELD_CHARS) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return ""
    if isinstance(value, (Mapping, list, tuple)):
        try:
            rendered = json.dumps(redact_value(value), sort_keys=True, separators=(",", ":"), default=str)
        except (TypeError, ValueError):
            rendered = str(redact_value(value))
        return _sanitize_text(rendered, limit)
    return _sanitize_text(value, limit)


def _envelope_field(envelope: Any, name: str, default: Any = None) -> Any:
    if isinstance(envelope, Mapping):
        return envelope.get(name, default)
    return getattr(envelope, name, default)


def _envelope_dict(envelope: Any) -> dict[str, Any]:
    payload = _envelope_field(envelope, "payload", {})
    if not isinstance(payload, Mapping):
        payload = {"value": payload}
    return {
        "run_id": _envelope_field(envelope, "run_id", ""),
        "seq": _envelope_field(envelope, "seq", 0),
        "type": _envelope_field(envelope, "type", ""),
        "timestamp": _envelope_field(envelope, "timestamp", ""),
        "payload": dict(payload),
    }


def _event_seq(envelope: Any) -> int | None:
    raw = _envelope_field(envelope, "seq", None)
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw >= 0 else None
    if isinstance(raw, str) and raw.isdigit():
        return int(raw)
    return None


def _json_safe(value: Any) -> Any:
    if isinstance(value, str):
        return _scrub_paths(value)
    if value is None or isinstance(value, (bool, int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            return None
        return value
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return _clip(value)


def _event_details(event_type: str, payload: Mapping[str, Any]) -> str:
    fields = _EVENT_FIELDS.get(event_type)
    keys: Sequence[str]
    if fields is not None:
        keys = fields
    else:
        safe_keys = [str(key) for key in sorted(payload, key=str) if str(key).lower() not in _OMIT_PAYLOAD_KEYS]
        keys = tuple(safe_keys[:_MAX_FIELD_KEYS])
    parts: list[str] = []
    for key in keys:
        if key not in payload:
            continue
        value = payload.get(key)
        if value is None:
            continue
        rendered = _plain_value(value)
        if rendered:
            parts.append(f"{key}={rendered}")
    return " ".join(parts)


def _event_token(event_type: str, payload: Mapping[str, Any]) -> str:
    if event_type in STOP_EVENT_TYPES:
        status = str(payload.get("status") or _EVENT_STATUS.get(event_type) or "")
        return status_token(status or "active")
    if event_type in {EDIT_FAILED, RUN_ERROR, RUN_DEADLINE}:
        return "error" if event_type != RUN_DEADLINE else "warning"
    if event_type == APPROVAL_PENDING:
        return "warning"
    if event_type == EDIT_APPLIED:
        return "success"
    if event_type in {RUN_STARTED, RUN_RESUMED}:
        return "heading"
    return "metadata"


# ORCHID-MEM: 01a28056-e7a9-7f34-af7c-b4db17b063b3 — Bounded semantic human progress renderer and JSON-lines helpers for run events.
def render_progress_event(envelope: Any, *, mode: ColorMode = "plain") -> str:
    """Render one event envelope as a bounded human progress line."""

    event_type = _sanitize_text(_envelope_field(envelope, "type", "event"), 64) or "event"
    seq = _envelope_field(envelope, "seq", "")
    timestamp = _sanitize_text(_envelope_field(envelope, "timestamp", ""), 48)
    payload_raw = _envelope_field(envelope, "payload", {})
    payload = payload_raw if isinstance(payload_raw, Mapping) else {}
    head_parts: list[str] = []
    if timestamp:
        head_parts.append(timestamp)
    if seq not in (None, ""):
        head_parts.append(f"[#{_sanitize_text(seq, 24)}]")
    head = " ".join(head_parts)
    prefix = f"{head} {event_type}" if head else event_type
    details = _event_details(event_type, payload)
    line = f"{prefix} {details}" if details else prefix
    token = _event_token(event_type, payload)
    return paint(line, token, mode=mode)


def event_json_line(envelope: Any) -> str:
    """Serialize one envelope as canonical ANSI-free JSON-lines."""

    canonical = _json_safe(redact_value(_envelope_dict(envelope)))
    return json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _timestamp(now: Callable[[], Any] | None) -> str:
    value = now() if now is not None else datetime.now(UTC)
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def status_fallback_envelope(
    run_id: str,
    status: str,
    report_path: Any = None,
    *,
    timestamp: str | None = None,
) -> dict[str, Any]:
    """Build the documented pre-v2/no-events JSON fallback envelope."""

    return {
        "run_id": run_id,
        "seq": 0,
        "type": "run.status",
        "timestamp": timestamp or datetime.now(UTC).isoformat(),
        "payload": {
            "status": status,
            "report_path": str(report_path) if report_path is not None else None,
            "events": [],
        },
    }


def status_fallback_line(
    run_id: str,
    status: str,
    report_path: Any = None,
    *,
    timestamp: str | None = None,
) -> str:
    """Serialize the pre-v2/no-events fallback as one JSON line."""

    return json.dumps(
        status_fallback_envelope(run_id, status, report_path, timestamp=timestamp),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )


def render_no_events(
    run_id: str,
    *,
    status: str,
    report_path: Any = None,
    approval_id: Any = None,
    mode: ColorMode = "plain",
) -> str:
    """Render the clear pre-v2/no-events human fallback with current status."""

    lines = [
        render_metadata(f"no events recorded for run {_clip(run_id, 120)}", mode=mode),
        render_status(status, mode=mode, prefix="status"),
    ]
    if report_path:
        lines.append(render_metadata(f"report_path: {_clip(report_path, 240)}", mode=mode))
    if status == "paused":
        if approval_id:
            lines.append(render_metadata(f"approval_id: {_clip(approval_id, 120)}", mode=mode))
        lines.append(render_metadata("run is paused; approve or resume it to continue", mode=mode))
    return "\n".join(lines)


def render_final_status(
    status: str,
    *,
    report_path: Any = None,
    approval_id: Any = None,
    mode: ColorMode = "plain",
) -> str:
    """Render final status/report/approval lines after a watched stream."""

    lines = [render_status(status, mode=mode, prefix="status")]
    if report_path:
        lines.append(render_metadata(f"report_path: {_clip(report_path, 240)}", mode=mode))
    if status == "paused":
        if approval_id:
            lines.append(render_metadata(f"approval_id: {_clip(approval_id, 120)}", mode=mode))
        lines.append(render_metadata("run is paused; approve or resume it to continue", mode=mode))
    return "\n".join(lines)


def watch_exit_code(status: str, detail: str | None = None) -> int:
    """Map a watched terminal/paused status to the CLI exit code."""

    normalized = str(status or "").strip().lower()
    detail_text = (detail or "").lower()
    if normalized == "aborted" and ("deadline" in detail_text or "timeout" in detail_text):
        return 4
    if normalized in {"failed", "partial"}:
        return 3
    if normalized in {"completed", "paused", "cancelled", "aborted", ""}:
        return 0
    return 1


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


async def _call_sleep(sleep_fn: Callable[[float], Any], delay: float) -> None:
    result = sleep_fn(delay)
    if inspect.isawaitable(result):
        await result


def _accepts_keyword(callable_obj: Any, name: str) -> bool:
    try:
        parameters = inspect.signature(callable_obj).parameters
    except (TypeError, ValueError):
        return True
    if name in parameters:
        return True
    return any(parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters.values())


def _non_retryable(exc: BaseException) -> bool:
    return getattr(exc, "code", None) in _NON_RETRYABLE_CODES


async def _watch_stream(
    source: Any,
    run_id: str,
    *,
    after: int,
    poll_interval: float,
    sleep_fn: Callable[[float], Any],
) -> AsyncIterator[Any]:
    method = source.watch_events
    kwargs: dict[str, Any] = {}
    if _accepts_keyword(method, "after"):
        kwargs["after"] = after
    if _accepts_keyword(method, "poll_interval"):
        kwargs["poll_interval"] = poll_interval
    if _accepts_keyword(method, "sleep"):
        kwargs["sleep"] = sleep_fn
    result = method(run_id, **kwargs)
    if inspect.isawaitable(result):
        result = await result
    if result is None:
        return
    if hasattr(result, "__aiter__"):
        try:
            async for item in result:
                yield item
        finally:
            close = getattr(result, "aclose", None)
            if callable(close):
                await close()
        return
    if isinstance(result, (str, bytes, bytearray)):
        raise TypeError("watch_events must return an async iterator of event envelopes")
    for item in result:
        yield item


async def _fetch_poll_events(source: Any, run_id: str, after: int) -> list[Any]:
    method = getattr(source, "run_events", None)
    if callable(method):
        if _accepts_keyword(method, "after"):
            result = method(run_id, after=after)
        else:
            result = method(run_id)
    elif callable(source):
        if _accepts_keyword(source, "after"):
            result = source(run_id, after=after)
        else:
            result = source(run_id, after)
    else:
        return []
    result = await _maybe_await(result)
    if result is None:
        return []
    if hasattr(result, "__aiter__"):
        return [item async for item in result]
    if isinstance(result, (str, bytes, bytearray)):
        return []
    return list(result)


async def _read_status(
    status_getter: Callable[[], Any] | None,
) -> tuple[str | None, Any]:
    if status_getter is None:
        return None, None
    result = await _maybe_await(status_getter())
    if result is None:
        return None, None
    if isinstance(result, Mapping):
        return result.get("status"), result
    return getattr(result, "status", None), result


async def iter_run_events(
    source: Any = None,
    run_id: str = "",
    *,
    after: int = 0,
    poll_interval: float = DEFAULT_POLL_INTERVAL,
    sleep: Callable[[float], Any] | None = None,
    max_reconnects: int = MAX_RECONNECTS,
    status_getter: Callable[[], Any] | None = None,
    event_source: Any | None = None,
) -> AsyncIterator[Any]:
    """Follow durable events from ``source``/``event_source`` with cursor reconnect.

    Prefers ``watch_events`` when present, otherwise polls ``run_events`` (or a
    callable event source). Transient errors reconnect from the last seen seq
    with bounded exponential backoff; ``run_not_found``/config errors propagate.
    """

    if isinstance(after, bool) or not isinstance(after, int) or after < 0:
        raise ValueError("after must be a non-negative integer")
    if isinstance(poll_interval, bool) or not isinstance(poll_interval, (int, float)):
        raise ValueError("poll_interval must be a positive finite number")  # noqa: TRY004 - public validation
    poll_interval = float(poll_interval)
    if not math.isfinite(poll_interval) or poll_interval <= 0:
        raise ValueError("poll_interval must be a positive finite number")
    if isinstance(max_reconnects, bool) or not isinstance(max_reconnects, int) or max_reconnects < 0:
        raise ValueError("max_reconnects must be a non-negative integer")
    actual = event_source if event_source is not None else source
    if actual is None or not run_id:
        return
    sleep_fn = sleep or asyncio.sleep
    cursor = after

    if callable(getattr(actual, "watch_events", None)):
        attempts = 0
        while True:
            try:
                async for raw in _watch_stream(
                    actual,
                    run_id,
                    after=cursor,
                    poll_interval=poll_interval,
                    sleep_fn=sleep_fn,
                ):
                    seq = _event_seq(raw)
                    if seq is None or seq <= cursor:
                        continue
                    cursor = seq
                    attempts = 0
                    yield raw
                    if str(_envelope_field(raw, "type", "")) in STOP_EVENT_TYPES:
                        return
                return
            except asyncio.CancelledError:
                raise
            except KeyboardInterrupt:
                raise
            except Exception as exc:
                if _non_retryable(exc):
                    raise
                attempts += 1
                if attempts > max_reconnects:
                    raise
                delay = min(poll_interval * (2 ** (attempts - 1)), _MAX_BACKOFF_SECONDS)
                await _call_sleep(sleep_fn, delay)
                continue

    if callable(getattr(actual, "run_events", None)) or callable(actual):
        attempts = 0
        while True:
            try:
                events = await _fetch_poll_events(actual, run_id, cursor)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if _non_retryable(exc):
                    raise
                attempts += 1
                if attempts > max_reconnects:
                    raise
                delay = min(poll_interval * (2 ** (attempts - 1)), _MAX_BACKOFF_SECONDS)
                await _call_sleep(sleep_fn, delay)
                continue
            found = False
            for raw in events:
                seq = _event_seq(raw)
                if seq is None or seq <= cursor:
                    continue
                cursor = seq
                attempts = 0
                found = True
                yield raw
                if str(_envelope_field(raw, "type", "")) in STOP_EVENT_TYPES:
                    return
            if found:
                continue
            if status_getter is None:
                return
            try:
                status_value, _result = await _read_status(status_getter)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if _non_retryable(exc):
                    raise
                attempts += 1
                if attempts > max_reconnects:
                    raise
                delay = min(poll_interval * (2 ** (attempts - 1)), _MAX_BACKOFF_SECONDS)
                await _call_sleep(sleep_fn, delay)
                continue
            if status_value is None:
                return
            attempts = 0
            if str(status_value) in _TERMINAL_STATUSES or str(status_value) == "paused":
                return
            await _call_sleep(sleep_fn, poll_interval)


async def iter_live_run_events(
    source: Any = None,
    run_id: str = "",
    *,
    after: int = 0,
    poll_interval: float = DEFAULT_POLL_INTERVAL,
    sleep: Callable[[float], Any] | None = None,
    keep_going: Callable[[], bool] | None = None,
    event_source: Any | None = None,
    max_reconnects: int = MAX_RECONNECTS,
) -> AsyncIterator[Any]:
    """Live progress follow loop tolerant of pre-row readiness and empty first polls.

    Unlike ``watch`` (which treats an unknown/pre-v2 run as final), sync/REPL
    progress runs against a known in-flight task: ``run_not_found`` before the
    facade creates its run row, and clean empty streams before the first event
    arrives are retried while ``keep_going()`` is true with bounded backoff.
    """

    if isinstance(after, bool) or not isinstance(after, int) or after < 0:
        raise ValueError("after must be a non-negative integer")
    if isinstance(poll_interval, bool) or not isinstance(poll_interval, (int, float)):
        raise ValueError("poll_interval must be a positive finite number")  # noqa: TRY004 - public validation
    poll_interval = float(poll_interval)
    if not math.isfinite(poll_interval) or poll_interval <= 0:
        raise ValueError("poll_interval must be a positive finite number")
    sleep_fn = sleep or asyncio.sleep
    cursor = after
    retries = 0
    while True:
        if keep_going is not None and not keep_going():
            return
        try:
            async for raw in iter_run_events(
                source,
                run_id,
                after=cursor,
                poll_interval=poll_interval,
                sleep=sleep_fn,
                max_reconnects=max_reconnects,
                event_source=event_source,
            ):
                seq = _event_seq(raw)
                if seq is None or seq <= cursor:
                    continue
                cursor = seq
                retries = 0
                yield raw
                if str(_envelope_field(raw, "type", "")) in STOP_EVENT_TYPES:
                    return
        except asyncio.CancelledError:
            raise
        except KeyboardInterrupt:
            raise
        except Exception as exc:
            if keep_going is None or not keep_going():
                raise
            retries += 1
            if _non_retryable(exc) and getattr(exc, "code", None) != "run_not_found":
                raise
            if getattr(exc, "code", None) != "run_not_found" and retries > max_reconnects:
                raise
            delay = min(poll_interval * (2 ** min(max(retries - 1, 0), 5)), _MAX_BACKOFF_SECONDS)
            await _call_sleep(sleep_fn, delay)
            continue
        else:
            if keep_going is None or not keep_going():
                return
            await _call_sleep(sleep_fn, poll_interval)
            continue


def _status_text_of(result: Any) -> str | None:
    if result is None:
        return None
    if isinstance(result, Mapping):
        value = result.get("status")
    else:
        value = getattr(result, "status", None)
    return str(value) if value is not None else None


def _result_field(result: Any, name: str) -> Any:
    if result is None:
        return None
    if isinstance(result, Mapping):
        return result.get(name)
    return getattr(result, name, None)


# ORCHID-MEM: 01a28056-e7db-761c-b93e-9e4ec8761148 — Event follow loop and watch command core: cursor replay, reconnect, JSON-lines, pre-v2 fallback and exit mapping.
async def _history_probe_result(result: Any) -> bool:
    if result is None:
        return False
    if hasattr(result, "__aiter__"):
        try:
            async with asyncio.timeout(0.1):
                item = await anext(result)
        except (StopAsyncIteration, TimeoutError):
            return False
        finally:
            close = getattr(result, "aclose", None)
            if callable(close):
                try:
                    await close()
                except Exception:  # noqa: BLE001, S110 - history probe is best effort
                    pass
        return item is not None
    if isinstance(result, (str, bytes, bytearray)):
        return False
    return bool(list(result))


async def _history_exists(coder: Any, run_id: str, event_source: Any | None) -> bool:
    """Detect prior event history even when only watch_events/callable exists."""

    for source in (event_source, coder):
        if source is None:
            continue
        method = getattr(source, "run_events", None)
        if callable(method):
            try:
                kwargs: dict[str, Any] = {}
                if _accepts_keyword(method, "after"):
                    kwargs["after"] = 0
                if _accepts_keyword(method, "limit"):
                    kwargs["limit"] = 1
                result = method(run_id, **kwargs) if kwargs else method(run_id)
                node = await _maybe_await(result)
                if await _history_probe_result(node):
                    return True
                continue
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001, S110 - history probe is best effort
                pass
        watch = getattr(source, "watch_events", None)
        if callable(watch):
            try:
                kwargs = {}
                if _accepts_keyword(watch, "after"):
                    kwargs["after"] = 0
                node = await _maybe_await(watch(run_id, **kwargs) if kwargs else watch(run_id))
                if await _history_probe_result(node):
                    return True
                continue
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001, S110 - history probe is best effort
                pass
        if event_source is not None and source is event_source and callable(source):
            try:
                if _accepts_keyword(source, "after"):
                    node = await _maybe_await(source(run_id, after=0))
                else:
                    node = await _maybe_await(source(run_id, 0))
                if await _history_probe_result(node):
                    return True
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001, S110 - history probe is best effort
                pass
    return False


async def watch_run(
    coder: Any,
    run_id: str,
    *,
    after: int = 0,
    json_output: bool = False,
    color_mode: ColorMode = "plain",
    emit: Callable[[str], Any] | None = None,
    sleep: Callable[[float], Any] | None = None,
    poll_interval: float = DEFAULT_POLL_INTERVAL,
    max_reconnects: int = MAX_RECONNECTS,
    now: Callable[[], Any] | None = None,
    event_source: Any | None = None,
) -> int:
    """Watch one run and render its events/fallback; return the CLI exit code.

    The run is never aborted or mutated. Human mode renders events plus final
    status/report/approval lines; JSON mode emits event envelopes only, or one
    documented ``run.status`` fallback line when no events exist.
    """

    if isinstance(after, bool) or not isinstance(after, int) or after < 0:
        raise ValueError("after must be a non-negative integer")
    emit_fn = emit or print
    status_method = getattr(coder, "status", None)
    status_getter = (lambda: status_method(run_id)) if callable(status_method) else None
    has_stream = (
        event_source is not None
        or callable(getattr(coder, "watch_events", None))
        or callable(getattr(coder, "run_events", None))
    )
    events_seen = 0
    last_event: Any = None
    cursor = after

    if has_stream:
        try:
            async for envelope in iter_run_events(
                coder,
                run_id,
                after=after,
                poll_interval=poll_interval,
                sleep=sleep,
                max_reconnects=max_reconnects,
                status_getter=status_getter,
                event_source=event_source,
            ):
                seq = _event_seq(envelope)
                if seq is not None and seq > cursor:
                    cursor = seq
                events_seen += 1
                last_event = envelope
                if json_output:
                    emit_fn(event_json_line(envelope))
                else:
                    emit_fn(render_progress_event(envelope, mode=color_mode))
                if str(_envelope_field(envelope, "type", "")) in STOP_EVENT_TYPES:
                    break
        except (KeyboardInterrupt, EOFError):
            return 0

    result: Any = None
    if status_getter is not None:
        try:
            result = await _maybe_await(status_getter())
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if _non_retryable(exc):
                raise
            result = None
    status_text = _status_text_of(result)
    last_payload = _envelope_field(last_event, "payload", {}) if last_event is not None else {}
    if not isinstance(last_payload, Mapping):
        last_payload = {}
    last_type = str(_envelope_field(last_event, "type", "")) if last_event is not None else ""
    if status_text is None and last_type in _EVENT_STATUS:
        status_text = _EVENT_STATUS[last_type]
    if status_text is None and last_payload.get("status"):
        status_text = str(last_payload.get("status"))
    detail = _result_field(result, "detail") or last_payload.get("detail")
    report_path = _result_field(result, "report_path") or last_payload.get("report_path")
    approval_id = _result_field(result, "approval_id") or last_payload.get("approval_id")
    if approval_id is None and (status_text == "paused" or last_type == RUN_PAUSED):
        pending_method = getattr(coder, "pending_approval", None)
        if callable(pending_method):
            try:
                pending = await _maybe_await(pending_method(run_id))
                if pending is not None:
                    approval_id = getattr(pending, "id", None) or getattr(pending, "approval_id", None)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - pause hint remains best-effort
                approval_id = None

    if events_seen == 0:
        final_status = status_text or "unknown"
        if await _history_exists(coder, run_id, event_source):
            if not json_output:
                emit_fn(
                    render_metadata(
                        f"--after {after} is past the latest recorded event; showing final status",
                        mode=color_mode,
                    )
                )
                emit_fn(
                    render_final_status(
                        final_status,
                        report_path=report_path,
                        approval_id=approval_id,
                        mode=color_mode,
                    )
                )
            return watch_exit_code(final_status, str(detail) if detail else None)
        if json_output:
            emit_fn(
                status_fallback_line(
                    run_id,
                    final_status,
                    report_path,
                    timestamp=_timestamp(now),
                )
            )
        else:
            emit_fn(
                render_no_events(
                    run_id,
                    status=final_status,
                    report_path=report_path,
                    approval_id=approval_id,
                    mode=color_mode,
                )
            )
        return watch_exit_code(final_status, str(detail) if detail else None)

    final_status = status_text or "unknown"
    if not json_output:
        emit_fn(
            render_final_status(
                final_status,
                report_path=report_path,
                approval_id=approval_id,
                mode=color_mode,
            )
        )
    return watch_exit_code(final_status, str(detail) if detail else None)
