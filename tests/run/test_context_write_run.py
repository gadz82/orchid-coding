"""In-run managed context-write proposal: pause for approval, then apply and journal."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage

from orchid_coding.config.schema import LimitsConfig
from orchid_coding.report import ReportBuilder
from orchid_coding.run.orchestrator import CodingOrchestrator
from orchid_coding.run.pause import PauseManager
from orchid_coding.store import CodingRun, OrchidSQLiteCodingStore
from tests.run.test_orchestrator import (
    IMPLEMENTER_MODEL,
    FakeApplierFactory,
    FakeClock,
    FakeModelFactory,
    FakeSandbox,
    _context,
    _ok,
    _roles,
    _task,
)

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
NOW_ISO = NOW.isoformat()
RUN_ID = "run-1"


def _context_write_json(path: str = "AGENTS.md", content: str = "Run pytest -q before committing.") -> str:
    return json.dumps({"edits": [], "context_write": {"path": path, "content": content}})


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "repository"
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.py").write_text("def build():\n    return 0\n", encoding="utf-8")
    (root / "AGENTS.md").write_text("# Repository guidance\n", encoding="utf-8")
    return root


async def _store(tmp_path: Path) -> OrchidSQLiteCodingStore:
    store = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    await store.open()
    await store.create_run(
        CodingRun(
            id=RUN_ID,
            goal="Document conventions",
            status="running",
            workspace_path=str(tmp_path / "repository"),
            created_at=NOW_ISO,
            updated_at=NOW_ISO,
            tenant_key="tenant-a",
        )
    )
    return store


@pytest.mark.asyncio
async def test_context_write_pauses_for_high_risk_approval_then_applies_on_resume(tmp_path: Path) -> None:
    root = _root(tmp_path)
    store = await _store(tmp_path)
    clock = FakeClock(NOW)
    factory = FakeModelFactory({IMPLEMENTER_MODEL: [AIMessage(content=_context_write_json()) for _ in range(2)]})
    orchestrator = CodingOrchestrator(
        roles=_roles(),
        model_factory=factory,
        store=store,
        sandbox=FakeSandbox([_ok()]),
        applier_factory=FakeApplierFactory(),
        pause_manager=PauseManager(store, clock=clock),
        limits=LimitsConfig(),
        clock=clock,
    )
    context = replace(_context(root), tenant_key="tenant-a")
    try:
        paused = await orchestrator.execute(_task(1), context)
        approvals = await store.list_approvals(RUN_ID)
        assert paused.status == "paused"
        assert len(approvals) == 1
        approval = approvals[0]
        assert approval.kind == "agents_md_write"
        assert approval.request["path"] == "AGENTS.md"
        assert approval.request["risk"] == "high"
        assert "Run pytest -q before committing." in approval.request["diff"]
        await store.decide_approval(approval.id, "approve", at=NOW_ISO, feedback="approved")

        committed = await orchestrator.execute(_task(1), context)
        written = (root / "AGENTS.md").read_text(encoding="utf-8")
        edits = await store.list_edits(RUN_ID)
        decisions = await store.list_decisions(RUN_ID)
        report = await ReportBuilder(clock=lambda: NOW).build(store, RUN_ID)
    finally:
        await store.close()

    assert committed.status == "committed"
    assert "Run pytest -q before committing." in written
    assert "<!-- ORCHID-CODING:BEGIN -->" in written
    assert [edit.op for edit in edits] == ["context_write"]
    assert edits[0].path == "AGENTS.md"
    assert any(decision.point == "context_write" for decision in decisions)
    assert report.counters.context_writes == 1


@pytest.mark.asyncio
async def test_context_write_planning_refusal_is_a_task_failure_not_a_write(tmp_path: Path) -> None:
    root = _root(tmp_path)
    store = await _store(tmp_path)
    clock = FakeClock(NOW)
    factory = FakeModelFactory(
        {IMPLEMENTER_MODEL: [AIMessage(content=_context_write_json(path=".knowledge/AGENTS.md"))]}
    )
    orchestrator = CodingOrchestrator(
        roles=_roles(),
        model_factory=factory,
        store=store,
        sandbox=FakeSandbox([]),
        applier_factory=FakeApplierFactory(),
        pause_manager=PauseManager(store, clock=clock),
        limits=LimitsConfig(max_attempts_per_task=1),
        clock=clock,
    )
    try:
        outcome = await orchestrator.execute(_task(1), replace(_context(root), tenant_key="tenant-a"))
        edits = await store.list_edits(RUN_ID)
        approvals = await store.list_approvals(RUN_ID)
    finally:
        await store.close()

    assert outcome.status in {"paused", "failed"}
    assert edits == []
    assert all(approval.kind != "agents_md_write" for approval in approvals)
    assert not (root / ".knowledge").exists()
