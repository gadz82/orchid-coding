"""Managed context-file writes: dry-run planning, approval and reporting."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from orchid_coding.compat.context_write import (
    BEGIN_MARKER,
    END_MARKER,
    ContextWriteError,
    apply_context_write,
    plan_context_write,
)
from orchid_coding.report import ReportBuilder
from orchid_coding.store import CodingApproval, CodingRun, OrchidSQLiteCodingStore

NOW = "2026-12-14T10:00:00+00:00"
RUN_ID = "run-1"
TASK_ID = "run-1-task-001"


def _approval(
    *,
    decision: str | None = "approve",
    kind: str = "agents_md_write",
    risk: str = "high",
    path: str = "AGENTS.md",
) -> CodingApproval:
    return CodingApproval(
        id="approval-1",
        run_id=RUN_ID,
        task_id=TASK_ID,
        kind=kind,
        request={"summary": "write the agent instructions", "risk": risk, "path": path},
        created_at=NOW,
        decision=decision,
    )


def _run() -> CodingRun:
    return CodingRun(
        id=RUN_ID,
        goal="Update instructions",
        status="running",
        workspace_path="/worktrees/run-1",
        created_at=NOW,
        updated_at=NOW,
    )


def test_planning_appends_a_managed_block_without_writing(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    root.mkdir()
    target = root / "AGENTS.md"
    target.write_text("existing rule\n", encoding="utf-8")

    proposal = plan_context_write(root, "AGENTS.md", "new managed rule")

    assert target.read_text(encoding="utf-8") == "existing rule\n"
    assert proposal.changed is True
    assert BEGIN_MARKER in proposal.after
    assert END_MARKER in proposal.after
    assert "existing rule" in proposal.after
    assert "new managed rule" in proposal.after
    assert "--- a/AGENTS.md" in proposal.diff
    assert "+++ b/AGENTS.md" in proposal.diff


def test_planning_replaces_only_the_managed_block(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    root.mkdir()
    target = root / "AGENTS.md"
    target.write_text(
        f"before\n\n{BEGIN_MARKER}\nold managed\n{END_MARKER}\n\nafter\n",
        encoding="utf-8",
    )

    proposal = plan_context_write(root, "AGENTS.md", "new managed")

    assert "before" in proposal.after
    assert "after" in proposal.after
    assert "new managed" in proposal.after
    assert "old managed" not in proposal.after
    assert proposal.after.count(BEGIN_MARKER) == 1
    assert proposal.after.count(END_MARKER) == 1


def test_an_unbalanced_managed_block_is_refused(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    root.mkdir()
    (root / "AGENTS.md").write_text(f"{BEGIN_MARKER}\nold\n", encoding="utf-8")

    with pytest.raises(ContextWriteError) as caught:
        plan_context_write(root, "AGENTS.md", "new")

    assert "unbalanced" in str(caught.value)


@pytest.mark.asyncio
async def test_applying_requires_a_high_risk_agents_md_write_approval(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    root.mkdir()
    proposal = plan_context_write(root, "AGENTS.md", "managed")

    with pytest.raises(ContextWriteError) as missing:
        await apply_context_write(proposal, approval=None)
    with pytest.raises(ContextWriteError) as wrong_kind:
        await apply_context_write(proposal, approval=_approval(kind="edit"))
    with pytest.raises(ContextWriteError) as low_risk:
        await apply_context_write(proposal, approval=_approval(risk="medium"))
    with pytest.raises(ContextWriteError) as rejected:
        await apply_context_write(proposal, approval=_approval(decision="reject"))
    with pytest.raises(ContextWriteError) as mismatch:
        await apply_context_write(proposal, approval=_approval(path="SKILL.md"))
    with pytest.raises(ContextWriteError) as no_risk:
        await apply_context_write(proposal, approval=_approval(risk=""))

    assert missing.value.code == "context_write_approval_required"
    assert wrong_kind.value.code == "context_write_approval_required"
    assert low_risk.value.code == "context_write_approval_required"
    assert no_risk.value.code == "context_write_approval_required"
    assert rejected.value.code == "context_write_approval_denied"
    assert mismatch.value.code == "context_write_approval_mismatch"
    assert not (root / "AGENTS.md").exists()


@pytest.mark.asyncio
async def test_applying_writes_the_file_and_journals_a_context_edit(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    root.mkdir()
    store = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    await store.open()
    try:
        await store.create_run(_run())
        proposal = plan_context_write(root, "AGENTS.md", "managed")
        result = await apply_context_write(
            proposal,
            approval=_approval(),
            store=store,
            at=NOW,
        )
        edits = await store.list_edits(RUN_ID)
        report = await ReportBuilder(clock=lambda: datetime(2026, 12, 14, 12, 0, tzinfo=UTC)).build(store, RUN_ID)
    finally:
        await store.close()

    assert result.applied is True
    assert (root / "AGENTS.md").read_text(encoding="utf-8") == proposal.after
    assert len(edits) == 1
    assert edits[0].op == "context_write"
    assert edits[0].path == "AGENTS.md"
    assert edits[0].author == "agent"
    assert report.counters.context_writes == 1
    assert report.summary["edits"] == []
    assert report.summary["context_changes"][0]["path"] == "AGENTS.md"
    edits_section, context_section = report.markdown.split("## Context changes", 1)
    assert "(no edits recorded)" in edits_section
    assert "| AGENTS.md |" in context_section


@pytest.mark.asyncio
async def test_a_second_apply_is_a_no_op(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    root.mkdir()
    first = plan_context_write(root, "AGENTS.md", "managed")
    await apply_context_write(first, approval=_approval())
    second = plan_context_write(root, "AGENTS.md", "managed")

    result = await apply_context_write(second, approval=_approval())

    assert second.changed is False
    assert result.applied is False
    assert "managed" in (root / "AGENTS.md").read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_apply_refuses_a_file_that_changed_after_planning(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    root.mkdir()
    target = root / "AGENTS.md"
    target.write_text("original\n", encoding="utf-8")
    proposal = plan_context_write(root, "AGENTS.md", "managed")
    target.write_text("changed by the operator\n", encoding="utf-8")

    with pytest.raises(ContextWriteError) as caught:
        await apply_context_write(proposal, approval=_approval())

    assert caught.value.code == "context_write_stale"
    assert target.read_text(encoding="utf-8") == "changed by the operator\n"


def test_targets_outside_the_repository_or_reserved_directories_are_refused(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    root.mkdir()
    (root / ".knowledge").mkdir()

    with pytest.raises(ContextWriteError) as outside:
        plan_context_write(root, "../outside/AGENTS.md", "managed")
    with pytest.raises(ContextWriteError) as reserved:
        plan_context_write(root, ".knowledge/AGENTS.md", "managed")
    with pytest.raises(ContextWriteError) as not_context:
        plan_context_write(root, "notes.md", "managed")

    assert outside.value.code == "context_write_out_of_scope"
    assert reserved.value.code == "context_write_reserved"
    assert not_context.value.code == "context_write_invalid"


def test_a_skill_write_requires_the_workspace_management_flag(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    root.mkdir()

    with pytest.raises(ContextWriteError) as refused:
        plan_context_write(root, "SKILL.md", "managed")

    proposal = plan_context_write(
        root,
        "SKILL.md",
        "managed",
        allow_skill_workspace_management=True,
    )

    assert refused.value.code == "context_write_skill_management_refused"
    assert "managed" in proposal.after


def test_content_markers_are_refused(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    root.mkdir()

    with pytest.raises(ContextWriteError) as caught:
        plan_context_write(root, "AGENTS.md", f"bad {BEGIN_MARKER}")

    assert "must not contain managed markers" in str(caught.value)
