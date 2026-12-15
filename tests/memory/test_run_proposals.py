"""In-run explicit memory proposals: orchestrator persists, audits, and respects disabled config."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage
from orchid_ai.decision import StubDecisionModel

from orchid_coding.config.schema import LimitsConfig, PromotionConfig
from orchid_coding.memory import MemoryPromotionEvaluator
from orchid_coding.run.orchestrator import CodingOrchestrator
from orchid_coding.store import CodingRun, OrchidSQLiteCodingStore
from tests.run.test_orchestrator import (
    IMPLEMENTER_MODEL,
    FakeApplierFactory,
    FakeClock,
    FakeModelFactory,
    FakeSandbox,
    _context,
    _implementer_json,
    _ok,
    _roles,
    _task,
)

NOW = datetime(2026, 12, 15, 10, 0, tzinfo=UTC)
NOW_ISO = NOW.isoformat()
RUN_ID = "run-1"


def _proposal_json() -> str:
    payload = json.loads(_implementer_json())
    payload["memory_proposals"] = [
        {
            "kind": "convention",
            "statement": "The repository builds with make -C workspace-py.",
            "evidence": [{"kind": "path", "value": "Makefile"}],
            "source_scope": "run",
            "proposed_scope": "tenant",
            "confidence": 0.9,
        }
    ]
    return json.dumps(payload)


def _evaluator(scope: str = "tenant", score: float = 3.0) -> MemoryPromotionEvaluator:
    return MemoryPromotionEvaluator(
        StubDecisionModel(answers={"memory_promotion": {"score": score}, "promotion_scope": {"choice": scope}})
    )


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "repository"
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.py").write_text("def build():\n    return 0\n", encoding="utf-8")
    return root


async def _store(tmp_path: Path) -> OrchidSQLiteCodingStore:
    store = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    await store.open()
    await store.create_run(
        CodingRun(
            id=RUN_ID,
            goal="Learn",
            status="running",
            workspace_path=str(tmp_path / "repository"),
            created_at=NOW_ISO,
            updated_at=NOW_ISO,
            tenant_key="tenant-a",
        )
    )
    return store


@pytest.mark.asyncio
async def test_an_in_run_memory_proposal_is_evaluated_and_persisted(tmp_path: Path) -> None:
    root = _root(tmp_path)
    store = await _store(tmp_path)
    factory = FakeModelFactory({IMPLEMENTER_MODEL: [AIMessage(content=_proposal_json())]})
    orchestrator = CodingOrchestrator(
        roles=_roles(),
        model_factory=factory,
        store=store,
        sandbox=FakeSandbox([_ok()]),
        applier_factory=FakeApplierFactory(),
        limits=LimitsConfig(),
        clock=FakeClock(),
        promotion_config=PromotionConfig(enabled=True),
        memory_evaluator=_evaluator(),
    )
    try:
        outcome = await orchestrator.execute(_task(1), replace(_context(root), tenant_key="tenant-a"))
        items = await store.list_memory(tenant_key="tenant-a")
        decisions = await store.list_decisions(RUN_ID)
        usage = await store.usage_windows(run_id=RUN_ID)
    finally:
        await store.close()

    assert outcome.status == "committed"
    assert len(items) == 1 and items[0].statement == "The repository builds with make -C workspace-py."
    assert items[0].status == "active"
    assert any(decision.point == "memory_promotion" for decision in decisions)
    assert any(decision.point == "memory_gate" for decision in decisions)
    assert any(decision.point == "memory_proposal" for decision in decisions)
    assert any(row.role == "memory_promotion" for row in usage)


@pytest.mark.asyncio
async def test_proposals_are_audited_and_ignored_when_promotion_is_disabled(tmp_path: Path) -> None:
    root = _root(tmp_path)
    store = await _store(tmp_path)
    factory = FakeModelFactory({IMPLEMENTER_MODEL: [AIMessage(content=_proposal_json())]})
    orchestrator = CodingOrchestrator(
        roles=_roles(),
        model_factory=factory,
        store=store,
        sandbox=FakeSandbox([_ok()]),
        applier_factory=FakeApplierFactory(),
        limits=LimitsConfig(),
        clock=FakeClock(),
    )
    try:
        outcome = await orchestrator.execute(_task(1), replace(_context(root), tenant_key="tenant-a"))
        items = await store.list_memory(tenant_key="tenant-a")
        decisions = await store.list_decisions(RUN_ID)
    finally:
        await store.close()

    assert outcome.status == "committed"
    assert items == []
    note = [decision for decision in decisions if decision.point == "memory_proposal"]
    assert len(note) == 1
    assert json.loads(note[0].outcome)["status"] == "ignored"


def _proposals_payload(count: int, *, statement: str = "The repository builds with make.") -> str:
    payload = json.loads(_implementer_json())
    payload["memory_proposals"] = [
        {
            "kind": "convention",
            "statement": f"{statement} #{index}" if count > 1 else statement,
            "evidence": [{"kind": "path", "value": f"Makefile-{index}"}],
            "source_scope": "run",
            "proposed_scope": "global",
            "confidence": 0.9,
        }
        for index in range(count)
    ]
    return json.dumps(payload)


@pytest.mark.asyncio
async def test_repeated_in_run_proposals_do_not_create_duplicate_pending_rows(tmp_path: Path) -> None:
    root = _root(tmp_path)
    store = await _store(tmp_path)
    factory = FakeModelFactory({IMPLEMENTER_MODEL: [AIMessage(content=_proposals_payload(1)) for _ in range(2)]})
    orchestrator = CodingOrchestrator(
        roles=_roles(),
        model_factory=factory,
        store=store,
        sandbox=FakeSandbox([_ok(), _ok()]),
        applier_factory=FakeApplierFactory(),
        limits=LimitsConfig(),
        clock=FakeClock(),
        promotion_config=PromotionConfig(enabled=True, scope_ceiling="global"),
        memory_evaluator=_evaluator("global"),
    )
    try:
        first = await orchestrator.execute(_task(1), replace(_context(root), tenant_key="tenant-a"))
        second = await orchestrator.execute(_task(2), replace(_context(root), tenant_key="tenant-a"))
        items = await store.list_memory()
        decisions = await store.list_decisions(RUN_ID)
    finally:
        await store.close()

    assert first.status == "committed" and second.status == "committed"
    assert len(items) == 1 and items[0].status == "proposed"
    assert len([item for item in decisions if item.point == "memory_promotion"]) == 1


@pytest.mark.asyncio
async def test_memory_proposal_evaluation_uses_the_task_call_budget(tmp_path: Path) -> None:
    root = _root(tmp_path)
    store = await _store(tmp_path)
    factory = FakeModelFactory({IMPLEMENTER_MODEL: [AIMessage(content=_proposals_payload(3))]})
    evaluator = _evaluator("tenant", 4.0)
    orchestrator = CodingOrchestrator(
        roles=_roles(),
        model_factory=factory,
        store=store,
        sandbox=FakeSandbox([_ok()]),
        applier_factory=FakeApplierFactory(),
        limits=LimitsConfig(max_llm_calls_per_task=2),
        clock=FakeClock(),
        promotion_config=PromotionConfig(enabled=True),
        memory_evaluator=evaluator,
    )
    try:
        outcome = await orchestrator.execute(_task(1), replace(_context(root), tenant_key="tenant-a"))
        items = await store.list_memory()
        decisions = await store.list_decisions(RUN_ID)
    finally:
        await store.close()

    assert outcome.status == "committed"
    assert len(items) == 1
    assert len([item for item in decisions if item.point == "memory_promotion"]) == 1
    ignored = [
        json.loads(item.outcome)
        for item in decisions
        if item.point == "memory_proposal" and json.loads(item.outcome).get("status") == "ignored"
    ]
    assert ignored and ignored[0]["reason"] == "call_ceiling"


@pytest.mark.asyncio
async def test_in_run_proposal_without_evaluator_is_audited_with_typed_code(tmp_path: Path) -> None:
    root = _root(tmp_path)
    store = await _store(tmp_path)
    factory = FakeModelFactory({IMPLEMENTER_MODEL: [AIMessage(content=_proposal_json())]})
    orchestrator = CodingOrchestrator(
        roles=_roles(),
        model_factory=factory,
        store=store,
        sandbox=FakeSandbox([_ok()]),
        applier_factory=FakeApplierFactory(),
        limits=LimitsConfig(),
        clock=FakeClock(),
        promotion_config=PromotionConfig(enabled=True),
    )
    try:
        outcome = await orchestrator.execute(_task(1), replace(_context(root), tenant_key="tenant-a"))
        items = await store.list_memory()
        decisions = await store.list_decisions(RUN_ID)
    finally:
        await store.close()

    assert outcome.status == "committed"
    assert items == []
    rejected = [
        json.loads(item.outcome)
        for item in decisions
        if item.point == "memory_proposal" and json.loads(item.outcome).get("status") == "rejected"
    ]
    assert rejected and rejected[0]["code"] == "promotion_invalid"


@pytest.mark.asyncio
async def test_model_supplied_evidence_run_ids_are_stamped_as_the_current_run(tmp_path: Path) -> None:
    root = _root(tmp_path)
    store = await _store(tmp_path)
    payload = json.loads(_proposal_json())
    payload["memory_proposals"][0]["evidence"][0]["run_id"] = "foreign-run"
    factory = FakeModelFactory({IMPLEMENTER_MODEL: [AIMessage(content=json.dumps(payload))]})
    orchestrator = CodingOrchestrator(
        roles=_roles(),
        model_factory=factory,
        store=store,
        sandbox=FakeSandbox([_ok()]),
        applier_factory=FakeApplierFactory(),
        limits=LimitsConfig(),
        clock=FakeClock(),
        promotion_config=PromotionConfig(enabled=True),
        memory_evaluator=_evaluator(),
    )
    try:
        first = await orchestrator.execute(_task(1), replace(_context(root), tenant_key="tenant-a"))
        items = await store.list_memory(tenant_key="tenant-a")
    finally:
        await store.close()

    assert first.status == "committed"
    assert len(items) == 1
    assert items[0].provenance == (RUN_ID,)
    assert items[0].evidence[0]["run_id"] == RUN_ID


@pytest.mark.asyncio
async def test_missing_evaluator_does_not_consume_the_task_call_budget(tmp_path: Path) -> None:
    root = _root(tmp_path)
    store = await _store(tmp_path)
    factory = FakeModelFactory({IMPLEMENTER_MODEL: [AIMessage(content=_proposal_json())]})
    orchestrator = CodingOrchestrator(
        roles=_roles(),
        model_factory=factory,
        store=store,
        sandbox=FakeSandbox([_ok()]),
        applier_factory=FakeApplierFactory(),
        limits=LimitsConfig(max_llm_calls_per_task=1),
        clock=FakeClock(),
        promotion_config=PromotionConfig(enabled=True),
    )
    try:
        outcome = await orchestrator.execute(_task(1), replace(_context(root), tenant_key="tenant-a"))
        decisions = await store.list_decisions(RUN_ID)
        items = await store.list_memory()
    finally:
        await store.close()

    assert outcome.status == "committed"
    assert items == []
    notes = [json.loads(item.outcome) for item in decisions if item.point == "memory_proposal"]
    assert notes and notes[0]["code"] == "promotion_invalid"
    assert all(note.get("reason") != "call_ceiling" for note in notes)
