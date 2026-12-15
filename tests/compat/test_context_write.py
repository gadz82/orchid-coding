"""Managed context-file writes: dry-run planning, approval and reporting."""

from __future__ import annotations

import stat
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from orchid_coding.agents.roles import CodingRole, CodingRoles
from orchid_coding.compat.context_write import (
    BEGIN_MARKER,
    END_MARKER,
    ContextWriteError,
    apply_context_write,
    plan_context_write,
)
from orchid_coding.config.schema import CodingConfig, CompatConfig, RoleConfig, RolesConfig, WorkspaceConfig
from orchid_coding.facade import CodingFacadeError, OrchidCodingAgent
from orchid_coding.report import ReportBuilder
from orchid_coding.run.pause import (
    CodingApprovalDecision,
    CodingApprovalRequest,
    PauseManager,
)
from orchid_coding.store import CodingApproval, CodingEdit, CodingRun, OrchidSQLiteCodingStore
from orchid_coding.workspace import WorkspaceGit

NOW = "2026-12-14T10:00:00+00:00"
RUN_ID = "run-1"
TASK_ID = "run-1-task-001"


class FixedClock:
    def now(self) -> datetime:
        return datetime(2026, 12, 14, 10, 0, tzinfo=UTC)


def _approval(
    proposal=None,
    *,
    decision: str | None = "approve",
    kind: str = "agents_md_write",
    risk: str = "high",
    path: str | None = "AGENTS.md",
    run_id: str = RUN_ID,
    decided_at: str | None = NOW,
) -> CodingApproval:
    request = {
        "summary": "write the agent instructions",
        "risk": risk,
        "path": path,
        "before_sha256": proposal.before_sha256 if proposal is not None else "a" * 64,
        "after_sha256": proposal.after_sha256 if proposal is not None else "b" * 64,
        "context_content": "managed",
    }
    return CodingApproval(
        id="approval-1",
        run_id=run_id,
        task_id=TASK_ID,
        kind=kind,
        request=request,
        created_at=NOW,
        decision=decision,
        decided_at=decided_at,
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


def _plan(root: Path, content: str = "managed", path: str = "AGENTS.md", **kwargs: object):
    return plan_context_write(root, path, content, run_id=RUN_ID, **kwargs)


def test_planning_appends_a_managed_block_without_writing(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    root.mkdir()
    target = root / "AGENTS.md"
    target.write_text("existing rule\n", encoding="utf-8")

    proposal = _plan(root, "new managed rule")

    assert target.read_text(encoding="utf-8") == "existing rule\n"
    assert proposal.run_id == RUN_ID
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

    proposal = _plan(root, "new managed")

    assert "before" in proposal.after
    assert "after" in proposal.after
    assert "new managed" in proposal.after
    assert "old managed" not in proposal.after
    assert proposal.after.count(BEGIN_MARKER) == 1
    assert proposal.after.count(END_MARKER) == 1


@pytest.mark.asyncio
async def test_crlf_outside_the_block_is_preserved(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    root.mkdir()
    target = root / "AGENTS.md"
    original = b"# Rules\r\n\r\nKeep CRLF.\r\n"
    target.write_bytes(original)

    proposal = _plan(root, "managed")
    result = await apply_context_write(proposal, approval=_approval(proposal))

    raw = target.read_bytes()
    assert result.applied is True
    assert raw.startswith(original)
    assert raw.count(b"CRLF") == 1


def test_reversed_or_repeated_markers_are_refused(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    root.mkdir()
    target = root / "AGENTS.md"
    target.write_text(f"{END_MARKER}\nold\n{BEGIN_MARKER}\n", encoding="utf-8")

    with pytest.raises(ContextWriteError) as reversed_markers:
        _plan(root)

    target.write_text(f"{BEGIN_MARKER}\none\n{END_MARKER}\n{BEGIN_MARKER}\ntwo\n{END_MARKER}\n", encoding="utf-8")
    with pytest.raises(ContextWriteError) as repeated:
        _plan(root)

    assert "unbalanced" in str(reversed_markers.value)
    assert "repeated" in str(repeated.value)


@pytest.mark.asyncio
async def test_applying_requires_a_high_risk_agents_md_write_approval(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    root.mkdir()
    proposal = _plan(root)

    with pytest.raises(ContextWriteError) as missing:
        await apply_context_write(proposal, approval=None)
    with pytest.raises(ContextWriteError) as wrong_kind:
        await apply_context_write(proposal, approval=_approval(proposal, kind="edit"))
    with pytest.raises(ContextWriteError) as low_risk:
        await apply_context_write(proposal, approval=_approval(proposal, risk="medium"))
    with pytest.raises(ContextWriteError) as rejected:
        await apply_context_write(proposal, approval=_approval(proposal, decision="reject"))
    with pytest.raises(ContextWriteError) as pending:
        await apply_context_write(proposal, approval=_approval(proposal, decided_at=None))
    with pytest.raises(ContextWriteError) as mismatch:
        await apply_context_write(proposal, approval=_approval(proposal, path="SKILL.md"))
    with pytest.raises(ContextWriteError) as missing_path:
        await apply_context_write(proposal, approval=_approval(proposal, path=None))
    with pytest.raises(ContextWriteError) as other_run:
        await apply_context_write(proposal, approval=_approval(proposal, run_id="run-2"))
    with pytest.raises(ContextWriteError) as no_risk:
        await apply_context_write(proposal, approval=_approval(proposal, risk=""))

    assert missing.value.code == "context_write_approval_required"
    assert wrong_kind.value.code == "context_write_approval_required"
    assert low_risk.value.code == "context_write_approval_required"
    assert no_risk.value.code == "context_write_approval_required"
    assert rejected.value.code == "context_write_approval_denied"
    assert pending.value.code == "context_write_approval_denied"
    assert mismatch.value.code == "context_write_approval_mismatch"
    assert missing_path.value.code == "context_write_approval_mismatch"
    assert other_run.value.code == "context_write_approval_mismatch"
    assert not (root / "AGENTS.md").exists()


@pytest.mark.asyncio
async def test_applying_writes_the_file_and_journals_a_context_edit(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    root.mkdir()
    store = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    await store.open()
    try:
        await store.create_run(_run())
        proposal = _plan(root)
        result = await apply_context_write(
            proposal,
            approval=_approval(proposal),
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
    assert report.counters.edits_applied == 0
    assert report.summary["edits"] == []
    assert report.summary["context_changes"][0]["path"] == "AGENTS.md"
    edits_section, context_section = report.markdown.split("## Context changes", 1)
    assert "(no edits recorded)" in edits_section
    assert "| AGENTS.md |" in context_section


@pytest.mark.asyncio
async def test_a_pause_manager_approval_is_bound_to_the_proposal(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    root.mkdir()
    store = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    await store.open()
    try:
        run = await store.create_run(_run())
        proposal = _plan(root)
        manager = PauseManager(store, clock=FixedClock())
        outcome = await manager.pause(
            run,
            CodingApprovalRequest(
                run_id=RUN_ID,
                task_id=TASK_ID,
                kind="agents_md_write",
                summary="write AGENTS.md",
                diff=proposal.diff,
                risk="high",
                path="AGENTS.md",
                before_sha256=proposal.before_sha256,
                after_sha256=proposal.after_sha256,
                context_content="managed",
            ),
        )
        assert outcome.approval is not None
        decided = await manager.decide(
            RUN_ID,
            outcome.approval.id,
            CodingApprovalDecision(decision="approve"),
        )
        result = await apply_context_write(proposal, approval=decided.approval, store=store)
    finally:
        await store.close()

    assert result.applied is True
    assert "managed" in (root / "AGENTS.md").read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_the_report_keeps_code_and_context_edits_apart(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    root.mkdir()
    store = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    await store.open()
    try:
        await store.create_run(_run())
        await store.record_edit(
            CodingEdit(
                id="code-edit",
                run_id=RUN_ID,
                task_id=TASK_ID,
                path="src/app.py",
                anchor={"file": "src/app.py", "symbol": "run"},
                op="replace",
                author="agent",
                applied_at=NOW,
                before_hash="1" * 64,
                after_hash="2" * 64,
            )
        )
        proposal = _plan(root)
        await apply_context_write(proposal, approval=_approval(proposal), store=store)
        report = await ReportBuilder(clock=lambda: datetime(2026, 12, 14, 12, 0, tzinfo=UTC)).build(store, RUN_ID)
    finally:
        await store.close()

    assert [edit["path"] for edit in report.summary["edits"]] == ["src/app.py"]
    assert [edit["path"] for edit in report.summary["context_changes"]] == ["AGENTS.md"]
    assert report.counters.edits_applied == 1
    assert report.counters.context_writes == 1


@pytest.mark.asyncio
async def test_a_second_apply_is_a_no_op(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    root.mkdir()
    first = _plan(root)
    await apply_context_write(first, approval=_approval(first))
    second = _plan(root)

    result = await apply_context_write(second, approval=_approval(second))

    assert second.changed is False
    assert result.applied is False
    assert "managed" in (root / "AGENTS.md").read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_apply_refuses_a_file_that_changed_after_planning(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    root.mkdir()
    target = root / "AGENTS.md"
    target.write_text("original\n", encoding="utf-8")
    proposal = _plan(root)
    target.write_text("changed by the operator\n", encoding="utf-8")

    with pytest.raises(ContextWriteError) as caught:
        await apply_context_write(proposal, approval=_approval(proposal))

    assert caught.value.code == "context_write_stale"
    assert target.read_text(encoding="utf-8") == "changed by the operator\n"


@pytest.mark.asyncio
async def test_a_repository_planted_symlink_cannot_redirect_the_write(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    root.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("outside content", encoding="utf-8")
    (root / "AGENTS.md").write_text("original\n", encoding="utf-8")
    (root / ".AGENTS.md.orchid-tmp").symlink_to(outside)

    proposal = _plan(root)
    result = await apply_context_write(proposal, approval=_approval(proposal))

    assert result.applied is True
    assert outside.read_text(encoding="utf-8") == "outside content"
    assert (root / "AGENTS.md").is_symlink() is False


def test_a_symlink_component_is_refused_even_with_a_parent_escape(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    root.mkdir()
    (root / "sub").mkdir()
    (root / "link").symlink_to(root / "sub", target_is_directory=True)

    with pytest.raises(ContextWriteError) as caught:
        _plan(root, path="link/../AGENTS.md")

    assert caught.value.code == "context_write_out_of_scope"


def test_a_symlinked_context_file_is_refused(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    root.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("outside content", encoding="utf-8")
    (root / "AGENTS.md").symlink_to(outside)

    with pytest.raises(ContextWriteError) as caught:
        _plan(root)

    assert caught.value.code == "context_write_out_of_scope"
    assert outside.read_text(encoding="utf-8") == "outside content"


def test_a_normalized_relative_path_is_accepted(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    root.mkdir()
    (root / "sub").mkdir()

    proposal = _plan(root, path="sub/../AGENTS.md")

    assert proposal.path == "AGENTS.md"
    assert "managed" in proposal.after


@pytest.mark.asyncio
async def test_pending_restores_the_approval_path(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    root.mkdir()
    store = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    await store.open()
    try:
        run = await store.create_run(_run())
        proposal = _plan(root)
        manager = PauseManager(store, clock=FixedClock())
        outcome = await manager.pause(
            run,
            CodingApprovalRequest(
                run_id=RUN_ID,
                task_id=TASK_ID,
                kind="agents_md_write",
                summary="write AGENTS.md",
                diff=proposal.diff,
                risk="high",
                path="AGENTS.md",
                before_sha256=proposal.before_sha256,
                after_sha256=proposal.after_sha256,
                context_content="managed",
            ),
        )
        pending = await manager.pending(RUN_ID)
    finally:
        await store.close()

    assert outcome.approval is not None
    assert pending is not None
    assert pending.path == "AGENTS.md"


def test_targets_outside_the_repository_or_reserved_directories_are_refused(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    root.mkdir()
    (root / ".knowledge").mkdir()

    with pytest.raises(ContextWriteError) as outside:
        _plan(root, path="../outside/AGENTS.md")
    with pytest.raises(ContextWriteError) as reserved:
        _plan(root, path=".knowledge/AGENTS.md")
    with pytest.raises(ContextWriteError) as not_context:
        _plan(root, path="notes.md")

    assert outside.value.code == "context_write_out_of_scope"
    assert reserved.value.code == "context_write_reserved"
    assert not_context.value.code == "context_write_invalid"


def test_non_utf8_or_directory_context_files_are_typed_refusals(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    root.mkdir()
    target = root / "AGENTS.md"
    target.write_bytes(b"\xff\xfe")

    with pytest.raises(ContextWriteError) as non_utf8:
        _plan(root)

    target.unlink()
    target.mkdir()
    with pytest.raises(ContextWriteError) as directory:
        _plan(root)

    assert "UTF-8" in str(non_utf8.value)
    assert "regular file" in str(directory.value)


def test_a_skill_write_requires_the_workspace_management_flag(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    root.mkdir()

    with pytest.raises(ContextWriteError) as refused:
        _plan(root, path="SKILL.md")

    proposal = _plan(root, path="SKILL.md", allow_skill_workspace_management=True)

    assert refused.value.code == "context_write_skill_management_refused"
    assert "managed" in proposal.after


@pytest.mark.asyncio
async def test_applying_preserves_the_existing_file_mode(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    root.mkdir()
    target = root / "AGENTS.md"
    target.write_text("existing\n", encoding="utf-8")
    target.chmod(0o600)
    proposal = _plan(root)

    await apply_context_write(proposal, approval=_approval(proposal))

    assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_content_markers_are_refused(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    root.mkdir()

    with pytest.raises(ContextWriteError) as caught:
        _plan(root, content=f"bad {BEGIN_MARKER}")

    assert "must not contain managed markers" in str(caught.value)


@pytest.mark.asyncio
async def test_the_facade_plans_dry_run_and_applies_only_with_a_high_risk_approval(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    root.mkdir()
    target = root / "AGENTS.md"
    target.write_text("existing rule\n", encoding="utf-8")
    store = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    await store.open()
    await store.create_run(
        CodingRun(
            id=RUN_ID,
            goal="Update instructions",
            status="running",
            workspace_path=str(root),
            created_at=NOW,
            updated_at=NOW,
        )
    )
    config = CodingConfig(
        workspace=WorkspaceConfig(repository=root, worktree_root=tmp_path / "worktrees"),
        roles=RolesConfig(
            planner=RoleConfig(agent="planner"),
            implementer=RoleConfig(agent="implementer"),
            verifier=RoleConfig(agent="verifier"),
        ),
        compat=CompatConfig(allow_skill_workspace_management=True),
    )
    roles = CodingRoles(
        planner=CodingRole(name="planner", agent="planner", model="model-p", prompt="Plan."),
        implementer=CodingRole(name="implementer", agent="implementer", model="model-i", prompt="Implement."),
        verifier=CodingRole(name="verifier", agent="verifier", model="model-v", prompt="Verify."),
    )
    facade = OrchidCodingAgent(
        config=config,
        roles=roles,
        store=store,
        workspace=WorkspaceGit(repository=root, worktree_root=tmp_path / "worktrees"),
    )
    try:
        proposal = await facade.plan_context_write(RUN_ID, "AGENTS.md", "managed facade rule")
        assert target.read_text(encoding="utf-8") == "existing rule\n"
        assert "managed facade rule" in proposal.after

        approval = await store.create_approval(_approval(proposal, decision=None, decided_at=None))
        with pytest.raises(CodingFacadeError) as pending:
            await facade.apply_context_write(RUN_ID, proposal, approval.id)
        assert pending.value.code == "context_write_approval_denied"

        await store.decide_approval(approval.id, "approve", at=NOW)
        result = await facade.apply_context_write(RUN_ID, proposal, approval.id)
        assert result.applied is True
        assert "managed facade rule" in target.read_text(encoding="utf-8")
        edits = await store.list_edits(RUN_ID)
        assert [edit.op for edit in edits] == ["context_write"]
        report = await facade.report(RUN_ID)
        assert "context writes: 1" in report.markdown
    finally:
        await facade.close()


@pytest.mark.asyncio
async def test_a_forged_context_write_proposal_is_refused_by_the_facade(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    root.mkdir()
    (root / "AGENTS.md").write_text("existing\n", encoding="utf-8")
    other = tmp_path / "other"
    other.mkdir()
    (other / "AGENTS.md").write_text("other\n", encoding="utf-8")
    store = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    await store.open()
    await store.create_run(
        CodingRun(
            id=RUN_ID,
            goal="Update instructions",
            status="running",
            workspace_path=str(root),
            created_at=NOW,
            updated_at=NOW,
        )
    )
    config = CodingConfig(
        workspace=WorkspaceConfig(repository=root, worktree_root=tmp_path / "worktrees"),
        roles=RolesConfig(
            planner=RoleConfig(agent="planner"),
            implementer=RoleConfig(agent="implementer"),
            verifier=RoleConfig(agent="verifier"),
        ),
    )
    roles = CodingRoles(
        planner=CodingRole(name="planner", agent="planner", model="model-p", prompt="Plan."),
        implementer=CodingRole(name="implementer", agent="implementer", model="model-i", prompt="Implement."),
        verifier=CodingRole(name="verifier", agent="verifier", model="model-v", prompt="Verify."),
    )
    facade = OrchidCodingAgent(
        config=config,
        roles=roles,
        store=store,
        workspace=WorkspaceGit(repository=root, worktree_root=tmp_path / "worktrees"),
    )
    try:
        approval = await store.create_approval(_approval(decision=None, decided_at=None))
        await store.decide_approval(approval.id, "approve", at=NOW)
        forged_root = plan_context_write(other, "AGENTS.md", "forged", run_id=RUN_ID)
        with pytest.raises(CodingFacadeError) as root_error:
            await facade.apply_context_write(RUN_ID, forged_root, approval.id)
        assert root_error.value.code == "context_write_out_of_scope"
        assert (other / "AGENTS.md").read_text(encoding="utf-8") == "other\n"
        assert (root / "AGENTS.md").read_text(encoding="utf-8") == "existing\n"

        base = plan_context_write(root, "AGENTS.md", "safe", run_id=RUN_ID)
        escape = type(base)(
            run_id=RUN_ID,
            root=base.root,
            path="../outside/AGENTS.md",
            before="",
            after="x",
            diff="",
            before_sha256="0" * 64,
            after_sha256="0" * 64,
        )
        with pytest.raises(CodingFacadeError) as escape_error:
            await facade.apply_context_write(RUN_ID, escape, approval.id)
        assert escape_error.value.code == "context_write_out_of_scope"

        reserved = type(base)(
            run_id=RUN_ID,
            root=base.root,
            path=".knowledge/AGENTS.md",
            before="",
            after="x",
            diff="",
            before_sha256="0" * 64,
            after_sha256="0" * 64,
        )
        with pytest.raises(CodingFacadeError) as reserved_error:
            await facade.apply_context_write(RUN_ID, reserved, approval.id)
        assert reserved_error.value.code == "context_write_reserved"

        symlink = root / "linked"
        symlink.symlink_to(other, target_is_directory=True)
        linked = type(base)(
            run_id=RUN_ID,
            root=base.root,
            path="linked/AGENTS.md",
            before="",
            after="x",
            diff="",
            before_sha256="0" * 64,
            after_sha256="0" * 64,
        )
        with pytest.raises(CodingFacadeError) as symlink_error:
            await facade.apply_context_write(RUN_ID, linked, approval.id)
        assert symlink_error.value.code == "context_write_out_of_scope"

        skill = plan_context_write(root, "SKILL.md", "skill", run_id=RUN_ID, allow_skill_workspace_management=True)
        with pytest.raises(CodingFacadeError) as skill_error:
            await facade.apply_context_write(RUN_ID, skill, approval.id)
        assert skill_error.value.code == "context_write_skill_management_refused"
        assert not (root / "SKILL.md").exists()
    finally:
        await facade.close()


@pytest.mark.asyncio
async def test_approval_hashes_reject_content_swap_and_stale_baseline(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    root.mkdir()
    target = root / "AGENTS.md"
    target.write_text("# Rules\n", encoding="utf-8")
    approved = _plan(root, "approved content")
    approval = _approval(approved)
    swapped = _plan(root, "unreviewed content")
    with pytest.raises(ContextWriteError) as content_swap:
        await apply_context_write(swapped, approval=approval)
    target.write_text("# Rules changed by operator\n", encoding="utf-8")
    stale = _plan(root, "approved content")
    with pytest.raises(ContextWriteError) as stale_baseline:
        await apply_context_write(stale, approval=approval)

    assert content_swap.value.code == "context_write_approval_mismatch"
    assert stale_baseline.value.code == "context_write_stale"
    assert target.read_text(encoding="utf-8") == "# Rules changed by operator\n"


@pytest.mark.asyncio
async def test_approval_without_hashes_is_refused(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    root.mkdir()
    proposal = _plan(root)
    unbound = _approval(proposal)
    unbound = replace(
        unbound,
        request={"summary": "write", "risk": "high", "path": "AGENTS.md"},
    )

    with pytest.raises(ContextWriteError) as caught:
        await apply_context_write(proposal, approval=unbound)

    assert caught.value.code == "context_write_approval_mismatch"
    assert not (root / "AGENTS.md").exists()


@pytest.mark.asyncio
async def test_approval_without_context_content_is_refused(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    root.mkdir()
    proposal = _plan(root)
    approval = _approval(proposal)
    approval = replace(
        approval,
        request={key: value for key, value in approval.request.items() if key != "context_content"},
    )

    with pytest.raises(ContextWriteError) as caught:
        await apply_context_write(proposal, approval=approval)

    assert caught.value.code == "context_write_approval_mismatch"
    assert not (root / "AGENTS.md").exists()
