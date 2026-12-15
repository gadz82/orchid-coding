"""Task-requested skill activation loads the body into the prompt and journals it."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage

from orchid_coding.config.schema import CompatConfig, LimitsConfig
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

NOW = "2026-12-15T10:00:00+00:00"
RUN_ID = "run-1"


def _repo(tmp_path: Path, body: str = "Use the build. BODY_MARKER_SKILL") -> Path:
    root = tmp_path / "repository"
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.py").write_text("def build():\n    return 0\n", encoding="utf-8")
    skill = root / "skills" / "build" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text(
        f"---\nname: build\ndescription: Build the repository\n---\n{body}\n",
        encoding="utf-8",
    )
    return root


async def _run(
    tmp_path: Path,
    *,
    constraints: tuple[str, ...],
    declared_tools: dict[str, object] | None,
    body: str = "Use the build. BODY_MARKER_SKILL",
):
    root = _repo(tmp_path, body=body)
    store = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    await store.open()
    await store.create_run(
        CodingRun(
            id=RUN_ID,
            goal="Fix the parser",
            status="running",
            workspace_path=str(root),
            created_at=NOW,
            updated_at=NOW,
            base_ref="main",
            base_sha="a" * 40,
            branch=f"feat/{RUN_ID}",
        )
    )
    factory = FakeModelFactory({IMPLEMENTER_MODEL: [AIMessage(content=_implementer_json())]})
    orchestrator = CodingOrchestrator(
        roles=_roles(),
        model_factory=factory,
        store=store,
        sandbox=FakeSandbox([_ok()]),
        applier_factory=FakeApplierFactory(),
        limits=LimitsConfig(),
        clock=FakeClock(),
        compat_config=CompatConfig(read_skill_md=True, skill_paths=["skills"]),
        declared_tools=declared_tools,
    )
    task = replace(_task(1), constraints=constraints)
    outcome = await orchestrator.execute(task, _context(root))
    messages = "\n".join(str(message.content) for call in factory.calls(IMPLEMENTER_MODEL) for message in call)
    activations = await store.list_skill_activations(RUN_ID)
    decisions = await store.list_decisions(RUN_ID)
    await store.close()
    return outcome, messages, activations, decisions, task.id


@pytest.mark.asyncio
async def test_a_task_skill_constraint_loads_the_body_into_the_prompt_and_journals_it(tmp_path: Path) -> None:
    outcome, messages, activations, decisions, task_id = await _run(
        tmp_path,
        constraints=("skill:build",),
        declared_tools={"pytest": object()},
        body="Run `pytest tests` first. BODY_MARKER_SKILL",
    )

    assert outcome.status == "committed"
    assert "BODY_MARKER_SKILL" in messages
    assert len(activations) == 1
    activation = activations[0]
    assert activation.skill == "build"
    assert activation.run_id == RUN_ID
    assert activation.task_id == task_id
    assert activation.outcome == "activated"
    assert activation.skipped_commands == ()
    assert any(decision.point == "skill_activation" for decision in decisions)


@pytest.mark.asyncio
async def test_without_a_skill_constraint_only_the_body_free_index_is_in_the_prompt(tmp_path: Path) -> None:
    outcome, messages, activations, _decisions, _task_id = await _run(
        tmp_path,
        constraints=(),
        declared_tools={"pytest": object()},
    )

    assert outcome.status == "committed"
    assert "build: Build the repository" in messages
    assert "BODY_MARKER_SKILL" not in messages
    assert activations == []


@pytest.mark.asyncio
async def test_an_undeclared_command_is_reported_on_activation_not_executed(tmp_path: Path) -> None:
    outcome, messages, activations, _decisions, _task_id = await _run(
        tmp_path,
        constraints=("skill:build",),
        declared_tools={},
        body="Run `pytest tests` first. BODY_MARKER_SKILL",
    )

    assert outcome.status == "committed"
    assert "BODY_MARKER_SKILL" in messages
    assert len(activations) == 1
    assert activations[0].outcome == "partial"
    assert activations[0].skipped_commands == ("pytest tests",)


@pytest.mark.asyncio
async def test_duplicate_skill_constraints_activate_once(tmp_path: Path) -> None:
    outcome, messages, activations, decisions, _task_id = await _run(
        tmp_path,
        constraints=("skill:build", "activate_skill:build", "skill:build"),
        declared_tools={"pytest": object()},
        body="Run `pytest tests` first. BODY_MARKER_SKILL",
    )

    assert outcome.status == "committed"
    assert messages.count("BODY_MARKER_SKILL") == 1
    assert len(activations) == 1
    assert [decision for decision in decisions if decision.point == "skill_activation"].__len__() == 1
