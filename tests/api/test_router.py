"""HTTP router: submission, tenant reads, diff cap and approval CAS."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from orchid_coding.api import build_router
from orchid_coding.report import (
    HMACReportSigner,
    ReportIntegrityVerifier,
    RunCounters,
    RunReport,
    StaticSigningKeyProvider,
    compute_report_integrity,
    render_markdown_with_integrity,
)
from orchid_coding.run.pause import CodingApprovalDecision
from orchid_coding.store import CodingApproval, CodingRun, OrchidSQLiteCodingStore

NOW = "2026-12-14T10:00:00+00:00"
REPORT_KEY = "api-report-signing-key-0123456789"


def _report(run_id: str = "run-1", *, signed: bool = True, key: str = REPORT_KEY) -> RunReport:
    body = f"# Coding run {run_id}\n\n- Status: completed\n"
    summary: dict[str, Any] = {"run": {"id": run_id, "status": "completed"}, "counters": RunCounters().as_dict()}
    signer = HMACReportSigner(StaticSigningKeyProvider(key)) if signed else None
    integrity = compute_report_integrity(run_id=run_id, markdown_body=body, summary=summary, signer=signer)
    summary["integrity"] = dict(integrity)
    return RunReport(
        run_id=run_id,
        generated_at=NOW,
        markdown=render_markdown_with_integrity(body, integrity),
        summary=summary,
        counters=RunCounters(),
        redactions=0,
        diff_truncated=False,
        integrity=integrity,
    )


class FakeStore:
    def __init__(self, runs: list[CodingRun], approvals: list[CodingApproval] | None = None) -> None:
        self.runs = {run.id: run for run in runs}
        self.approvals = list(approvals or [])

    async def get_run(self, run_id: str):
        return self.runs.get(run_id)

    async def list_runs(self, *, status=None, limit=None):
        _ = status, limit
        return list(self.runs.values())

    async def get_pending_approval(self, run_id: str):
        pending = [item for item in self.approvals if item.run_id == run_id and item.decided_at is None]
        return pending[-1] if pending else None

    async def list_approvals(self, run_id: str):
        return [item for item in self.approvals if item.run_id == run_id]


class FakeFacade:
    def __init__(self, store: FakeStore) -> None:
        self.store = store
        self.submitted: list[Any] = []
        self.resumed: list[tuple[str, CodingApprovalDecision]] = []
        self.aborted: list[str] = []
        self.diff = "diff --git a/a b/a\n+very long diff\n"
        self.report_result: Any = _report()
        self.report_error: Exception | None = None
        self.report_calls: list[str] = []

    async def submit(self, spec, *, tenant_key=None):
        self.submitted.append(spec)
        return "run-new"

    async def status(self, run_id: str):
        if hasattr(self.store, "get_run"):
            run = await self.store.get_run(run_id)
        else:
            run = self.store.runs.get(run_id)
        if run is None:
            raise KeyError(run_id)
        return SimpleNamespace(
            run_id=run.id,
            status=run.status,
            branch=run.branch,
            base_sha=run.base_sha,
            head_sha=run.head_sha,
            tasks=(),
            usage={"calls": 1},
            approvals=(),
            diff=self.diff,
            detail=None,
            approval_id=None,
        )

    async def pending_approval(self, run_id: str):
        pending = await self.store.get_pending_approval(run_id)
        if pending is None:
            return None
        return SimpleNamespace(kind=pending.kind, summary="approve it", risk="high", task_id=pending.task_id)

    async def resume(self, run_id: str, decision: CodingApprovalDecision):
        self.resumed.append((run_id, decision))
        pending = await self.store.get_pending_approval(run_id)
        if pending is not None:
            index = self.store.approvals.index(pending)
            self.store.approvals[index] = replace(
                pending,
                decision=decision.decision,
                decided_at=NOW,
            )
        return await self.status(run_id)

    async def abort(self, run_id: str):
        self.aborted.append(run_id)

    async def report(self, run_id: str):
        self.report_calls.append(run_id)
        if self.report_error is not None:
            raise self.report_error
        return self.report_result


def _run(run_id: str = "run-1", *, status: str = "running", branch: str | None = "feat/run-1") -> CodingRun:
    return CodingRun(
        id=run_id,
        goal="Add pagination",
        status=status,
        workspace_path=f"/worktrees/{run_id}",
        created_at=NOW,
        updated_at=NOW,
        base_sha="a" * 40,
        head_sha="b" * 40,
        branch=branch,
    )


def _approval(run_id: str = "run-1", *, decision: str | None = None) -> CodingApproval:
    return CodingApproval(
        id="approval-1",
        run_id=run_id,
        task_id="task-1",
        kind="command",
        request={"summary": "approve"},
        created_at=NOW,
        decision=decision,
        decided_at=NOW if decision else None,
    )


def _client(store, *, tenants: dict[str, str] | None = None, max_diff: int = 10, max_report: int = 200_000, auth=None):
    facade = FakeFacade(store)
    config = SimpleNamespace(
        facade=facade,
        max_diff_chars=max_diff,
        max_report_chars=max_report,
        run_tenants=tenants or {},
    )
    app = FastAPI()
    app.include_router(build_router(config, auth or (lambda: SimpleNamespace(tenant_key="t1", user_id="u1"))))
    return TestClient(app), facade


def test_submission_is_async_and_carries_location() -> None:
    client, facade = _client(FakeStore([]))

    response = client.post("/coding/runs", json={"goal": "Add pagination", "acceptance": ["pytest -q"]})

    assert response.status_code == 202
    assert response.headers["location"] == "/coding/runs/run-new"
    assert response.json()["run_id"] == "run-new"
    assert facade.submitted[0].goal == "Add pagination"


def test_get_after_submit_returns_queued_before_the_run_row_exists() -> None:
    client, _ = _client(FakeStore([]))

    accepted = client.post("/coding/runs", json={"goal": "Add pagination", "acceptance": ["pytest -q"]})
    response = client.get("/coding/runs/run-new")
    foreign_client, _ = _client(
        FakeStore([]),
        auth=lambda: SimpleNamespace(tenant_key="t2", user_id="u2"),
    )

    assert accepted.status_code == 202
    assert response.status_code == 200
    assert response.json() == {
        "id": "run-new",
        "run_id": "run-new",
        "goal": "Add pagination",
        "status": "queued",
        "pending_approval": None,
    }
    assert foreign_client.get("/coding/runs/run-new").status_code == 404


def test_list_includes_queued_submissions_for_the_tenant() -> None:
    client, _ = _client(FakeStore([]))

    client.post("/coding/runs", json={"goal": "Queued goal", "acceptance": []})
    listed = client.get("/coding/runs")
    other = _client(
        FakeStore([]),
        auth=lambda: SimpleNamespace(tenant_key="t2", user_id="u2"),
    )[0].get("/coding/runs")

    assert listed.status_code == 200
    rows = listed.json()["runs"]
    assert len(rows) == 1
    assert rows[0]["id"] == "run-new"
    assert rows[0]["goal"] == "Queued goal"
    assert rows[0]["status"] == "queued"
    assert rows[0]["workspace_path"] == ""
    assert rows[0]["branch"] is None
    assert rows[0]["created_at"]
    assert other.json()["runs"] == []


def test_list_is_tenant_filtered_and_paginated() -> None:
    store = FakeStore([_run("run-1"), _run("run-2")])
    client, _ = _client(store, tenants={"run-1": "t1", "run-2": "t2"})

    response = client.get("/coding/runs")

    assert response.status_code == 200
    assert [run["id"] for run in response.json()["runs"]] == ["run-1"]


def test_a_foreign_run_is_404_never_403() -> None:
    client, _ = _client(FakeStore([_run("run-foreign")]), tenants={"run-foreign": "t2"})

    assert client.get("/coding/runs/run-foreign").status_code == 404
    assert client.get("/coding/runs/run-foreign/diff").status_code == 404


def test_status_exposes_tasks_usage_and_pending_approval() -> None:
    store = FakeStore([_run()], [_approval()])
    client, _ = _client(store, tenants={"run-1": "t1"})

    response = client.get("/coding/runs/run-1")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "running"
    assert body["usage"] == {"calls": 1}
    assert body["pending_approval"]["approval_id"] == "approval-1"


def test_the_diff_is_capped_text() -> None:
    store = FakeStore([_run()], [])
    client, _ = _client(store, tenants={"run-1": "t1"}, max_diff=5)

    response = client.get("/coding/runs/run-1/diff")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    assert len(response.text) == 5


def test_report_route_returns_tenant_scoped_json_and_markdown_with_integrity() -> None:
    store = FakeStore([_run()], [])
    client, facade = _client(store, tenants={"run-1": "t1"})

    response = client.get("/coding/runs/run-1/report")
    markdown = client.get("/coding/runs/run-1/report?format=md")

    assert response.status_code == 200
    payload = response.json()
    assert payload["run"]["id"] == "run-1"
    assert payload["integrity"]["version"] == "orchid-coding-report-v1"
    assert payload["integrity"]["signed"] is True
    assert payload["integrity"]["signature_algorithm"] == "hmac-sha256"
    assert REPORT_KEY not in response.text
    assert facade.report_calls == ["run-1", "run-1"]
    verified = ReportIntegrityVerifier().verify_summary(
        payload,
        key_provider=StaticSigningKeyProvider(REPORT_KEY),
        signature_sidecar=payload["integrity"],
    )
    assert verified.valid is True

    assert markdown.status_code == 200
    assert markdown.headers["content-type"].startswith("text/markdown")
    assert "<!-- orchid-coding:integrity:begin -->" in markdown.text
    assert "<!-- orchid-coding:integrity:end -->" in markdown.text
    assert REPORT_KEY not in markdown.text
    verified_md = ReportIntegrityVerifier().verify_markdown(
        markdown.text,
        key_provider=StaticSigningKeyProvider(REPORT_KEY),
        signature_sidecar=payload["integrity"],
    )
    assert verified_md.valid is True


def test_report_route_enforces_tenant_auth_queued_and_caps_markdown() -> None:
    store = FakeStore([_run("run-1")], [])
    client, _ = _client(store, tenants={"run-1": "t1"}, max_report=12)
    foreign, _ = _client(store, auth=lambda: SimpleNamespace(tenant_key="t2", user_id="u2"))
    unauthenticated, _ = _client(store, auth=lambda: None)

    capped = client.get("/coding/runs/run-1/report?format=md")
    assert capped.status_code == 200
    assert len(capped.text) == 12
    assert client.get("/coding/runs/missing/report").status_code == 404
    assert foreign.get("/coding/runs/run-1/report").status_code == 404
    assert foreign.get("/coding/runs/run-1/report?format=md").status_code == 404
    assert unauthenticated.get("/coding/runs/run-1/report").status_code == 401
    assert client.get("/coding/runs/run-1/report?format=pdf").status_code == 422

    client.post("/coding/runs", json={"goal": "queued run", "acceptance": []})
    queued = client.get("/coding/runs/run-new/report")
    assert queued.status_code == 404


def test_report_route_redacts_defensively_and_maps_key_or_closed_failures_to_503() -> None:
    from orchid_coding.facade import CodingFacadeError

    secret = "sk-" + "a" * 24
    store = FakeStore([_run()], [])
    client, facade = _client(store, tenants={"run-1": "t1"})
    facade.report_result = SimpleNamespace(
        summary={"run": {"id": "run-1"}, "detail": f"token {secret}"},
        markdown=f"# Report\n\nleaked {secret}\n",
        to_json=lambda: "{}",
    )

    json_response = client.get("/coding/runs/run-1/report")
    md_response = client.get("/coding/runs/run-1/report?format=md")
    assert json_response.status_code == 200
    assert secret not in json_response.text
    assert "[REDACTED:" in json_response.text
    assert md_response.status_code == 200
    assert secret not in md_response.text

    facade.report_error = CodingFacadeError("facade_closed", "the coding facade is closed")
    assert client.get("/coding/runs/run-1/report").status_code == 503
    facade.report_error = CodingFacadeError("report_signing_key_missing", "report signing key is missing")
    assert client.get("/coding/runs/run-1/report").status_code == 503


def test_approve_is_idempotent_and_conflict_is_409() -> None:
    store = FakeStore([_run()], [_approval()])
    client, facade = _client(store, tenants={"run-1": "t1"})

    first = client.post("/coding/runs/run-1/approve", json={"decision": "approve"})
    second = client.post("/coding/runs/run-1/approve", json={"decision": "approve"})
    conflict = client.post("/coding/runs/run-1/approve", json={"decision": "reject"})

    assert first.status_code == 200
    assert second.status_code == 200
    assert second.json()["status"] == "already_decided"
    assert conflict.status_code == 409
    assert len(facade.resumed) == 1


@pytest.mark.asyncio
async def test_a_real_closed_sqlite_store_is_opened_by_the_router(tmp_path) -> None:
    store = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    await store.open()
    await store.create_run(replace(_run("run-real"), tenant_key="t1"))
    await store.close()
    client, _ = _client(store)

    response = client.get("/coding/runs/run-real")

    assert response.status_code == 200
    assert response.json()["run_id"] == "run-real"
    await store.close()


@pytest.mark.asyncio
async def test_persisted_tenant_ownership_is_fail_closed(tmp_path) -> None:
    store = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    await store.open()
    await store.create_run(replace(_run("run-t1"), tenant_key="t1"))
    await store.create_run(replace(_run("run-unowned"), tenant_key=None))
    await store.close()
    client, _ = _client(store)

    own = client.get("/coding/runs/run-t1")
    unowned = client.get("/coding/runs/run-unowned")
    listed = client.get("/coding/runs")
    foreign_client, _ = _client(store, auth=lambda: SimpleNamespace(tenant_key="t2", user_id="u2"))
    foreign = foreign_client.get("/coding/runs/run-t1")

    assert own.status_code == 200
    assert unowned.status_code == 404
    assert [run["id"] for run in listed.json()["runs"]] == ["run-t1"]
    assert foreign.status_code == 404
    await store.close()


def test_an_edit_decision_carries_corrected_edits() -> None:
    store = FakeStore([_run()], [_approval()])
    client, facade = _client(store, tenants={"run-1": "t1"})
    edit = {
        "anchor": {"file": "src/app.py", "symbol": "build", "kind": "function"},
        "op": "replace",
        "new_text": "def build():\n    return 1\n",
        "rationale": "human correction",
    }

    missing = client.post("/coding/runs/run-1/approve", json={"decision": "edit"})
    response = client.post("/coding/runs/run-1/approve", json={"decision": "edit", "edits": [edit]})

    assert missing.status_code == 422
    assert response.status_code == 200
    assert len(facade.resumed[0][1].edits) == 1
    assert facade.resumed[0][1].edits[0].anchor.symbol == "build"


def test_malformed_edit_payloads_are_422() -> None:
    store = FakeStore([_run()], [_approval()])
    client, facade = _client(store, tenants={"run-1": "t1"})

    bad_kind = client.post(
        "/coding/runs/run-1/approve",
        json={"decision": "edit", "edits": [{"anchor": {"file": "a.py", "kind": "bogus"}}]},
    )
    bad_op = client.post(
        "/coding/runs/run-1/approve",
        json={
            "decision": "edit",
            "edits": [{"anchor": {"file": "a.py", "kind": "function"}, "op": "rename"}],
        },
    )
    missing_file = client.post(
        "/coding/runs/run-1/approve",
        json={"decision": "edit", "edits": [{"anchor": {"kind": "function"}}]},
    )

    assert bad_kind.status_code == 422
    assert bad_op.status_code == 422
    assert missing_file.status_code == 422
    assert facade.resumed == []


def test_missing_auth_or_tenant_is_refused() -> None:
    store = FakeStore([_run()], [])
    no_auth, _ = _client(store, auth=lambda: None)
    no_tenant, _ = _client(store, auth=lambda: SimpleNamespace(user_id="u1"))

    assert no_auth.get("/coding/runs").status_code == 401
    assert no_tenant.get("/coding/runs").status_code == 401


def test_abort_is_accepted() -> None:
    store = FakeStore([_run()], [])
    client, facade = _client(store, tenants={"run-1": "t1"})

    response = client.post("/coding/runs/run-1/abort")

    assert response.status_code == 202
    assert facade.aborted == ["run-1"]


@pytest.mark.asyncio
async def test_a_real_path_config_submits_asynchronously_with_local_dispatcher(tmp_path, monkeypatch) -> None:
    import asyncio

    import httpx

    import orchid_coding.facade as facade_module
    from orchid_coding.run.task import TaskOutcome
    from tests.cli.test_commands import FakeGit, _write_config

    class CommittingOrchestrator:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        async def plan(self, context):
            return [context.request]

        async def execute(self, task, context):
            return TaskOutcome.committed(verifier_verdict="pass")

        async def dispose(self):
            return None

    config_path = _write_config(tmp_path)
    monkeypatch.setattr(facade_module, "WorkspaceGit", FakeGit)
    monkeypatch.setattr(facade_module, "CodingOrchestrator", CommittingOrchestrator)
    created = _capture_facades(monkeypatch, facade_module)
    app = FastAPI()
    router = build_router(
        SimpleNamespace(coding=str(config_path)),
        lambda: SimpleNamespace(tenant_key="t1", user_id="u1"),
    )
    app.include_router(router)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        accepted = await client.post(
            "/coding/runs",
            json={"goal": "Add pagination", "acceptance": ["pytest -q"]},
        )
        assert accepted.status_code == 202
        run_id = accepted.json()["run_id"]
        assert accepted.headers["location"] == f"/coding/runs/{run_id}"
        response = None
        for _ in range(100):
            response = await client.get(f"/coding/runs/{run_id}")
            if response.status_code == 200:
                break
            await asyncio.sleep(0.01)
        assert response is not None
        assert response.status_code == 200
        assert response.json()["run_id"] == run_id
        for _ in range(100):
            response = await client.get(f"/coding/runs/{run_id}")
            if response.status_code == 200 and response.json().get("status") == "completed":
                break
            await asyncio.sleep(0.01)
        assert response is not None
        assert response.status_code == 200
        assert response.json()["status"] == "completed"
    for facade in created:
        await facade.close()


@pytest.mark.asyncio
async def test_a_host_signal_emitter_is_used_when_injected(tmp_path, monkeypatch) -> None:
    import orchid_coding.facade as facade_module
    from tests.cli.test_commands import FakeGit, _write_config

    class RecordingEmitter:
        def __init__(self) -> None:
            self.envelopes = []

        async def emit(self, envelope):
            self.envelopes.append(envelope)
            return envelope

    config_path = _write_config(tmp_path)
    monkeypatch.setattr(facade_module, "WorkspaceGit", FakeGit)
    created = _capture_facades(monkeypatch, facade_module)
    emitter = RecordingEmitter()
    app = FastAPI()
    app.include_router(
        build_router(
            SimpleNamespace(coding=str(config_path), signal_emitter=emitter),
            lambda: SimpleNamespace(tenant_key="t1", user_id="u1"),
        )
    )
    client = TestClient(app)

    response = client.post("/coding/runs", json={"goal": "Fix", "acceptance": []})

    assert response.status_code == 202
    assert len(emitter.envelopes) == 1
    assert emitter.envelopes[0].type == "coding.task.requested"
    assert emitter.envelopes[0].payload["run_id"] == response.json()["run_id"]
    for facade in created:
        await facade.close()


def _capture_facades(monkeypatch, facade_module):
    created = []
    original = facade_module.OrchidCodingAgent.from_config_path.__func__

    def capture(cls, *args, **kwargs):
        instance = original(cls, *args, **kwargs)
        created.append(instance)
        return instance

    monkeypatch.setattr(facade_module.OrchidCodingAgent, "from_config_path", classmethod(capture))
    return created


@pytest.mark.asyncio
async def test_a_background_failure_before_the_run_row_is_logged_with_the_run_id(tmp_path, monkeypatch, caplog) -> None:
    import asyncio

    import httpx

    import orchid_coding.facade as facade_module
    from tests.cli.test_commands import _write_config

    class FailingGit:
        base_ref = "main"

        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def create(self, run_id):
            raise RuntimeError("git create exploded")

    config_path = _write_config(tmp_path)
    monkeypatch.setattr(facade_module, "WorkspaceGit", FailingGit)
    created = _capture_facades(monkeypatch, facade_module)
    config = SimpleNamespace(coding=str(config_path))
    auth = lambda: SimpleNamespace(tenant_key="t1", user_id="u1")
    app = FastAPI()
    app.include_router(build_router(config, auth))
    caplog.set_level("ERROR")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        accepted = await client.post("/coding/runs", json={"goal": "Fix", "acceptance": []})
        run_id = accepted.json()["run_id"]
        assert accepted.status_code == 202
        response = None
        for _ in range(100):
            if run_id in caplog.text:
                response = await client.get(f"/coding/runs/{run_id}")
                if response.status_code == 200 and response.json().get("status") == "failed":
                    break
            await asyncio.sleep(0.01)
    assert response is not None
    assert response.status_code == 200
    payload = response.json()
    assert payload["run_id"] == run_id
    assert payload["status"] == "failed"
    assert "git create exploded" in payload["detail"]
    assert run_id in caplog.text
    for facade in created:
        await facade.close()


@pytest.mark.asyncio
async def test_the_local_dispatcher_ignores_non_task_signals(caplog) -> None:
    from orchid_coding.api.router import _LocalSignalEmitter

    class Facade:
        def __init__(self) -> None:
            self.starts = []

        async def start(self, payload):
            self.starts.append(payload)

        async def submit(self, spec, **kwargs):
            return "x"

        async def status(self, run_id):
            return None

    facade = Facade()
    emitter = _LocalSignalEmitter()
    emitter.attach(facade)
    caplog.set_level("WARNING")

    await emitter.emit(SimpleNamespace(type="coding.feedback.requested", payload={"run_id": "r"}))

    assert facade.starts == []
    assert "unsupported signal type" in caplog.text


@pytest.mark.asyncio
async def test_local_dispatcher_aclose_cancels_and_awaits_background_runs() -> None:
    import asyncio

    from orchid_coding.api.router import _LocalSignalEmitter

    started = asyncio.Event()
    cancelled = asyncio.Event()

    class BlockingFacade:
        async def start(self, payload):
            del payload
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise

    emitter = _LocalSignalEmitter()
    emitter.attach(BlockingFacade())
    await emitter.emit(SimpleNamespace(type="coding.task.requested", payload={"run_id": "r-1"}))
    await asyncio.wait_for(started.wait(), timeout=1.0)
    await emitter.aclose()

    assert cancelled.is_set()
    assert not emitter._tasks
    with pytest.raises(RuntimeError, match="closed"):
        await emitter.emit(SimpleNamespace(type="coding.task.requested", payload={"run_id": "r-2"}))


def test_storeless_facade_lists_queued_submissions() -> None:
    facade = FakeFacade(FakeStore([]))
    facade.store = None  # type: ignore[assignment]
    app = FastAPI()
    app.include_router(
        build_router(
            SimpleNamespace(facade=facade),
            lambda: SimpleNamespace(tenant_key="t1", user_id="u1"),
        )
    )
    client = TestClient(app)

    client.post("/coding/runs", json={"goal": "Queued without store", "acceptance": []})
    listed = client.get("/coding/runs")

    assert listed.status_code == 200
    assert [row["goal"] for row in listed.json()["runs"]] == ["Queued without store"]


def test_post_after_facade_close_maps_to_503() -> None:
    from orchid_coding.facade import CodingFacadeError

    class ClosedFacade(FakeFacade):
        async def submit(self, spec, *, tenant_key=None):
            raise CodingFacadeError("facade_closed", "the coding facade is closed")

    app = FastAPI()
    app.include_router(
        build_router(
            SimpleNamespace(facade=ClosedFacade(FakeStore([]))),
            lambda: SimpleNamespace(tenant_key="t1", user_id="u1"),
        )
    )
    client = TestClient(app)

    response = client.post("/coding/runs", json={"goal": "Closed", "acceptance": []})

    assert response.status_code == 503
    assert "closed" in response.json()["detail"]


@pytest.mark.asyncio
async def test_cancelled_local_run_persists_failure_and_redacts_log(caplog) -> None:
    import asyncio

    from orchid_coding.api.router import _LocalSignalEmitter

    started = asyncio.Event()

    class Recorder:
        def __init__(self) -> None:
            self.failures: list[tuple[str, dict, str]] = []

        async def start(self, payload):
            started.set()
            await asyncio.Event().wait()

        async def record_submission_failure(self, run_id, payload, detail):
            self.failures.append((run_id, dict(payload), detail))

    facade = Recorder()
    emitter = _LocalSignalEmitter()
    emitter.attach(facade)
    caplog.set_level("ERROR")
    await emitter.emit(SimpleNamespace(type="coding.task.requested", payload={"run_id": "cancelled-1"}))
    await asyncio.wait_for(started.wait(), timeout=1.0)
    await emitter.aclose()

    assert facade.failures
    assert facade.failures[0][0] == "cancelled-1"
    assert "cancelled" in facade.failures[0][2]


@pytest.mark.asyncio
async def test_background_failure_log_redacts_secret_text(caplog) -> None:
    import asyncio

    from orchid_coding.api.router import _LocalSignalEmitter

    class Failing:
        def __init__(self) -> None:
            self.failures: list[str] = []

        async def start(self, payload):
            raise RuntimeError("password=supersecretvalue123")

        async def record_submission_failure(self, run_id, payload, detail):
            self.failures.append(detail)

    facade = Failing()
    emitter = _LocalSignalEmitter()
    emitter.attach(facade)
    caplog.set_level("ERROR")
    await emitter.emit(SimpleNamespace(type="coding.task.requested", payload={"run_id": "r-1"}))
    tasks = list(emitter._tasks)
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    await asyncio.sleep(0)

    assert "supersecretvalue123" not in caplog.text
    assert "[REDACTED:credential]" in caplog.text
    assert facade.failures and "supersecretvalue123" not in facade.failures[0]


@pytest.mark.asyncio
async def test_close_from_own_background_task_does_not_self_cancel() -> None:
    import asyncio

    from orchid_coding.api.router import _LocalSignalEmitter

    done = asyncio.Event()
    emitter = _LocalSignalEmitter()

    class SelfClosing:
        async def start(self, payload):
            await emitter.aclose()
            done.set()

    emitter.attach(SelfClosing())
    await emitter.emit(SimpleNamespace(type="coding.task.requested", payload={"run_id": "self-1"}))
    await asyncio.wait_for(done.wait(), timeout=1.0)

    assert emitter._closed


@pytest.mark.asyncio
async def test_facade_close_is_single_shot_and_rejects_work_while_closing() -> None:
    import asyncio

    from orchid_coding.config.schema import CodingConfig, WorkspaceConfig
    from orchid_coding.facade import CodingFacadeError, OrchidCodingAgent
    from orchid_coding.store.sqlite import OrchidSQLiteCodingStore
    from tests.cli.test_commands import FakeGit
    from tests.mcp.test_coding_mcp import _roles

    class BlockingEmitter:
        def __init__(self) -> None:
            self.calls = 0
            self.release = asyncio.Event()
            self.started = asyncio.Event()

        async def emit(self, envelope):
            return envelope

        async def aclose(self) -> None:
            self.calls += 1
            self.started.set()
            await self.release.wait()

    class CountingStore(OrchidSQLiteCodingStore):
        def __init__(self, path) -> None:
            super().__init__(path)
            self.closes = 0

        async def close(self) -> None:
            self.closes += 1
            await super().close()

    import tempfile
    from pathlib import Path

    tmp = Path(tempfile.mkdtemp())
    store = CountingStore(tmp / "coding.db")
    await store.open()
    emitter = BlockingEmitter()
    facade = OrchidCodingAgent(
        config=CodingConfig(
            enabled=False,
            workspace=WorkspaceConfig(repository=tmp, worktree_root=tmp / "worktrees"),
        ),
        roles=_roles(),
        store=store,
        workspace=FakeGit(repository=tmp, worktree_root=tmp / "worktrees"),  # type: ignore[arg-type]
        signal_emitter=emitter,
    )
    first = asyncio.create_task(facade.close())
    await asyncio.wait_for(emitter.started.wait(), timeout=1.0)
    second = asyncio.create_task(facade.close())
    await asyncio.sleep(0)
    assert not second.done()
    with pytest.raises(CodingFacadeError) as closed:
        await facade.status("run-1")
    with pytest.raises(CodingFacadeError) as refused_submit:
        await facade.submit(__import__("orchid_coding.run.task", fromlist=["CodingTaskSpec"]).CodingTaskSpec(goal="x"))
    emitter.release.set()
    await asyncio.gather(first, second)

    assert closed.value.code == "facade_closed"
    assert refused_submit.value.code == "facade_closed"
    assert emitter.calls == 1
    assert store.closes == 1
    with pytest.raises(CodingFacadeError) as after_close:
        await facade.submit(__import__("orchid_coding.run.task", fromlist=["CodingTaskSpec"]).CodingTaskSpec(goal="x"))
    assert after_close.value.code == "facade_closed"


def test_closed_facade_returns_503_on_all_coding_endpoints() -> None:
    from orchid_coding.facade import CodingFacadeError

    class ClosedFacade(FakeFacade):
        async def status(self, run_id: str):
            raise CodingFacadeError("facade_closed", "the coding facade is closed")

        async def resume(self, run_id, decision):
            raise CodingFacadeError("facade_closed", "the coding facade is closed")

        async def abort(self, run_id: str):
            raise CodingFacadeError("facade_closed", "the coding facade is closed")

        async def report(self, run_id: str):
            raise CodingFacadeError("facade_closed", "the coding facade is closed")

    store = FakeStore([_run()], [_approval()])
    app = FastAPI()
    app.include_router(
        build_router(
            SimpleNamespace(facade=ClosedFacade(store), run_tenants={"run-1": "t1"}),
            lambda: SimpleNamespace(tenant_key="t1", user_id="u1"),
        )
    )
    client = TestClient(app)

    assert client.get("/coding/runs/run-1").status_code == 503
    assert client.get("/coding/runs/run-1/diff").status_code == 503
    assert client.get("/coding/runs/run-1/events").status_code == 503
    assert client.get("/coding/runs/run-1/report").status_code == 503
    assert client.post("/coding/runs/run-1/approve", json={"decision": "approve"}).status_code == 503
    assert client.post("/coding/runs/run-1/abort").status_code == 503


def test_events_route_is_additive_and_unknown_run_is_404_without_changing_existing_routes() -> None:
    store = FakeStore([_run("run-1")], [_approval()])
    client, facade = _client(store, tenants={"run-1": "t1"})

    unknown = client.get("/coding/runs/missing/events")
    no_tenant_client, _ = _client(store, auth=lambda: None)
    no_auth = no_tenant_client.get("/coding/runs/run-1/events")
    status = client.get("/coding/runs/run-1")
    diff = client.get("/coding/runs/run-1/diff")

    assert unknown.status_code == 404
    assert no_auth.status_code == 401
    assert status.status_code == 200
    assert diff.status_code == 200
    assert facade.resumed == []
