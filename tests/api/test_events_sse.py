"""Tenant-scoped SSE event endpoint and facade event read/watch API."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from orchid_coding.api import build_router
from orchid_coding.config.schema import CodingConfig, EventsConfig, RoleConfig, RolesConfig
from orchid_coding.facade import CodingFacadeError, OrchidCodingAgent
from orchid_coding.run.events import (
    RUN_COMPLETED,
    RUN_QUEUED,
    RUN_STARTED,
)
from orchid_coding.store import CodingRun, OrchidSQLiteCodingStore
from orchid_coding.store.redacting import RedactingCodingStore
from tests.run.test_orchestrator import FakeClock as OrchestratorClock
from tests.run.test_orchestrator import _roles

NOW = "2026-12-16T10:00:00+00:00"
SECRET = "sk-" + "a" * 24


class RouterFacade:
    """Small router facade around a real SQLite store."""

    def __init__(self, store: Any, *, closed: bool = False, submit_id: str = "run-new") -> None:
        self.store = store
        self._closed = closed
        self.submit_id = submit_id
        self.submitted: list[tuple[Any, str | None]] = []

    async def submit(self, spec: Any, *, tenant_key: str | None = None) -> str:
        self.submitted.append((spec, tenant_key))
        return self.submit_id

    async def status(self, run_id: str) -> Any:
        run = await self.store.get_run(run_id)
        if run is None:
            raise CodingFacadeError("run_not_found", f"coding run {run_id!r} was not found")
        return SimpleNamespace(
            run_id=run.id,
            status=run.status,
            branch=run.branch,
            base_sha=run.base_sha,
            head_sha=run.head_sha,
            tasks=(),
            usage={},
            approvals=(),
            detail=None,
            approval_id=None,
        )


class FloatClock:
    def __init__(self, value: float = 0.0) -> None:
        self.value = value

    def now(self) -> float:
        return self.value

    def advance(self, delta: float) -> None:
        self.value += delta


class TTYAuth:
    def __init__(self, tenant: str | None = "t1") -> None:
        self.tenant_key = tenant
        self.user_id = "u1"


def _auth(tenant: str = "t1") -> Any:
    return lambda: TTYAuth(tenant)


def _run_row(
    run_id: str = "run-1",
    *,
    tenant: str = "t1",
    status: str = "running",
) -> CodingRun:
    return CodingRun(
        id=run_id,
        goal="Track progress",
        status=status,
        workspace_path="/fake/worktrees/run-1",
        created_at=NOW,
        updated_at=NOW,
        base_ref="main",
        base_sha="a" * 40,
        head_sha="b" * 40,
        branch=f"orchid-coding/{run_id}",
        tenant_key=tenant,
    )


def _app(
    store: Any,
    *,
    facade: Any | None = None,
    auth: Any | None = None,
    tenants: dict[str, str] | None = None,
    **config_kwargs: Any,
) -> FastAPI:
    config = SimpleNamespace(
        facade=facade or RouterFacade(store),
        run_tenants=tenants or {},
        **config_kwargs,
    )
    app = FastAPI()
    app.include_router(build_router(config, auth or _auth()))
    return app


async def _seed(
    store: OrchidSQLiteCodingStore,
    run_id: str,
    events: list[tuple[str, dict[str, Any]]],
    *,
    tenant: str = "t1",
    status: str = "running",
    retention_limit: int = 100,
) -> None:
    await store.create_run(_run_row(run_id, tenant=tenant, status=status))
    for index, (event_type, payload) in enumerate(events, start=1):
        await store.append_run_event(
            run_id,
            event_type,
            payload,
            at=f"2026-12-16T10:00:{index:02d}+00:00",
            retention_limit=retention_limit,
        )


def _parse_sse(body: str) -> tuple[list[dict[str, Any]], list[str]]:
    frames: list[dict[str, Any]] = []
    comments: list[str] = []
    for block in body.split("\n\n"):
        if not block.strip():
            continue
        if block.startswith(":"):
            comments.append(block)
            continue
        fields: dict[str, Any] = {}
        for line in block.splitlines():
            if line.startswith("id: "):
                fields["id"] = line[4:]
            elif line.startswith("event: "):
                fields["event"] = line[7:]
            elif line.startswith("data: "):
                fields["data"] = json.loads(line[6:])
        frames.append(fields)
    return frames, comments


@pytest_asyncio.fixture
async def store(tmp_path: Path) -> AsyncIterator[OrchidSQLiteCodingStore]:
    coding_store = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    await coding_store.open()
    yield coding_store
    await coding_store.close()


# ── Auth, tenant visibility and errors ───────────────────────


@pytest.mark.asyncio
async def test_events_route_requires_auth_and_hides_foreign_or_unknown_runs(store: OrchidSQLiteCodingStore) -> None:
    await _seed(
        store,
        "run-1",
        [(RUN_STARTED, {"status": "running"}), (RUN_COMPLETED, {"status": "completed"})],
        tenant="t1",
        status="completed",
    )
    await _seed(
        store,
        "run-foreign",
        [(RUN_STARTED, {"status": "running"}), (RUN_COMPLETED, {"status": "completed"})],
        tenant="t2",
        status="completed",
    )
    unknown = _app(store, auth=lambda: None)
    missing_tenant = _app(store, auth=lambda: SimpleNamespace(user_id="u1"))
    foreign = _app(store, auth=_auth("t2"))
    transport = httpx.ASGITransport(app=unknown)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.get("/coding/runs/run-1/events")).status_code == 401
    transport = httpx.ASGITransport(app=missing_tenant)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.get("/coding/runs/run-1/events")).status_code == 401
        assert (await client.get("/coding/runs/run-1/events?after=bogus")).status_code == 401
    transport = httpx.ASGITransport(app=foreign)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.get("/coding/runs/run-1/events")).status_code == 404
    app = _app(store, tenants={"run-1": "t1"})
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.get("/coding/runs/missing/events")).status_code == 404
        own = await client.get("/coding/runs/run-1/events")
    assert own.status_code == 200
    assert own.headers["content-type"].startswith("text/event-stream")


@pytest.mark.asyncio
async def test_events_route_returns_503_after_facade_close(store: OrchidSQLiteCodingStore) -> None:
    await _seed(store, "run-1", [(RUN_STARTED, {"status": "running"})])
    app = _app(store, facade=RouterFacade(store, closed=True))
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/coding/runs/run-1/events")
        malformed_cursor = await client.get("/coding/runs/run-1/events?after=bogus")

    assert response.status_code == 503
    assert malformed_cursor.status_code == 503
    assert "closed" in response.text.lower()


# ── Replay, cursor and expiry ────────────────────────────────


@pytest.mark.asyncio
async def test_sse_replays_ordered_frames_and_cursor_without_duplicates(store: OrchidSQLiteCodingStore) -> None:
    await _seed(
        store,
        "run-1",
        [
            (RUN_STARTED, {"status": "running"}),
            ("task.started", {"task_id": "task-1", "sequence": 1, "attempt": 1}),
            ("task.finished", {"task_id": "task-1", "sequence": 1, "attempt": 1, "status": "committed"}),
            (RUN_COMPLETED, {"status": "completed"}),
        ],
        status="completed",
    )
    app = _app(store)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        full = await client.get("/coding/runs/run-1/events")
        after = await client.get("/coding/runs/run-1/events?after=2")
        header_wins = await client.get(
            "/coding/runs/run-1/events?after=3",
            headers={"Last-Event-ID": "1"},
        )
        covered = await client.get("/coding/runs/run-1/events?after=4")
        covered_header = await client.get(
            "/coding/runs/run-1/events",
            headers={"Last-Event-ID": "99"},
        )
        max_cursor = await client.get("/coding/runs/run-1/events", params={"after": str(2**63 - 1)})
        overflow_cursor = await client.get("/coding/runs/run-1/events", params={"after": str(2**63)})

    assert full.status_code == 200
    frames, _ = _parse_sse(full.text)
    assert [frame["id"] for frame in frames] == ["1", "2", "3", "4"]
    assert [frame["event"] for frame in frames] == ["run.started", "task.started", "task.finished", "run.completed"]
    assert frames[0]["data"]["run_id"] == "run-1"
    assert frames[0]["data"]["seq"] == 1
    assert frames[0]["data"]["type"] == "run.started"
    assert frames[0]["data"]["timestamp"]
    assert frames[0]["data"]["payload"]["status"] == "running"
    assert len({frame["id"] for frame in frames}) == 4
    assert after.status_code == 200
    after_frames, _ = _parse_sse(after.text)
    assert [frame["id"] for frame in after_frames] == ["3", "4"]
    assert header_wins.status_code == 200
    header_frames, _ = _parse_sse(header_wins.text)
    assert [frame["id"] for frame in header_frames] == ["2", "3", "4"]
    assert covered.status_code == 200 and covered.text == ""
    assert covered_header.status_code == 200 and covered_header.text == ""
    assert max_cursor.status_code == 200 and max_cursor.text == ""
    assert overflow_cursor.status_code == 422


@pytest.mark.asyncio
async def test_expired_cursor_returns_410_and_boundary_replays_retained_events(store: OrchidSQLiteCodingStore) -> None:
    await _seed(
        store,
        "run-1",
        [
            (RUN_STARTED, {"status": "running"}),
            ("task.started", {"sequence": 1}),
            ("task.finished", {"sequence": 1}),
            (RUN_COMPLETED, {"status": "completed"}),
        ],
        status="completed",
        retention_limit=2,
    )
    app = _app(store)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        expired_zero = await client.get("/coding/runs/run-1/events")
        expired = await client.get("/coding/runs/run-1/events?after=1")
        expired_header = await client.get("/coding/runs/run-1/events", headers={"Last-Event-ID": "1"})
        boundary = await client.get("/coding/runs/run-1/events?after=2")

    assert expired_zero.status_code == 410
    assert expired_zero.json()["detail"]["code"] == "cursor_expired"
    assert expired.status_code == 410
    detail = expired.json()["detail"]
    assert detail["min_seq"] == 3
    assert detail["max_seq"] == 4
    assert detail["cursor"] == 1
    assert expired_header.status_code == 410
    assert boundary.status_code == 200
    frames, _ = _parse_sse(boundary.text)
    assert [frame["id"] for frame in frames] == ["3", "4"]


@pytest.mark.asyncio
async def test_malformed_cursor_is_422_and_negative_invalid(store: OrchidSQLiteCodingStore) -> None:
    await _seed(
        store,
        "run-1",
        [(RUN_STARTED, {"status": "running"}), (RUN_COMPLETED, {"status": "completed"})],
        status="completed",
    )
    app = _app(store)
    transport = httpx.ASGITransport(app=app)
    bad_values = ["abc", "-1", "1.5", "+1", "", "1e2", "1\n", str(2**63), "9" * 4500]
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for value in bad_values:
            response = await client.get("/coding/runs/run-1/events", params={"after": value})
            assert response.status_code == 422, value
        bad_header = await client.get(
            "/coding/runs/run-1/events?after=0",
            headers={"Last-Event-ID": "bogus"},
        )
        good_header_bad_query = await client.get(
            "/coding/runs/run-1/events?after=bogus",
            headers={"Last-Event-ID": "0"},
        )
    assert bad_header.status_code == 422
    assert good_header_bad_query.status_code == 200


@pytest.mark.asyncio
async def test_pre_v2_run_with_no_events_closes_cleanly_without_fabricated_frames(
    store: OrchidSQLiteCodingStore,
) -> None:
    await store.create_run(_run_row("legacy-run", status="completed"))
    app = _app(store)
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/coding/runs/legacy-run/events")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.text == ""


# ── Queued streaming, heartbeat and disconnect ───────────────


@pytest.mark.asyncio
async def test_queued_stream_returns_queued_event_then_durable_terminal_events(
    store: OrchidSQLiteCodingStore,
) -> None:
    state = {"sleeps": 0}

    async def fake_sleep(delay: float) -> None:
        del delay
        state["sleeps"] += 1
        if state["sleeps"] == 1:
            await store.create_run(_run_row("run-new", status="completed"))
            await store.append_run_event("run-new", RUN_QUEUED, {"status": "queued"}, at=NOW, retention_limit=10)
            await store.append_run_event("run-new", RUN_STARTED, {"status": "running"}, at=NOW, retention_limit=10)
            await store.append_run_event("run-new", RUN_COMPLETED, {"status": "completed"}, at=NOW, retention_limit=10)

    app = _app(store, poll_interval=0.001, sleep=fake_sleep)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        accepted = await client.post("/coding/runs", json={"goal": "Fix", "acceptance": []})
        assert accepted.status_code == 202
        run_id = accepted.json()["run_id"]
        response = await client.get(f"/coding/runs/{run_id}/events")

    assert response.status_code == 200
    frames, _ = _parse_sse(response.text)
    assert [frame["event"] for frame in frames] == [RUN_QUEUED, RUN_STARTED, RUN_COMPLETED]
    assert [frame["id"] for frame in frames] == ["1", "2", "3"]
    assert state["sleeps"] == 1


@pytest.mark.asyncio
async def test_queued_events_are_tenant_filtered_404_for_foreign_tenant(store: OrchidSQLiteCodingStore) -> None:
    tenant = {"name": "t1"}
    app = _app(store, auth=lambda: TTYAuth(tenant["name"]))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        accepted = await client.post("/coding/runs", json={"goal": "Fix", "acceptance": []})
        assert accepted.status_code == 202
        run_id = accepted.json()["run_id"]
        tenant["name"] = "t2"
        foreign = await asyncio.wait_for(client.get(f"/coding/runs/{run_id}/events"), timeout=1.0)
        tenant["name"] = "t1"
        await store.create_run(_run_row(run_id, tenant="t1", status="completed"))
        await store.append_run_event(run_id, RUN_QUEUED, {"status": "queued"}, at=NOW, retention_limit=10)
        await store.append_run_event(run_id, RUN_STARTED, {"status": "running"}, at=NOW, retention_limit=10)
        await store.append_run_event(run_id, RUN_COMPLETED, {"status": "completed"}, at=NOW, retention_limit=10)
        own = await asyncio.wait_for(client.get(f"/coding/runs/{run_id}/events"), timeout=1.0)

    assert foreign.status_code == 404
    assert own.status_code == 200
    frames, _ = _parse_sse(own.text)
    assert [frame["event"] for frame in frames] == [RUN_QUEUED, RUN_STARTED, RUN_COMPLETED]


@pytest.mark.asyncio
async def test_heartbeat_comment_is_emitted_before_terminal_closure(store: OrchidSQLiteCodingStore) -> None:
    await _seed(store, "run-1", [(RUN_STARTED, {"status": "running"})], status="running")
    clock = FloatClock()
    state = {"sleeps": 0}

    async def fake_sleep(delay: float) -> None:
        del delay
        state["sleeps"] += 1
        if state["sleeps"] == 1:
            clock.advance(0.02)
        elif state["sleeps"] == 2:
            await store.append_run_event("run-1", RUN_COMPLETED, {"status": "completed"}, at=NOW, retention_limit=10)

    app = _app(
        store,
        heartbeat_seconds=0.01,
        poll_interval=0.001,
        clock=clock,
        sleep=fake_sleep,
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/coding/runs/run-1/events")

    assert response.status_code == 200
    frames, comments = _parse_sse(response.text)
    assert len(comments) >= 1
    assert comments[0] == ": keepalive"
    assert [frame["event"] for frame in frames] == [RUN_STARTED, RUN_COMPLETED]
    assert response.text.index("event: run.started") < response.text.index(": keepalive")
    assert response.text.index(": keepalive") < response.text.index("event: run.completed")
    assert response.text.rstrip().endswith("}")
    assert state["sleeps"] == 2


@pytest.mark.asyncio
async def test_disconnect_cancels_the_stream_generator(store: OrchidSQLiteCodingStore) -> None:
    await _seed(store, "run-1", [(RUN_STARTED, {"status": "running"})], status="running")
    sleep_entered = asyncio.Event()
    cancelled = asyncio.Event()

    async def blocking_sleep(delay: float) -> None:
        del delay
        sleep_entered.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    app = _app(store, poll_interval=0.001, sleep=blocking_sleep)
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/coding/runs/run-1/events",
        "raw_path": b"/coding/runs/run-1/events",
        "query_string": b"",
        "headers": [(b"host", b"test")],
        "client": ("test", 1234),
        "server": ("test", 80),
    }
    sent_request = False
    body_chunks: list[bytes] = []
    status_code: list[int] = []

    async def receive() -> dict[str, Any]:
        nonlocal sent_request
        if not sent_request:
            sent_request = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await sleep_entered.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            status_code.append(message["status"])
        elif message["type"] == "http.response.body":
            body = message.get("body", b"")
            if body:
                body_chunks.append(body)

    await asyncio.wait_for(app(scope, receive, send), timeout=2.0)
    await asyncio.wait_for(cancelled.wait(), timeout=2.0)
    assert status_code == [200]
    assert b"event: run.started" in b"".join(body_chunks)
    assert cancelled.is_set()


@pytest.mark.asyncio
async def test_sse_payload_never_leaks_secrets(tmp_path: Path) -> None:
    raw = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    await raw.open()
    store = RedactingCodingStore(raw)
    try:
        await store.create_run(_run_row("run-1", status="completed"))
        await store.append_run_event(
            "run-1",
            RUN_STARTED,
            {"status": "running", "detail": f"token {SECRET}"},
            at=NOW,
            retention_limit=10,
        )
        await store.append_run_event(
            "run-1",
            RUN_COMPLETED,
            {"status": "completed", "detail": f"done {SECRET}"},
            at=NOW,
            retention_limit=10,
        )
        app = _app(store)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/coding/runs/run-1/events")
    finally:
        await store.close()

    assert response.status_code == 200
    assert SECRET not in response.text
    assert "[REDACTED:" in response.text


@pytest.mark.asyncio
async def test_router_accepts_injected_event_source_and_sleep(store: OrchidSQLiteCodingStore) -> None:
    await store.create_run(_run_row("run-1", status="completed"))
    state = {"sleeps": 0}

    async def fake_sleep(delay: float) -> None:
        del delay
        state["sleeps"] += 1

    async def event_source(run_id: str, after: int) -> list[dict[str, Any]]:
        del run_id
        if after == 0:
            return [
                {
                    "run_id": "run-1",
                    "seq": 1,
                    "type": RUN_STARTED,
                    "timestamp": NOW,
                    "payload": {"status": "running"},
                }
            ]
        return [
            {
                "run_id": "run-1",
                "seq": 2,
                "type": RUN_COMPLETED,
                "timestamp": NOW,
                "payload": {"status": "completed"},
            }
        ]

    app = _app(
        store,
        event_source=event_source,
        poll_interval=0.01,
        sleep=fake_sleep,
        clock=FloatClock(),
        events=EventsConfig(heartbeat_seconds=5.0),
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/coding/runs/run-1/events")

    assert response.status_code == 200
    frames, _ = _parse_sse(response.text)
    assert [frame["event"] for frame in frames] == [RUN_STARTED, RUN_COMPLETED]
    assert state["sleeps"] == 1


@pytest.mark.asyncio
async def test_sse_replays_history_in_bounded_pages_without_duplicates(store: OrchidSQLiteCodingStore) -> None:
    await store.create_run(_run_row("run-1", status="completed"))
    for index in range(1, 205):
        await store.append_run_event("run-1", "task.started", {"index": index}, at=NOW, retention_limit=1000)
    await store.append_run_event("run-1", RUN_COMPLETED, {"status": "completed"}, at=NOW, retention_limit=1000)
    app = _app(store)
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/coding/runs/run-1/events")

    assert response.status_code == 200
    frames, _ = _parse_sse(response.text)
    assert len(frames) == 205
    assert [int(frame["id"]) for frame in frames] == list(range(1, 206))
    assert frames[-1]["event"] == RUN_COMPLETED
    assert len({frame["id"] for frame in frames}) == 205


@pytest.mark.asyncio
async def test_injected_event_source_errors_map_cleanly_before_and_during_stream(
    store: OrchidSQLiteCodingStore,
) -> None:
    await store.create_run(_run_row("run-1", status="running"))
    for error in (RuntimeError("source exploded"), CodingFacadeError("facade_closed", "closed")):

        def make_broken(exc: BaseException) -> Any:
            async def broken_source(run_id: str, after: int) -> list[dict[str, Any]]:
                del run_id, after
                raise exc

            return broken_source

        app = _app(store, event_source=make_broken(error))
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            failed = await client.get("/coding/runs/run-1/events")
        assert failed.status_code == 503, error

    for error in (RuntimeError("source exploded"), CodingFacadeError("facade_closed", "closed")):
        calls = {"count": 0}
        sleeps = {"count": 0}

        def make_flaky(exc: BaseException, counter: dict[str, int]) -> Any:
            async def flaky_source(run_id: str, after: int) -> list[dict[str, Any]]:
                del run_id, after
                counter["count"] += 1
                if counter["count"] == 1:
                    return [
                        {
                            "run_id": "run-1",
                            "seq": 1,
                            "type": RUN_STARTED,
                            "timestamp": NOW,
                            "payload": {"status": "running"},
                        }
                    ]
                raise exc

            return flaky_source

        def make_sleep(counter: dict[str, int]) -> Any:
            async def fake_sleep(delay: float) -> None:
                del delay
                counter["count"] += 1

            return fake_sleep

        app = _app(
            store,
            event_source=make_flaky(error, calls),
            poll_interval=0.001,
            sleep=make_sleep(sleeps),
        )
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/coding/runs/run-1/events")
        assert response.status_code == 200, error
        frames, _ = _parse_sse(response.text)
        assert [frame["event"] for frame in frames] == [RUN_STARTED], error
        assert sleeps["count"] == 1
        assert calls["count"] == 2


@pytest.mark.asyncio
async def test_queued_facade_run_not_found_keeps_synthetic_queued_stream(store: OrchidSQLiteCodingStore) -> None:
    class QueuedFallbackFacade(RouterFacade):
        async def run_events(
            self,
            run_id: str,
            *,
            after: int = 0,
            limit: int | None = None,
        ) -> list[Any]:
            run = await store.get_run(run_id)
            if run is None:
                raise CodingFacadeError("run_not_found", f"coding run {run_id!r} was not found")
            return await store.list_run_events(run_id, after_seq=after, limit=limit)

    state = {"sleeps": 0}

    async def fake_sleep(delay: float) -> None:
        del delay
        state["sleeps"] += 1
        if state["sleeps"] == 1:
            await store.create_run(_run_row("run-new", status="completed"))
            await store.append_run_event("run-new", RUN_QUEUED, {"status": "queued"}, at=NOW, retention_limit=10)
            await store.append_run_event("run-new", RUN_STARTED, {"status": "running"}, at=NOW, retention_limit=10)
            await store.append_run_event("run-new", RUN_COMPLETED, {"status": "completed"}, at=NOW, retention_limit=10)

    app = _app(
        store,
        facade=QueuedFallbackFacade(store),
        poll_interval=0.001,
        sleep=fake_sleep,
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        accepted = await client.post("/coding/runs", json={"goal": "Fix", "acceptance": []})
        run_id = accepted.json()["run_id"]
        response = await client.get(f"/coding/runs/{run_id}/events")

    assert response.status_code == 200
    frames, _ = _parse_sse(response.text)
    assert [frame["event"] for frame in frames] == [RUN_QUEUED, RUN_STARTED, RUN_COMPLETED]
    assert [frame["id"] for frame in frames] == ["1", "2", "3"]
    assert state["sleeps"] == 1


@pytest.mark.asyncio
async def test_mapping_config_events_heartbeat_controls_keepalive(store: OrchidSQLiteCodingStore) -> None:
    await _seed(store, "run-1", [(RUN_STARTED, {"status": "running"})], status="running")
    clock = FloatClock()
    state = {"sleeps": 0}

    async def fake_sleep(delay: float) -> None:
        del delay
        state["sleeps"] += 1
        if state["sleeps"] == 1:
            clock.advance(0.02)
        elif state["sleeps"] == 2:
            await store.append_run_event("run-1", RUN_COMPLETED, {"status": "completed"}, at=NOW, retention_limit=10)

    config = {
        "facade": RouterFacade(store),
        "run_tenants": {},
        "events": {"heartbeat_seconds": 0.01},
        "poll_interval": 0.001,
        "clock": clock,
        "sleep": fake_sleep,
    }
    app = FastAPI()
    app.include_router(build_router(config, _auth()))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/coding/runs/run-1/events")

    assert response.status_code == 200
    _, comments = _parse_sse(response.text)
    assert comments and comments[0] == ": keepalive"


# ── Facade read/watch API ────────────────────────────────────


def _agent(store: Any, *, notifier: Any | None = None) -> OrchidCodingAgent:
    config = CodingConfig(
        events=EventsConfig(retention_events=20, heartbeat_seconds=5.0),
        roles=RolesConfig(
            planner=RoleConfig(agent="planner-agent"),
            implementer=RoleConfig(agent="implementer-agent"),
            verifier=RoleConfig(agent="verifier-agent"),
        ),
    )
    return OrchidCodingAgent(
        config=config,
        roles=_roles(),
        store=store,
        workspace=object(),  # type: ignore[arg-type]
        clock=OrchestratorClock(),
        event_notifier=notifier,
    )


@pytest.mark.asyncio
async def test_facade_run_events_returns_envelopes_and_handles_pre_v2_unknown_and_invalid(tmp_path: Path) -> None:
    raw = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    await raw.open()
    agent = _agent(raw)
    try:
        await raw.create_run(_run_row("legacy-run", status="completed"))
        await _seed(
            raw,
            "run-1",
            [(RUN_STARTED, {"status": "running"}), (RUN_COMPLETED, {"status": "completed"})],
            status="completed",
        )
        await raw.append_run_event("queued-only", RUN_QUEUED, {"status": "queued"}, at=NOW, retention_limit=10)

        events = await agent.run_events("run-1")
        after = await agent.run_events("run-1", after=1)
        limited = await agent.run_events("run-1", limit=1)
        legacy = await agent.run_events("legacy-run")
        queued = await agent.run_events("queued-only")
        queued_after = await agent.run_events("queued-only", after=1)
        with pytest.raises(CodingFacadeError) as missing:
            await agent.run_events("missing")
        with pytest.raises(CodingFacadeError) as bad_after:
            await agent.run_events("run-1", after=-1)
        with pytest.raises(CodingFacadeError) as bad_limit:
            await agent.run_events("run-1", limit=0)
        with pytest.raises(CodingFacadeError) as huge_after:
            await agent.run_events("run-1", after=2**63)
    finally:
        await agent.close()

    assert [item["seq"] for item in events] == [1, 2]
    assert events[0] == {
        "run_id": "run-1",
        "seq": 1,
        "type": RUN_STARTED,
        "timestamp": events[0]["timestamp"],
        "payload": {"status": "running"},
    }
    assert [item["seq"] for item in after] == [2]
    assert [item["seq"] for item in limited] == [1]
    assert legacy == []
    assert [item["type"] for item in queued] == [RUN_QUEUED]
    assert queued_after == []
    assert missing.value.code == "run_not_found"
    assert bad_after.value.code == "config_invalid"
    assert bad_limit.value.code == "config_invalid"
    assert huge_after.value.code == "config_invalid"


@pytest.mark.asyncio
async def test_facade_watch_events_streams_to_terminal_and_handles_pre_v2_and_unknown(tmp_path: Path) -> None:
    raw = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    await raw.open()
    agent = _agent(raw)
    try:
        await _seed(
            raw,
            "run-1",
            [(RUN_STARTED, {"status": "running"}), (RUN_COMPLETED, {"status": "completed"})],
            status="completed",
        )
        await raw.create_run(_run_row("legacy-run", status="completed"))

        streamed = [item async for item in agent.watch_events("run-1")]
        legacy = [item async for item in agent.watch_events("legacy-run")]
        missing_iterator = agent.watch_events("missing")
        with pytest.raises(CodingFacadeError) as missing:
            await anext(missing_iterator)
        with pytest.raises(CodingFacadeError) as invalid:
            await anext(agent.watch_events("run-1", after=-1))
    finally:
        await agent.close()

    assert [item["type"] for item in streamed] == [RUN_STARTED, RUN_COMPLETED]
    assert legacy == []
    assert missing.value.code == "run_not_found"
    assert invalid.value.code == "config_invalid"


@pytest.mark.asyncio
async def test_facade_watch_events_continues_queued_history_until_terminal(tmp_path: Path) -> None:
    raw = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    await raw.open()
    agent = _agent(raw)
    state = {"sleeps": 0}
    await raw.append_run_event("queued-run", RUN_QUEUED, {"status": "queued"}, at=NOW, retention_limit=10)

    async def fake_sleep(delay: float) -> None:
        del delay
        state["sleeps"] += 1
        if state["sleeps"] == 1:
            await raw.create_run(_run_row("queued-run", status="completed"))
            await raw.append_run_event("queued-run", RUN_STARTED, {"status": "running"}, at=NOW, retention_limit=10)
            await raw.append_run_event("queued-run", RUN_COMPLETED, {"status": "completed"}, at=NOW, retention_limit=10)

    try:
        collected = [
            item
            async for item in agent.watch_events(
                "queued-run",
                poll_interval=0.01,
                sleep=fake_sleep,
            )
        ]
    finally:
        await agent.close()

    assert [item["seq"] for item in collected] == [1, 2, 3]
    assert [item["type"] for item in collected] == [RUN_QUEUED, RUN_STARTED, RUN_COMPLETED]
    assert state["sleeps"] == 1


@pytest.mark.asyncio
async def test_facade_watch_events_accepts_injected_event_source_and_sleep(tmp_path: Path) -> None:
    raw = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    await raw.open()
    agent = _agent(raw)
    state = {"sleeps": 0}
    batches = [
        [{"run_id": "run-1", "seq": 1, "type": RUN_STARTED, "timestamp": NOW, "payload": {"status": "running"}}],
        [{"run_id": "run-1", "seq": 2, "type": RUN_COMPLETED, "timestamp": NOW, "payload": {"status": "completed"}}],
    ]

    async def event_source(run_id: str, after: int) -> list[dict[str, Any]]:
        del run_id
        if after == 0:
            return batches[0]
        return batches[1]

    delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)
        state["sleeps"] += 1

    try:
        await raw.create_run(_run_row("run-1", status="completed"))
        collected = [
            item
            async for item in agent.watch_events(
                "run-1",
                after=0,
                poll_interval=0.01,
                heartbeat_seconds=0.005,
                sleep=fake_sleep,
                event_source=event_source,
            )
        ]
    finally:
        await agent.close()

    assert [item["seq"] for item in collected] == [1, 2]
    assert [item["type"] for item in collected] == [RUN_STARTED, RUN_COMPLETED]
    assert state["sleeps"] == 1
    assert delays == [0.005]
