"""Optional FastAPI router for coding runs, approvals and diffs.

The router is an adapter over an :class:`OrchidCodingAgent` facade. Auth is
injected by the mounting application through ``get_auth``; this module never
imports ``orchid_api`` and never synthesizes a token. Every run read and
decision is tenant-filtered; approval decisions use the facade's store CAS.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import math
import re
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from ..edit.ir import SymbolAnchor, SymbolEdit
from ..facade import CodingFacadeError
from ..run.events import RUN_QUEUED, TERMINAL_EVENT_TYPES
from ..run.pause import CodingApprovalDecision
from ..run.task import CodingTaskSpec
from ..security.redaction import redact_secrets, redact_value

__all__ = [
    "CodingDecisionBody",
    "CodingRunCreate",
    "build_router",
    "format_sse_event",
    "parse_event_cursor",
]

_DEFAULT_DIFF_CAP = 200_000
_DEFAULT_REPORT_CAP = 200_000
_DEFAULT_EVENT_POLL = 0.25
_DEFAULT_EVENT_HEARTBEAT = 15.0
_EVENT_PAGE_SIZE = 200
_SQLITE_MAX_INT = 2**63 - 1
_CURSOR_DIGITS = re.compile(r"[0-9]+")
_TERMINAL_RUN_STATUSES = frozenset({"completed", "partial", "failed", "aborted", "cancelled"})
logger = logging.getLogger(__name__)


# ORCHID-MEM: 01a27fe1-d763-7852-81cc-2dbefba9191c — Run-event SSE helpers and tenant-scoped streaming route with cursor replay, heartbeats and terminal closure.
def parse_event_cursor(value: str | None) -> int | None:
    """Parse a cursor/Last-Event-ID value into a non-negative integer."""

    if value is None:
        return None
    if not isinstance(value, str) or _CURSOR_DIGITS.fullmatch(value) is None:
        raise HTTPException(status_code=422, detail="cursor must be a non-negative integer")
    try:
        cursor = int(value)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="cursor must be a non-negative integer") from exc
    if cursor > _SQLITE_MAX_INT:
        raise HTTPException(status_code=422, detail="cursor is out of range")
    return cursor


def format_sse_event(envelope: Mapping[str, Any]) -> str:
    """Format one event envelope as an SSE frame (id/event/data)."""

    data = json.dumps(
        dict(envelope),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )
    return f"id: {envelope.get('seq')}\nevent: {envelope.get('type')}\ndata: {data}\n\n"


def _event_envelope(event: Any) -> dict[str, Any]:
    if isinstance(event, Mapping):
        payload = event.get("payload", {})
        raw_seq = event.get("seq", 0)
        try:
            seq = int(raw_seq)
        except (TypeError, ValueError):
            seq = 0
        return {
            "run_id": event.get("run_id"),
            "seq": seq,
            "type": event.get("type", event.get("event_type")),
            "timestamp": event.get("timestamp", event.get("created_at")),
            "payload": dict(payload) if isinstance(payload, Mapping) else {},
        }
    payload = getattr(event, "payload", {}) or {}
    if not isinstance(payload, Mapping):
        payload = {}
    return {
        "run_id": getattr(event, "run_id", None),
        "seq": int(getattr(event, "seq", 0)),
        "type": getattr(event, "event_type", getattr(event, "type", None)),
        "timestamp": getattr(event, "created_at", getattr(event, "timestamp", None)),
        "payload": dict(payload),
    }


async def _call_source(source: Callable[..., Any], run_id: str, after_seq: int, limit: int | None) -> tuple[Any, ...]:
    try:
        parameters = [
            parameter
            for parameter in inspect.signature(source).parameters.values()
            if parameter.kind in {parameter.POSITIONAL_ONLY, parameter.POSITIONAL_OR_KEYWORD}
        ]
    except (TypeError, ValueError):
        parameters = []
    if len(parameters) >= 3:
        result = source(run_id, after_seq, limit)
    elif len(parameters) == 2:
        result = source(run_id, after_seq)
    elif len(parameters) == 1:
        result = source(run_id)
    else:
        result = source()
    if inspect.isawaitable(result):
        result = await result
    if result is None:
        return ()
    if isinstance(result, Mapping):
        return (result,)
    return tuple(result)


class CodingRunCreate(BaseModel):
    """The async submission body; it maps directly to a ``CodingTaskSpec``."""

    model_config = ConfigDict(extra="forbid")

    goal: str = Field(min_length=1)
    acceptance: list[str] = Field(default_factory=list)
    target_paths: list[str] = Field(default_factory=list)
    constraints: list[str] = Field(default_factory=list)
    depends_on: list[int] = Field(default_factory=list)


class EditAnchorBody(BaseModel):
    """A validated human-corrected anchor; malformed values are rejected at 422."""

    model_config = ConfigDict(extra="forbid")

    file: str = Field(min_length=1)
    symbol: str = ""
    kind: Literal["module", "type", "function", "method"]
    occurrence: int = Field(default=0, ge=0)
    content_hash: str = ""
    line_start: int | None = Field(default=None, ge=1)
    line_end: int | None = Field(default=None, ge=1)


class EditBody(BaseModel):
    """One corrected edit supplied with an ``edit`` approval."""

    model_config = ConfigDict(extra="forbid")

    anchor: EditAnchorBody
    op: Literal["replace", "insert_before", "insert_after", "delete", "append_module"] = "replace"
    new_text: str = ""
    rationale: str = ""


class CodingDecisionBody(BaseModel):
    """One human approval decision; the store CAS remains the only decider."""

    model_config = ConfigDict(extra="forbid")

    decision: Literal["approve", "reject", "edit"]
    feedback: str = ""
    remember: bool = False
    edits: list[EditBody] = Field(default_factory=list)


# ORCHID-MEM: 01a2752a-cd8b-7df5-b575-72cceafaa079 — Optional coding HTTP router: injected auth, tenant-filtered reads, capped diffs and store-CAS approvals.
def build_router(config: Any, get_auth: Callable[..., Any]) -> APIRouter:
    """Build the ``/coding`` router around a configured coding facade."""

    facade = _LazyFacade(config)
    router = APIRouter(prefix="/coding", tags=["coding"])
    owners: dict[str, str] = {}
    queued: dict[str, dict[str, str]] = {}
    queued_marker = object()

    async def auth_dependency(request: Request) -> Any:
        auth = await _call_auth(get_auth, request)
        if auth is None:
            raise HTTPException(status_code=401, detail="authentication required")
        return auth

    def tenant_of(auth: Any) -> str:
        if isinstance(auth, Mapping):
            value = auth.get("tenant_key")
        else:
            value = getattr(auth, "tenant_key", None)
        if not isinstance(value, str) or not value.strip():
            raise HTTPException(status_code=401, detail="authentication tenant missing")
        return value

    def owner_of(run_id: str) -> str | None:
        if run_id in owners:
            return owners[run_id]
        mapping = getattr(config, "run_tenants", None)
        if isinstance(mapping, Mapping) and run_id in mapping:
            return str(mapping[run_id])
        resolver = getattr(config, "tenant_of_run", None)
        if callable(resolver):
            value = resolver(run_id)
            if value:
                return str(value)
        configured = getattr(config, "tenant_key", None)
        return str(configured) if configured else None

    async def open_store() -> Any:
        store = getattr(facade, "store", None)
        if store is not None:
            opener = getattr(store, "open", None)
            if callable(opener):
                await opener()
        return store

    async def ensure_run(run_id: str, auth: Any) -> Any:
        store = await open_store()
        if store is not None:
            run = await store.get_run(run_id)
        else:
            run = None
            try:
                await facade.status(run_id)
                run = True
            except CodingFacadeError as exc:
                if exc.code == "facade_closed":
                    raise HTTPException(status_code=503, detail=str(exc)) from exc
                run = None
            except Exception:  # noqa: BLE001 - a storeless status read falling through may be queued
                run = None
        if run is None:
            pending = queued.get(run_id)
            if pending is not None and pending.get("tenant") == tenant_of(auth):
                return queued_marker
            raise HTTPException(status_code=404, detail="coding run not found")
        queued.pop(run_id, None)
        durable_owner = getattr(run, "tenant_key", None) if not isinstance(run, bool) else None
        if (durable_owner or owner_of(run_id)) != tenant_of(auth):
            raise HTTPException(status_code=404, detail="coding run not found")
        return run

    async def ensure_durable_run(run_id: str, auth: Any) -> Any:
        run = await ensure_run(run_id, auth)
        if run is queued_marker:
            raise HTTPException(status_code=404, detail="coding run not found")
        return run

    def nested_value(container: Any, name: str) -> Any:
        if isinstance(container, Mapping):
            return container.get(name)
        return getattr(container, name, None)

    def config_value(*names: str) -> Any:
        for name in names:
            if isinstance(config, Mapping):
                if name in config and config[name] is not None:
                    return config[name]
            else:
                value = getattr(config, name, None)
                if value is not None:
                    return value
        return None

    async def assert_facade_open(run_id: str) -> None:
        try:
            closed = getattr(facade, "_closed", False)
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"coding facade is not available: {exc}") from exc
        if closed:
            raise HTTPException(status_code=503, detail="the coding facade is closed")
        status = getattr(facade, "status", None)
        if callable(status):
            try:
                result = status(run_id)
                if inspect.isawaitable(result):
                    await result
            except HTTPException:
                raise
            except CodingFacadeError as exc:
                if exc.code == "facade_closed":
                    raise HTTPException(status_code=503, detail=str(exc)) from exc
            except Exception:  # noqa: BLE001, S110 - run_not_found from a queued/missing run is handled later
                pass

    raw_heartbeat = config_value("heartbeat_seconds", "events_heartbeat_seconds", "sse_heartbeat_seconds")
    if raw_heartbeat is None:
        events_config = config_value("events")
        if events_config is not None:
            raw_heartbeat = nested_value(events_config, "heartbeat_seconds")
    if raw_heartbeat is None:
        try:
            facade_config = getattr(facade, "config", None)
        except Exception:  # noqa: BLE001 - lazy facade configuration is optional for heartbeat defaults
            facade_config = None
        events_config = nested_value(facade_config, "events") if facade_config is not None else None
        raw_heartbeat = nested_value(events_config, "heartbeat_seconds") if events_config is not None else None
    try:
        heartbeat_seconds = float(raw_heartbeat) if raw_heartbeat is not None else _DEFAULT_EVENT_HEARTBEAT
    except (TypeError, ValueError):
        heartbeat_seconds = _DEFAULT_EVENT_HEARTBEAT
    if not math.isfinite(heartbeat_seconds) or heartbeat_seconds <= 0:
        heartbeat_seconds = _DEFAULT_EVENT_HEARTBEAT
    raw_poll = config_value("poll_interval", "event_poll_interval", "sse_poll_interval")
    try:
        poll_interval = float(raw_poll) if raw_poll is not None else _DEFAULT_EVENT_POLL
    except (TypeError, ValueError):
        poll_interval = _DEFAULT_EVENT_POLL
    if not math.isfinite(poll_interval) or poll_interval <= 0:
        poll_interval = _DEFAULT_EVENT_POLL
    sleep_source = config_value("sleep", "event_sleep", "sleeper")
    clock_source = config_value("clock", "event_clock", "time_source")
    configured_source = config_value("event_source", "run_event_source")

    def now_seconds() -> float:
        if clock_source is None:
            return time.monotonic()
        try:
            if hasattr(clock_source, "now") and callable(clock_source.now):
                value = clock_source.now()
            elif callable(clock_source):
                value = clock_source()
            else:
                value = clock_source
        except Exception:  # noqa: BLE001 - a broken test clock falls back to monotonic time
            return time.monotonic()
        if isinstance(value, datetime):
            return value.timestamp()
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
        return time.monotonic()

    async def await_sleep(delay: float) -> None:
        if callable(sleep_source):
            try:
                result = sleep_source(delay)
            except Exception:  # noqa: BLE001 - a failing injected sleeper must not break streaming
                return
            if inspect.isawaitable(result):
                await result
            return
        await asyncio.sleep(delay)

    async def fetch_events(run_id: str, after_seq: int, limit: int | None) -> list[dict[str, Any]]:
        if configured_source is not None:
            try:
                if hasattr(configured_source, "list_run_events"):
                    result = configured_source.list_run_events(run_id, after_seq=after_seq, limit=limit)
                elif hasattr(configured_source, "run_events"):
                    result = configured_source.run_events(run_id, after=after_seq, limit=limit)
                elif callable(configured_source):
                    result = await _call_source(configured_source, run_id, after_seq, limit)
                else:
                    result = ()
                if inspect.isawaitable(result):
                    result = await result
                return [_event_envelope(item) for item in (result or [])]
            except HTTPException:
                raise
            except CodingFacadeError as exc:
                if exc.code == "facade_closed":
                    raise HTTPException(status_code=503, detail=str(exc)) from exc
                raise
            except Exception as exc:
                logger.warning("coding event source failed: %s", redact_value(f"{type(exc).__name__}: {exc}"))
                raise HTTPException(status_code=503, detail="coding event source unavailable") from exc
        facade_events = getattr(facade, "run_events", None)
        if callable(facade_events):
            try:
                result = facade_events(run_id, after=after_seq, limit=limit)
                if inspect.isawaitable(result):
                    result = await result
                return [_event_envelope(item) for item in (result or [])]
            except HTTPException:
                raise
            except CodingFacadeError as exc:
                if exc.code == "facade_closed":
                    raise HTTPException(status_code=503, detail=str(exc)) from exc
                raise
            except Exception as exc:
                raise HTTPException(status_code=503, detail="coding event facade unavailable") from exc
        try:
            store = await open_store()
            if store is None:
                return []
            lister = getattr(store, "list_run_events", None)
            if not callable(lister):
                return []
            result = lister(run_id, after_seq=after_seq, limit=limit)
            if inspect.isawaitable(result):
                result = await result
            return [_event_envelope(item) for item in (result or [])]
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=503, detail="coding event store unavailable") from exc

    async def fetch_bounds(run_id: str) -> tuple[int, int, int] | None:
        for candidate in (configured_source, facade):
            if candidate is None:
                continue
            method = getattr(candidate, "run_event_bounds", None)
            if callable(method):
                try:
                    result = method(run_id)
                    if inspect.isawaitable(result):
                        result = await result
                    if isinstance(result, Sequence) and not isinstance(result, (str, bytes)) and len(result) == 3:
                        return int(result[0]), int(result[1]), int(result[2])
                except HTTPException:
                    raise
                except Exception:  # noqa: BLE001, S112 - try the store/fallback source next
                    continue
        store = await open_store()
        if store is None:
            return None
        method = getattr(store, "run_event_bounds", None)
        if not callable(method):
            return None
        result = method(run_id)
        if inspect.isawaitable(result):
            result = await result
        if isinstance(result, Sequence) and not isinstance(result, (str, bytes)) and len(result) == 3:
            return int(result[0]), int(result[1]), int(result[2])
        return None

    async def current_run(run_id: str) -> Any:
        try:
            store = await open_store()
            if store is not None:
                getter = getattr(store, "get_run", None)
                if callable(getter):
                    result = getter(run_id)
                    if inspect.isawaitable(result):
                        result = await result
                    if result is not None:
                        return result
            status = getattr(facade, "status", None)
            if callable(status):
                result = status(run_id)
                if inspect.isawaitable(result):
                    result = await result
                return result
        except Exception:  # noqa: BLE001 - mid-stream status checks are best effort
            return None
        return None

    def queued_envelope(run_id: str, entry: Mapping[str, Any] | None) -> dict[str, Any]:
        accepted = entry.get("accepted_at") if isinstance(entry, Mapping) else None
        timestamp = accepted if isinstance(accepted, str) and accepted else datetime.now(UTC).isoformat()
        return {
            "run_id": run_id,
            "seq": 1,
            "type": RUN_QUEUED,
            "timestamp": timestamp,
            "payload": {"status": "queued"},
        }

    @router.get("/runs/{run_id}/events")
    async def stream_run_events(
        run_id: str,
        request: Request,
        after: str | None = Query(default=None),
        auth: Any = Depends(auth_dependency),  # noqa: B008
    ) -> StreamingResponse:
        tenant_of(auth)
        await assert_facade_open(run_id)
        header_cursor = request.headers.get("Last-Event-ID")
        if header_cursor is not None:
            cursor = parse_event_cursor(header_cursor)
        else:
            parsed_query = parse_event_cursor(after)
            cursor = parsed_query if parsed_query is not None else 0
        try:
            ensured = await ensure_run(run_id, auth)
        except HTTPException:
            raise
        except CodingFacadeError as exc:
            if exc.code == "facade_closed":
                raise HTTPException(status_code=503, detail=str(exc)) from exc
            if exc.code == "run_not_found":
                raise HTTPException(status_code=404, detail="coding run not found") from exc
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            if "store is not open" in str(exc).lower() or "closed" in str(exc).lower():
                raise HTTPException(status_code=503, detail="the coding facade is closed") from exc
            raise
        queued_mode = ensured is queued_marker
        queued_entry = queued.get(run_id, {}) if queued_mode else {}
        try:
            bounds = await fetch_bounds(run_id)
        except HTTPException:
            raise
        except CodingFacadeError as exc:
            if exc.code == "facade_closed":
                raise HTTPException(status_code=503, detail=str(exc)) from exc
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if bounds is not None:
            min_seq, max_seq, count = bounds
            if count > 0 and min_seq > 1 and cursor < min_seq - 1:
                raise HTTPException(
                    status_code=410,
                    detail={
                        "code": "cursor_expired",
                        "cursor": cursor,
                        "min_seq": min_seq,
                        "max_seq": max_seq,
                    },
                )
        try:
            initial_events = await fetch_events(run_id, cursor, _EVENT_PAGE_SIZE)
        except HTTPException:
            raise
        except CodingFacadeError as exc:
            if exc.code == "facade_closed":
                raise HTTPException(status_code=503, detail=str(exc)) from exc
            if exc.code == "run_not_found" and queued_mode:
                initial_events = []
            elif exc.code == "run_not_found":
                raise HTTPException(status_code=404, detail="coding run not found") from exc
            else:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not queued_mode and configured_source is None:
            no_history = bounds is not None and bounds[2] == 0
            if bounds is None and not initial_events:
                try:
                    history = await fetch_events(run_id, 0, 1)
                except (HTTPException, CodingFacadeError):
                    history = []
                no_history = not history
            if no_history:
                return StreamingResponse(iter(()), media_type="text/event-stream")

        async def event_stream():
            current_cursor = cursor
            synthetic_queued_sent = False
            last_heartbeat = now_seconds()
            events = initial_events
            first_loop = True
            while True:
                if not first_loop:
                    try:
                        events = await fetch_events(run_id, current_cursor, _EVENT_PAGE_SIZE)
                    except HTTPException:
                        return
                    except CodingFacadeError as exc:
                        if exc.code == "run_not_found" and queued_mode:
                            events = []
                        else:
                            return
                first_loop = False
                if queued_mode and not synthetic_queued_sent and current_cursor == 0 and not events:
                    yield format_sse_event(queued_envelope(run_id, queued_entry))
                    synthetic_queued_sent = True
                terminal_seen = False
                new_event_seen = False
                for envelope in events:
                    raw_seq = envelope.get("seq")
                    try:
                        seq = int(raw_seq)
                    except (TypeError, ValueError):
                        continue
                    if seq <= current_cursor:
                        continue
                    if synthetic_queued_sent and current_cursor == 0 and envelope.get("type") == RUN_QUEUED:
                        current_cursor = seq
                        continue
                    current_cursor = seq
                    new_event_seen = True
                    yield format_sse_event(envelope)
                    if envelope.get("type") in TERMINAL_EVENT_TYPES:
                        terminal_seen = True
                        break
                if terminal_seen:
                    return
                if len(events) >= _EVENT_PAGE_SIZE and new_event_seen:
                    continue
                run_state = await current_run(run_id)
                if run_state is not None:
                    status = getattr(run_state, "status", None)
                    if status in _TERMINAL_RUN_STATUSES and (configured_source is None or not new_event_seen):
                        return
                elif not queued_mode and not new_event_seen:
                    return
                now = now_seconds()
                if heartbeat_seconds > 0 and now - last_heartbeat >= heartbeat_seconds:
                    yield ": keepalive\n\n"
                    last_heartbeat = now
                delay = poll_interval
                if heartbeat_seconds > 0:
                    remaining = heartbeat_seconds - (now_seconds() - last_heartbeat)
                    delay = 0.0 if remaining <= 0 else min(delay, remaining)
                await await_sleep(delay)

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @router.post("/runs", status_code=202)
    async def submit_run(body: CodingRunCreate, auth: Any = Depends(auth_dependency)) -> JSONResponse:  # noqa: B008
        _ = tenant_of(auth)
        try:
            spec = CodingTaskSpec(
                goal=body.goal,
                acceptance=tuple(body.acceptance),
                target_paths=tuple(body.target_paths),
                constraints=tuple(body.constraints),
                depends_on=tuple(body.depends_on),
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        try:
            run_id = await facade.submit(spec, tenant_key=tenant_of(auth))
        except CodingFacadeError as exc:
            if exc.code in {"async_unavailable", "facade_closed"}:
                raise HTTPException(status_code=503, detail=str(exc)) from exc
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        owners[run_id] = tenant_of(auth)
        queued[run_id] = {
            "tenant": tenant_of(auth),
            "goal": body.goal,
            "accepted_at": datetime.now(UTC).isoformat(),
        }
        return JSONResponse(
            status_code=202,
            content={"run_id": run_id, "status": "queued"},
            headers={"Location": f"/coding/runs/{run_id}"},
        )

    @router.get("/runs")
    async def list_runs(
        auth: Any = Depends(auth_dependency),  # noqa: B008
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        tenant = tenant_of(auth)
        store = await open_store()
        rows = await store.list_runs(limit=None) if store is not None else []
        known = {run.id for run in rows}
        queued_rows = []
        for run_id, entry in list(queued.items()):
            if run_id in known:
                queued.pop(run_id, None)
                continue
            if entry.get("tenant") == tenant:
                accepted = entry.get("accepted_at") or ""
                queued_rows.append(
                    {
                        "id": run_id,
                        "goal": entry.get("goal"),
                        "status": "queued",
                        "workspace_path": "",
                        "branch": None,
                        "created_at": accepted,
                        "updated_at": accepted,
                    }
                )
        durable = (
            [_run_row(run) for run in rows if (getattr(run, "tenant_key", None) or owner_of(run.id)) == tenant]
            if store is not None
            else []
        )
        visible = queued_rows + durable
        visible.sort(key=lambda row: _timestamp_key(row.get("created_at")), reverse=True)
        return {"runs": visible[offset : offset + limit], "limit": limit, "offset": offset}

    @router.get("/runs/{run_id}")
    async def get_run(run_id: str, auth: Any = Depends(auth_dependency)) -> dict[str, Any]:  # noqa: B008
        ensured = await ensure_run(run_id, auth)
        if ensured is queued_marker:
            entry = queued.get(run_id) or {}
            return {
                "id": run_id,
                "run_id": run_id,
                "goal": entry.get("goal"),
                "status": "queued",
                "pending_approval": None,
            }
        store = await open_store()
        try:
            status = await facade.status(run_id)
        except CodingFacadeError as exc:
            if exc.code == "facade_closed":
                raise HTTPException(status_code=503, detail=str(exc)) from exc
            if exc.code in {"run_not_found", "approval_not_found"}:
                raise HTTPException(status_code=404, detail="coding run not found") from exc
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        pending = None
        try:
            request = await facade.pending_approval(run_id)
        except CodingFacadeError:
            request = None
        if request is not None:
            stored = await store.get_pending_approval(run_id) if store is not None else None
            pending = {
                "approval_id": stored.id if stored is not None else getattr(request, "approval_id", None),
                "kind": getattr(request, "kind", None),
                "summary": getattr(request, "summary", None),
                "risk": getattr(request, "risk", None),
                "task_id": getattr(request, "task_id", None),
            }
        payload = _status_payload(status)
        payload["pending_approval"] = pending
        return payload

    @router.get("/runs/{run_id}/diff")
    async def get_diff(run_id: str, auth: Any = Depends(auth_dependency)) -> PlainTextResponse:  # noqa: B008
        await ensure_durable_run(run_id, auth)
        try:
            status = await facade.status(run_id)
        except CodingFacadeError as exc:
            if exc.code == "facade_closed":
                raise HTTPException(status_code=503, detail=str(exc)) from exc
            if exc.code == "run_not_found":
                raise HTTPException(status_code=404, detail="coding run not found") from exc
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        diff = _status_field(status, "diff") or ""
        cap = getattr(config, "max_diff_chars", _DEFAULT_DIFF_CAP)
        if isinstance(cap, bool) or not isinstance(cap, int) or cap < 1:
            cap = _DEFAULT_DIFF_CAP
        return PlainTextResponse(str(diff)[:cap], media_type="text/plain")

    @router.get("/runs/{run_id}/report")
    async def get_report(
        run_id: str,
        auth: Any = Depends(auth_dependency),  # noqa: B008
        response_format: str = Query(default="json", alias="format"),
    ) -> Any:
        await ensure_durable_run(run_id, auth)
        chosen = response_format.strip().lower()
        if chosen not in {"json", "md"}:
            raise HTTPException(status_code=422, detail="format must be 'json' or 'md'")
        try:
            report = await facade.report(run_id)
        except CodingFacadeError as exc:
            if exc.code == "facade_closed":
                raise HTTPException(status_code=503, detail=str(exc)) from exc
            if exc.code in {"run_not_found", "approval_not_found"}:
                raise HTTPException(status_code=404, detail="coding run not found") from exc
            if exc.code in {"report_signing_key_missing", "report_signing_key_invalid"}:
                raise HTTPException(status_code=503, detail="report signing key is unavailable") from exc
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            code = getattr(exc, "code", None)
            if code == "facade_closed":
                raise HTTPException(status_code=503, detail=str(exc)) from exc
            if code == "run_not_found":
                raise HTTPException(status_code=404, detail="coding run not found") from exc
            raise HTTPException(status_code=500, detail=f"report generation failed: {exc}") from exc
        if chosen == "md":
            raw_cap = config_value("max_report_chars", "report_max_chars")
            cap = (
                raw_cap
                if isinstance(raw_cap, int) and not isinstance(raw_cap, bool) and raw_cap > 0
                else _DEFAULT_REPORT_CAP
            )
            text = redact_secrets(str(report.markdown))[0][:cap]
            return PlainTextResponse(text, media_type="text/markdown")
        raw_summary = getattr(report, "summary", None)
        payload = dict(raw_summary) if isinstance(raw_summary, Mapping) else json.loads(report.to_json())
        return redact_value(payload)

    @router.post("/runs/{run_id}/approve")
    async def decide_run(
        run_id: str,
        body: CodingDecisionBody,
        auth: Any = Depends(auth_dependency),  # noqa: B008
    ) -> dict[str, Any]:
        await ensure_durable_run(run_id, auth)
        store = await open_store()
        pending = await store.get_pending_approval(run_id) if store is not None else None
        if pending is None and store is not None:
            approvals = await store.list_approvals(run_id)
            decided = [item for item in approvals if item.decided_at is not None]
            latest = decided[-1] if decided else None
            if latest is not None:
                if latest.decision == body.decision:
                    return {"status": "already_decided", "decision": latest.decision, "approval_id": latest.id}
                raise HTTPException(status_code=409, detail="approval conflict")
            raise HTTPException(status_code=404, detail="approval not found")
        try:
            edits = _decision_edits(body)
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        decision = CodingApprovalDecision(
            decision=body.decision,
            feedback=body.feedback,
            edits=edits,
            remember=body.remember,
        )
        try:
            result = await facade.resume(run_id, decision)
        except CodingFacadeError as exc:
            if exc.code == "facade_closed":
                raise HTTPException(status_code=503, detail=str(exc)) from exc
            if exc.code == "approval_conflict":
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            if exc.code in {"run_not_found", "approval_not_found"}:
                raise HTTPException(status_code=404, detail="approval not found") from exc
            if exc.code in {"approval_invalid", "config_invalid"}:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "status": "decided",
            "decision": body.decision,
            "approval_id": getattr(pending, "id", None),
            "run": _status_payload(result) if result is not None else None,
        }

    @router.post("/runs/{run_id}/abort", status_code=202)
    async def abort_run(run_id: str, auth: Any = Depends(auth_dependency)) -> dict[str, Any]:  # noqa: B008
        await ensure_durable_run(run_id, auth)
        try:
            await facade.abort(run_id)
        except CodingFacadeError as exc:
            if exc.code == "facade_closed":
                raise HTTPException(status_code=503, detail=str(exc)) from exc
            if exc.code == "run_not_found":
                raise HTTPException(status_code=404, detail="coding run not found") from exc
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"status": "abort_requested", "run_id": run_id}

    return router


def _decision_edits(body: CodingDecisionBody) -> tuple[SymbolEdit, ...]:
    if body.decision != "edit":
        if body.edits:
            raise ValueError("corrected edits are only valid for an edit decision")
        return ()
    if not body.edits:
        raise ValueError("an edit decision needs at least one corrected edit")
    return tuple(
        SymbolEdit(
            anchor=SymbolAnchor(
                file=item.anchor.file,
                symbol=item.anchor.symbol,
                kind=item.anchor.kind,
                occurrence=item.anchor.occurrence,
                content_hash=item.anchor.content_hash,
                line_start=item.anchor.line_start,
                line_end=item.anchor.line_end,
            ),
            op=item.op,
            new_text=item.new_text,
            rationale=item.rationale,
        )
        for item in body.edits
    )


class _LazyFacade:
    """Resolve the facade on first use so discovery can mount the router."""

    def __init__(self, config: Any) -> None:
        self._config = config
        self._resolved: Any | None = None

    def _resolve(self) -> Any:
        if self._resolved is None:
            try:
                self._resolved = _resolve_facade(self._config)
            except Exception as exc:
                raise HTTPException(status_code=503, detail=f"coding facade is not configured: {exc}") from exc
        return self._resolved

    def __getattr__(self, name: str) -> Any:
        return getattr(self._resolve(), name)


class _LocalSignalEmitter:
    """Run async submissions in-process when no host signal emitter is injected."""

    def __init__(self) -> None:
        self._facade: Any | None = None
        self._tasks: set[asyncio.Task[Any]] = set()
        self._closed = False

    def attach(self, facade: Any) -> None:
        self._facade = facade

    async def aclose(self) -> None:
        """Cancel and await background runs so shutdown cannot use a closed store."""

        self._closed = True
        current = asyncio.current_task()
        tasks = [task for task in self._tasks if task is not current]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for task in tasks:
            self._tasks.discard(task)

    async def emit(self, envelope: Any) -> Any:
        facade = self._facade
        if facade is None:
            raise RuntimeError("the coding facade is not configured")
        if self._closed:
            raise RuntimeError("the coding local dispatcher is closed")
        signal_type = getattr(envelope, "type", None)
        if signal_type not in {None, "coding.task.requested"}:
            logger.warning("coding local dispatcher ignored unsupported signal type %r", signal_type)
            return envelope
        payload = dict(getattr(envelope, "payload", {}) or {})
        run_id = payload.get("run_id")

        async def run() -> None:
            try:
                await facade.start(payload)
            except asyncio.CancelledError:
                recorder = getattr(facade, "record_submission_failure", None)
                if callable(recorder):
                    try:
                        await asyncio.shield(
                            recorder(
                                run_id,
                                payload,
                                "coding background run was cancelled before the run row was created",
                            )
                        )
                    except Exception as record_exc:  # noqa: BLE001 - shutdown must still re-raise cancellation
                        logger.error(
                            "coding background run %s cancellation could not be persisted: %s",
                            run_id,
                            redact_value(f"{type(record_exc).__name__}: {record_exc}"),
                        )
                raise
            except Exception as exc:  # noqa: BLE001 - background boundary logs and persists every failure
                detail = redact_value(f"{type(exc).__name__}: {exc}")
                logger.error("coding background run %s failed before completion: %s", run_id, detail)
                recorder = getattr(facade, "record_submission_failure", None)
                if callable(recorder):
                    try:
                        await recorder(run_id, payload, detail)
                    except Exception as record_exc:  # noqa: BLE001 - persistence failure must not hide the original failure
                        logger.error(
                            "coding background run %s failure could not be persisted: %s",
                            run_id,
                            redact_value(f"{type(record_exc).__name__}: {record_exc}"),
                        )

        task = asyncio.create_task(run())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return envelope


def _facade_from_path(path: Any, signal_emitter: Any | None) -> Any:
    from ..facade import OrchidCodingAgent

    if signal_emitter is not None:
        return OrchidCodingAgent.from_config_path(path, signal_emitter=signal_emitter)
    emitter = _LocalSignalEmitter()
    facade = OrchidCodingAgent.from_config_path(path, signal_emitter=emitter)
    emitter.attach(facade)
    return facade


def _configured_emitter(config: Any) -> Any | None:
    if isinstance(config, Mapping):
        return config.get("signal_emitter")
    return getattr(config, "signal_emitter", None)


def _resolve_facade(config: Any) -> Any:
    emitter = _configured_emitter(config)
    if isinstance(config, (str, bytes)) or hasattr(config, "__fspath__"):
        return _facade_from_path(config, emitter)
    if hasattr(config, "submit") and hasattr(config, "status"):
        return config
    factory = getattr(config, "facade_factory", None)
    if not callable(factory) and isinstance(config, Mapping):
        factory = config.get("facade_factory")
    if callable(factory):
        facade = factory()
        if facade is not None and hasattr(facade, "submit"):
            return facade
    coding = getattr(config, "coding", None)
    if isinstance(coding, (str, bytes)) or hasattr(coding, "__fspath__"):
        return _facade_from_path(coding, emitter)
    if coding is not None and hasattr(coding, "submit"):
        return coding
    for name in ("facade", "agent", "coding_agent"):
        candidate = getattr(config, name, None)
        if candidate is not None and hasattr(candidate, "submit"):
            return candidate
    if isinstance(config, Mapping):
        coding = config.get("coding")
        if isinstance(coding, (str, bytes)) or hasattr(coding, "__fspath__"):
            return _facade_from_path(coding, emitter)
        if coding is not None and hasattr(coding, "submit"):
            return coding
        for name in ("facade", "agent", "coding_agent"):
            candidate = config.get(name)
            if candidate is not None and hasattr(candidate, "submit"):
                return candidate
    raise TypeError("config must expose the coding facade through facade/agent or itself be one")


async def _call_auth(get_auth: Callable[..., Any], request: Request) -> Any:
    try:
        parameters = [
            parameter
            for parameter in inspect.signature(get_auth).parameters.values()
            if parameter.kind in {parameter.POSITIONAL_ONLY, parameter.POSITIONAL_OR_KEYWORD}
        ]
    except (TypeError, ValueError):
        parameters = []
    result = get_auth(request) if parameters else get_auth()
    if inspect.isawaitable(result):
        return await result
    return result


def _timestamp_key(value: Any) -> datetime:
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return datetime.min.replace(tzinfo=UTC)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)
    return datetime.min.replace(tzinfo=UTC)


def _run_row(run: Any) -> dict[str, Any]:
    return {
        "id": run.id,
        "goal": run.goal,
        "status": run.status,
        "workspace_path": run.workspace_path,
        "branch": run.branch,
        "created_at": run.created_at,
        "updated_at": run.updated_at,
    }


def _status_field(status: Any, name: str, default: Any = None) -> Any:
    if isinstance(status, Mapping):
        return status.get(name, default)
    return getattr(status, name, default)


def _status_payload(status: Any) -> dict[str, Any]:
    if isinstance(status, Mapping):
        return dict(status)
    tasks = []
    for task in getattr(status, "tasks", ()) or ():
        if isinstance(task, Mapping):
            tasks.append(dict(task))
        else:
            tasks.append(
                {
                    "id": getattr(task, "id", None),
                    "goal": getattr(task, "goal", None),
                    "status": getattr(task, "status", None),
                    "attempts": getattr(task, "attempts", None),
                    "verifier_verdict": getattr(task, "verifier_verdict", None),
                }
            )
    return {
        "run_id": getattr(status, "run_id", None),
        "status": getattr(status, "status", None),
        "branch": getattr(status, "branch", None),
        "base_sha": getattr(status, "base_sha", None),
        "head_sha": getattr(status, "head_sha", None),
        "tasks": tasks,
        "usage": dict(getattr(status, "usage", {}) or {}),
        "approvals": list(getattr(status, "approvals", ()) or ()),
        "detail": getattr(status, "detail", None),
        "approval_id": getattr(status, "approval_id", None),
    }
