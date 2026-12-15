"""In-run managed context-write proposal: pause for approval, then apply and journal."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage

from orchid_coding.agents.roles import CodingRole, CodingRoles
from orchid_coding.compat.context_write import plan_context_write
from orchid_coding.config.schema import LimitsConfig, ReviewConfig
from orchid_coding.report import ReportBuilder
from orchid_coding.run.orchestrator import CodingOrchestrator
from orchid_coding.run.pause import PauseManager
from orchid_coding.store import CodingApproval, CodingRun, OrchidSQLiteCodingStore
from tests.run.test_orchestrator import (
    IMPLEMENTER_MODEL,
    FakeApplierFactory,
    FakeClock,
    FakeModelFactory,
    FakeSandbox,
    _context,
    _fail,
    _implementer_json,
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


def _reviewer_roles() -> CodingRoles:
    roles = _roles()
    return CodingRoles(
        planner=roles.planner,
        implementer=roles.implementer,
        verifier=roles.verifier,
        reviewer=CodingRole(
            name="reviewer",
            agent="reviewer-agent",
            model="reviewer-model",
            prompt="You are the reviewer.",
        ),
    )


def _review(decision: str, rationale: str) -> str:
    return json.dumps({"decision": decision, "rationale": rationale})


@pytest.mark.asyncio
async def test_content_or_file_change_after_approval_requires_reapproval(tmp_path: Path) -> None:
    root = _root(tmp_path)
    store = await _store(tmp_path)
    clock = FakeClock(NOW)
    factory = FakeModelFactory(
        {
            IMPLEMENTER_MODEL: [
                AIMessage(content=_context_write_json(content="APPROVED_CONTENT")),
                AIMessage(content=_context_write_json(content="UNREVIEWED_CONTENT")),
                AIMessage(content=_context_write_json(content="UNREVIEWED_CONTENT")),
            ]
        }
    )
    orchestrator = CodingOrchestrator(
        roles=_roles(),
        model_factory=factory,
        store=store,
        sandbox=FakeSandbox([]),
        applier_factory=FakeApplierFactory(),
        pause_manager=PauseManager(store, clock=clock),
        limits=LimitsConfig(),
        clock=clock,
    )
    context = replace(_context(root), tenant_key="tenant-a")
    try:
        first = await orchestrator.execute(_task(1), context)
        approval_a = (await store.list_approvals(RUN_ID))[0]
        assert first.status == "paused"
        await store.decide_approval(approval_a.id, "approve", at=NOW_ISO)
        second = await orchestrator.execute(_task(1), context)
        approvals = await store.list_approvals(RUN_ID)
        edits = await store.list_edits(RUN_ID)
        original = (root / "AGENTS.md").read_text(encoding="utf-8")
        await store.decide_approval(approvals[-1].id, "approve", at=NOW_ISO)
        (root / "AGENTS.md").write_text("# Operator edit\n", encoding="utf-8")
        third = await orchestrator.execute(_task(1), context)
        approvals_after = await store.list_approvals(RUN_ID)
        final_file = (root / "AGENTS.md").read_text(encoding="utf-8")
    finally:
        await store.close()

    assert second.status == "paused"
    assert len(approvals) == 2
    assert "UNREVIEWED_CONTENT" in approvals[-1].request["diff"]
    assert edits == []
    assert "UNREVIEWED_CONTENT" not in original
    assert third.status == "paused"
    assert len(approvals_after) == 3
    assert approvals_after[-1].kind == "agents_md_write"
    assert approvals_after[-1].request["before_sha256"] != approvals[-1].request["before_sha256"]
    assert final_file == "# Operator edit\n"


@pytest.mark.asyncio
async def test_reviewer_sees_context_write_diff_and_outcome_records_it(tmp_path: Path) -> None:
    root = _root(tmp_path)
    store = await _store(tmp_path)
    clock = FakeClock(NOW)
    content_a = _context_write_json(content="FIRST_CONTEXT_RULE")
    content_b = _context_write_json(content="SECOND_CONTEXT_RULE")
    factory = FakeModelFactory(
        {
            IMPLEMENTER_MODEL: [
                AIMessage(content=content_a),
                AIMessage(content=content_a),
                AIMessage(content=content_b),
                AIMessage(content=content_b),
            ],
            "reviewer-model": [
                AIMessage(content=_review("request_changes", "replace with the second rule")),
                AIMessage(content=_review("approve", "looks good")),
            ],
        }
    )
    orchestrator = CodingOrchestrator(
        roles=_reviewer_roles(),
        model_factory=factory,
        store=store,
        sandbox=FakeSandbox([_ok()]),
        applier_factory=FakeApplierFactory(),
        pause_manager=PauseManager(store, clock=clock),
        limits=LimitsConfig(),
        clock=clock,
        review_config=ReviewConfig(mode="always"),
    )
    context = replace(_context(root), tenant_key="tenant-a")
    try:
        first = await orchestrator.execute(_task(1), context)
        approval_a = (await store.list_approvals(RUN_ID))[0]
        await store.decide_approval(approval_a.id, "approve", at=NOW_ISO)
        second = await orchestrator.execute(_task(1), context)
        approval_b = (await store.list_approvals(RUN_ID))[-1]
        await store.decide_approval(approval_b.id, "approve", at=NOW_ISO)
        committed = await orchestrator.execute(_task(1), context)
        edits = await store.list_edits(RUN_ID)
        reviewer_messages = [
            "\n".join(str(message.content) for message in call) for call in factory.calls("reviewer-model")
        ]
    finally:
        await store.close()

    assert first.status == "paused"
    assert second.status == "paused"
    assert committed.status == "committed"
    assert len(edits) == 2
    assert all(edit.op == "context_write" for edit in edits)
    payload_edits = committed.payload["edits"]
    assert [edit["op"] for edit in payload_edits] == ["context_write"]
    assert "SECOND_CONTEXT_RULE" in payload_edits[0]["new_text"]
    assert len(reviewer_messages) == 2
    assert "FIRST_CONTEXT_RULE" in reviewer_messages[0]
    assert "SECOND_CONTEXT_RULE" in reviewer_messages[1]
    assert "SECOND_CONTEXT_RULE" in (root / "AGENTS.md").read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_resume_applies_approved_context_write_even_when_model_omits_it(tmp_path: Path) -> None:
    root = _root(tmp_path)
    store = await _store(tmp_path)
    clock = FakeClock(NOW)
    long_content = "A" * 5000
    factory = FakeModelFactory(
        {
            IMPLEMENTER_MODEL: [
                AIMessage(content=_context_write_json(content=long_content)),
                AIMessage(content=_implementer_json()),
            ]
        }
    )
    orchestrator = CodingOrchestrator(
        roles=_roles(),
        model_factory=factory,
        store=store,
        sandbox=FakeSandbox([_ok()]),
        applier_factory=FakeApplierFactory(),
        pause_manager=PauseManager(store, clock=clock),
        limits=LimitsConfig(max_attempts_per_task=1),
        clock=clock,
    )
    context = replace(_context(root), tenant_key="tenant-a")
    try:
        first = await orchestrator.execute(_task(1), context)
        approval = (await store.list_approvals(RUN_ID))[0]
        await store.decide_approval(approval.id, "approve", at=NOW_ISO)
        # Resume returns no context_write at all; the approved write must still apply.
        second = await orchestrator.execute(_task(1), context)
        written = (root / "AGENTS.md").read_text(encoding="utf-8")
        edits = await store.list_edits(RUN_ID)
    finally:
        await store.close()

    assert first.status == "paused"
    assert second.status == "committed"
    assert long_content in written
    assert edits[0].op == "context_write"
    payload = second.payload["edits"]
    assert payload[0]["op"] == "context_write"
    assert len(payload[0]["new_text"]) < len(long_content)


@pytest.mark.asyncio
async def test_approved_context_write_is_idempotent_across_retry_attempts(tmp_path: Path) -> None:
    root = _root(tmp_path)
    store = await _store(tmp_path)
    clock = FakeClock(NOW)
    factory = FakeModelFactory(
        {
            IMPLEMENTER_MODEL: [
                AIMessage(content=_context_write_json(content="RETRY_SAFE_RULE")),
                AIMessage(content=_implementer_json()),
                AIMessage(content=_implementer_json()),
            ]
        }
    )
    orchestrator = CodingOrchestrator(
        roles=_roles(),
        model_factory=factory,
        store=store,
        sandbox=FakeSandbox([_fail(), _ok()]),
        applier_factory=FakeApplierFactory(),
        pause_manager=PauseManager(store, clock=clock),
        limits=LimitsConfig(max_attempts_per_task=2),
        clock=clock,
    )
    context = replace(_context(root), tenant_key="tenant-a")
    try:
        first = await orchestrator.execute(_task(1), context)
        approval = (await store.list_approvals(RUN_ID))[0]
        await store.decide_approval(approval.id, "approve", at=NOW_ISO)
        second = await orchestrator.execute(_task(1), context)
        edits = await store.list_edits(RUN_ID)
    finally:
        await store.close()

    assert first.status == "paused"
    assert second.status == "committed"
    assert "RETRY_SAFE_RULE" in (root / "AGENTS.md").read_text(encoding="utf-8")
    assert len([edit for edit in edits if edit.op == "context_write"]) == 1


@pytest.mark.asyncio
async def test_response_content_must_match_the_approved_stored_content(tmp_path: Path) -> None:
    root = _root(tmp_path)
    store = await _store(tmp_path)
    clock = FakeClock(NOW)
    proposal = plan_context_write(root, "AGENTS.md", "ORIGINAL_SECRET_CONTENT", run_id=RUN_ID)
    task = _task(1)
    approval = await store.create_approval(
        CodingApproval(
            id="approval-1",
            run_id=RUN_ID,
            task_id=task.id,
            kind="agents_md_write",
            request={
                "kind": "agents_md_write",
                "summary": "write",
                "risk": "high",
                "path": "AGENTS.md",
                "diff": proposal.diff,
                "before_sha256": proposal.before_sha256,
                "after_sha256": proposal.after_sha256,
                "context_content": "REDACTED_CONTENT",
            },
            created_at=NOW_ISO,
        )
    )
    await store.decide_approval(approval.id, "approve", at=NOW_ISO)
    factory = FakeModelFactory(
        {IMPLEMENTER_MODEL: [AIMessage(content=_context_write_json(content="ORIGINAL_SECRET_CONTENT"))]}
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
        outcome = await orchestrator.execute(task, replace(_context(root), tenant_key="tenant-a"))
        edits = await store.list_edits(RUN_ID)
        written = (root / "AGENTS.md").read_text(encoding="utf-8")
    finally:
        await store.close()

    assert outcome.status == "paused"
    assert edits == []
    assert "ORIGINAL_SECRET_CONTENT" not in written


@pytest.mark.asyncio
async def test_omitted_resume_fails_closed_on_approval_without_stored_content(tmp_path: Path) -> None:
    root = _root(tmp_path)
    store = await _store(tmp_path)
    clock = FakeClock(NOW)
    proposal = plan_context_write(root, "AGENTS.md", "LEGACY_RULE", run_id=RUN_ID)
    task = _task(1)
    approval = await store.create_approval(
        CodingApproval(
            id="legacy-approval",
            run_id=RUN_ID,
            task_id=task.id,
            kind="agents_md_write",
            request={
                "kind": "agents_md_write",
                "summary": "legacy write",
                "risk": "high",
                "path": "AGENTS.md",
                "diff": proposal.diff,
                "before_sha256": proposal.before_sha256,
                "after_sha256": proposal.after_sha256,
            },
            created_at=NOW_ISO,
        )
    )
    await store.decide_approval(approval.id, "approve", at=NOW_ISO)
    factory = FakeModelFactory({IMPLEMENTER_MODEL: [AIMessage(content=_implementer_json())]})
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
        outcome = await orchestrator.execute(task, replace(_context(root), tenant_key="tenant-a"))
        edits = await store.list_edits(RUN_ID)
        written = (root / "AGENTS.md").read_text(encoding="utf-8")
    finally:
        await store.close()

    assert outcome.status == "paused"
    assert edits == []
    assert "LEGACY_RULE" not in written
