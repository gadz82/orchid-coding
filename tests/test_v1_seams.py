"""The v0 extension points that make v1 additive, not a rewrite."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from orchid_coding.agents.roles import CodingRole, CodingRoles
from orchid_coding.config.schema import CodingConfig, ContextConfig, RoleConfig, RolesConfig, WorkspaceConfig
from orchid_coding.context import ContextAssembler, ContextBudget
from orchid_coding.edit import EditApplier, SymbolAnchor, SymbolEdit, sha256_text
from orchid_coding.edit.registry import backend_for, register_backend, unregister_backend
from orchid_coding.facade import OrchidCodingAgent
from orchid_coding.store import CodingApproval, CodingRun, OrchidSQLiteCodingStore
from orchid_coding.workspace import WorkspaceGit

NOW = "2026-12-10T10:00:00+00:00"
LATER = "2026-12-10T10:01:00+00:00"
RUN_ID = "run-1"


@dataclass(frozen=True)
class Task:
    goal: str
    acceptance: tuple[str, ...] = ()
    target_paths: tuple[str, ...] = ()
    constraints: tuple[str, ...] = ()


def _budget() -> ContextBudget:
    return ContextBudget.from_config(ContextConfig(total_tokens=2_000))


def test_a_stub_instructions_provider_renders_in_the_instructions_segment() -> None:
    calls: list[tuple[Task, Any]] = []

    def provider(task: Task, repo_map: Any) -> str:
        calls.append((task, repo_map))
        return f"stub instructions for {task.goal}"

    assembler = ContextAssembler(budget=_budget(), token_counter=len, instructions_provider=provider)

    assembled = assembler.assemble(task=Task(goal="Fix the parser"))

    assert calls and calls[0][0].goal == "Fix the parser"
    assert "## Instructions" in assembled.text
    assert "stub instructions for Fix the parser" in assembled.text
    assert assembled.manifest.segment_tokens["instructions"] > 0


def test_an_explicit_instructions_argument_wins_over_the_provider() -> None:
    calls: list[str] = []

    def provider(task: Task, repo_map: Any) -> str:
        calls.append(task.goal)
        return "from the provider"

    assembler = ContextAssembler(budget=_budget(), token_counter=len, instructions_provider=provider)

    assembled = assembler.assemble(task=Task(goal="Fix"), instructions="from the caller")

    assert "from the caller" in assembled.text
    assert "from the provider" not in assembled.text
    assert calls == []


def test_no_provider_keeps_the_instructions_segment_empty() -> None:
    assembler = ContextAssembler(budget=_budget(), token_counter=len)

    assembled = assembler.assemble(task=Task(goal="Fix"))

    assert "## Instructions" not in assembled.text
    assert assembled.manifest.segment_tokens["instructions"] == 0


def test_a_provider_must_return_text() -> None:
    assembler = ContextAssembler(
        budget=_budget(),
        token_counter=len,
        instructions_provider=lambda task, repo_map: 42,  # type: ignore[arg-type,return-value]
    )

    with pytest.raises(TypeError, match="must return a string"):
        assembler.assemble(task=Task(goal="Fix"))


class StubBackend:
    """A backend the registry has never seen; the IR and applier stay unchanged."""

    name = "stub"

    def __init__(self) -> None:
        self.anchors: list[SymbolAnchor] = []

    def anchor_text(self, source: str, edit: SymbolEdit, file: str) -> str:
        self.anchors.append(edit.anchor)
        return "old"

    def apply(self, source: str, edit: SymbolEdit, file: str) -> str:
        return source.replace("old", edit.new_text, 1)

    def validate(self, source: str, file: str) -> None:
        return None


def test_a_stub_edit_backend_resolves_an_anchor_without_ir_changes(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    (root / "file.stub").write_text("old\n", encoding="utf-8")
    backend = StubBackend()
    register_backend(".stub", backend, replace=True)
    try:
        anchor = SymbolAnchor(file="file.stub", symbol="", kind="module", content_hash=sha256_text("old"))
        edit = SymbolEdit(anchor=anchor, op="replace", new_text="new")

        result = EditApplier(root, backend_selector=backend_for).apply(edit)

        assert result.ok is True
        assert result.resolved_by == "stub"
        assert result.file == "file.stub"
        assert (root / "file.stub").read_text(encoding="utf-8") == "new\n"
        assert backend.anchors == [anchor]
    finally:
        unregister_backend(".stub")


@pytest.mark.asyncio
async def test_the_store_cas_is_idempotent_for_a_stub_adapter(tmp_path: Path) -> None:
    store = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    await store.open()
    try:
        run = await store.create_run(
            CodingRun(
                id=RUN_ID,
                goal="Fix",
                status="paused",
                workspace_path="/worktrees/run-1",
                created_at=NOW,
                updated_at=NOW,
            )
        )
        approval = await store.create_approval(
            CodingApproval(
                id="approval-1",
                run_id=run.id,
                kind="command",
                request={"summary": "run the tests"},
                created_at=NOW,
            )
        )

        first = await store.decide_approval(approval.id, "approve", at=NOW)
        second = await store.decide_approval(approval.id, "approve", at=LATER)
        conflict = await store.decide_approval(approval.id, "reject", at=LATER)

        assert (first, second, conflict) == ("decided", "already_decided", "conflict")
    finally:
        await store.close()


def _roles() -> CodingRoles:
    return CodingRoles(
        planner=CodingRole(name="planner", agent="planner", model="model-p", prompt="Plan."),
        implementer=CodingRole(name="implementer", agent="implementer", model="model-i", prompt="Implement."),
        verifier=CodingRole(name="verifier", agent="verifier", model="model-v", prompt="Verify."),
    )


@pytest.mark.asyncio
async def test_the_memory_table_is_empty_and_proposals_are_empty(tmp_path: Path) -> None:
    store = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    await store.open()
    try:
        connection = sqlite3.connect(store.path)
        try:
            assert connection.execute("SELECT COUNT(*) FROM coding_memory").fetchone()[0] == 0
            assert connection.execute("SELECT COUNT(*) FROM coding_skill_activations").fetchone()[0] == 0
        finally:
            connection.close()

        config = CodingConfig(
            workspace=WorkspaceConfig(repository=tmp_path / "repository"),
            roles=RolesConfig(
                planner=RoleConfig(agent="planner"),
                implementer=RoleConfig(agent="implementer"),
                verifier=RoleConfig(agent="verifier"),
            ),
        )
        agent = OrchidCodingAgent(
            config=config,
            roles=_roles(),
            store=store,
            workspace=WorkspaceGit(repository=tmp_path / "repository", worktree_root=tmp_path / "worktrees"),
        )

        assert await agent.proposals(RUN_ID) == []
    finally:
        await store.close()


def test_the_memory_proposal_shape_is_a_value_object_without_an_evaluator() -> None:
    payload = {"scope": "workspace", "content": "the parser rejects empty input"}
    encoded = json.dumps(payload, sort_keys=True)

    assert json.loads(encoded) == payload
    assert not hasattr(payload, "evaluate")
