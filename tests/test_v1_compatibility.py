"""v1 compatibility: v0 YAML/store/CLI/MCP contracts and the no-hidden-call gauge."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import aiosqlite
import pytest
from typer.testing import CliRunner

from orchid_coding.cli.app import build_app
from orchid_coding.compat.agents_md import build_instructions_provider
from orchid_coding.config.loader import load_coding_config
from orchid_coding.config.schema import (
    CodingConfig,
    CompatConfig,
    MemoryConfig,
    PromotionConfig,
    ReviewConfig,
    RoleConfig,
    RolesConfig,
)
from orchid_coding.memory import EvidenceRef, MemoryGate, PromotionProposal
from orchid_coding.rag import build_code_rag
from orchid_coding.report import ReportBuilder
from orchid_coding.skills import SkillCatalog
from orchid_coding.store import OrchidSQLiteCodingStore
from orchid_coding.store.migrations import v001_initial
from orchid_coding.store.migrations.v001_initial import EXPECTED_COLUMNS
from tests.cli.test_commands import FakeFacade, make_report, make_result
from tests.test_report import FakeStore, make_run, make_task

NOW = "2026-12-10T10:00:00+00:00"
LATER = "2026-12-10T10:02:00+00:00"
RUN_ID = "run-1"
TASK_ID = "run-1-task-001"


def _roles() -> RolesConfig:
    return RolesConfig(
        planner=RoleConfig(agent="planner"),
        implementer=RoleConfig(agent="implementer"),
        verifier=RoleConfig(agent="verifier"),
    )


def test_v0_yaml_still_validates_and_v1_features_default_off(tmp_path: Path) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    config_path = tmp_path / "agents.yaml"
    config_path.write_text(
        "\n".join(
            [
                "agents:",
                "  planner:",
                "    description: Planner",
                "    prompt: Plan the task.",
                "  implementer:",
                "    description: Implementer",
                "    prompt: Implement the task.",
                "  verifier:",
                "    description: Verifier",
                "    prompt: Verify the task.",
                "coding:",
                "  workspace:",
                f"    repository: {repository}",
                f"    worktree_root: {tmp_path / 'worktrees'}",
                "    base_ref: main",
                "  roles:",
                "    planner: {agent: planner}",
                "    implementer: {agent: implementer}",
                "    verifier: {agent: verifier}",
                "  store:",
                f"    path: {tmp_path / 'coding.db'}",
                "",
            ]
        ),
        encoding="utf-8",
    )

    loaded = load_coding_config(config_path, repository=repository)
    config = loaded.config

    assert config.workspace.repository == repository.resolve()
    assert config.roles is not None
    assert config.roles.reviewer is None
    assert config.compat == CompatConfig()
    assert config.compat.read_agents_md is False
    assert config.compat.read_skill_md is False
    assert config.compat.allow_skill_workspace_management is False
    assert config.memory is None
    assert config.rag.enabled is False
    assert build_code_rag(config, root=repository) is None
    assert config.review == ReviewConfig()


@pytest.mark.asyncio
async def test_v0_store_rows_load_after_v1_migrations_without_rewriting(tmp_path: Path) -> None:
    path = tmp_path / "coding.db"
    async with aiosqlite.connect(path) as connection:
        await v001_initial.up(connection)
        await connection.execute(
            """
            CREATE TABLE _coding_migrations (
                version TEXT PRIMARY KEY,
                description TEXT NOT NULL DEFAULT '',
                applied_at TEXT NOT NULL
            )
            """
        )
        await connection.execute(
            "INSERT INTO _coding_migrations (version, description, applied_at) VALUES (?, ?, ?)",
            ("001", v001_initial.DESCRIPTION, NOW),
        )
        await connection.execute(
            """
            INSERT INTO coding_runs (
                id, goal, status, workspace_path, base_ref, base_sha, branch,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (RUN_ID, "Legacy goal", "completed", "/worktrees/run-1", "main", "a" * 40, "feat/run-1", NOW, LATER),
        )
        await connection.execute(
            """
            INSERT INTO coding_tasks (
                id, run_id, sequence, goal, acceptance, status, attempts, payload, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (TASK_ID, RUN_ID, 1, "Legacy task", '["pytest -q"]', "committed", 1, "{}", NOW, LATER),
        )
        await connection.execute(
            """
            INSERT INTO coding_edits (
                id, run_id, task_id, path, anchor, op, before_hash, after_hash, author, rationale, applied_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "edit-1",
                RUN_ID,
                TASK_ID,
                "src/app.py",
                '{"file": "src/app.py", "symbol": "main"}',
                "replace",
                "b" * 64,
                "c" * 64,
                "agent",
                "legacy edit",
                LATER,
            ),
        )
        await connection.execute(
            """
            INSERT INTO coding_approvals (
                id, run_id, task_id, kind, request, decision, feedback, edits_json,
                remember, created_at, decided_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "approval-1",
                RUN_ID,
                TASK_ID,
                "command",
                '{"summary": "approve"}',
                "approve",
                "ok",
                "[]",
                0,
                NOW,
                LATER,
            ),
        )
        await connection.execute(
            """
            INSERT INTO coding_llm_usage (
                id, run_id, agent, role, model, window_key, prompt_tokens,
                completion_tokens, estimated, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            ("usage-1", RUN_ID, "implementer", "implementer", "model-a", "5h:2026-12-10", 10, 5, 0, LATER),
        )
        await connection.commit()
        before: dict[str, Any] = {}
        for column in sorted(EXPECTED_COLUMNS["coding_runs"]):
            if column not in {"id", "goal", "status", "workspace_path", "created_at", "updated_at"}:
                continue
            cursor = await connection.execute(f"SELECT {column} FROM coding_runs WHERE id = ?", (RUN_ID,))
            row = await cursor.fetchone()
            assert row is not None
            before[column] = row[0]

    store = OrchidSQLiteCodingStore(path)
    await store.open()
    try:
        run = await store.get_run(RUN_ID)
        tasks = await store.list_tasks(RUN_ID)
        edits = await store.list_edits(RUN_ID)
        approvals = await store.list_approvals(RUN_ID)
        usage = await store.usage_windows(run_id=RUN_ID)
        versions = await _migration_versions(path)
    finally:
        await store.close()

    assert run is not None
    assert (run.id, run.goal, run.status) == (RUN_ID, "Legacy goal", "completed")
    assert run.tenant_key is None
    assert [task.id for task in tasks] == [TASK_ID]
    assert tasks[0].goal == "Legacy task"
    assert [edit.id for edit in edits] == ["edit-1"]
    assert [approval.id for approval in approvals] == ["approval-1"]
    assert approvals[0].feedback == "ok"
    assert usage and usage[0].calls == 1
    assert versions == [("001",), ("002",), ("003",)]

    connection = sqlite3.connect(path)
    try:
        after = {
            column: connection.execute(f"SELECT {column} FROM coding_runs WHERE id = ?", (RUN_ID,)).fetchone()[0]
            for column in before
        }
    finally:
        connection.close()
    assert after == before


async def _migration_versions(path: Path) -> list[tuple[str]]:
    connection = sqlite3.connect(path)
    try:
        return connection.execute("SELECT version FROM _coding_migrations ORDER BY version").fetchall()
    finally:
        connection.close()


def test_v0_cli_commands_still_work_with_v1_additions() -> None:
    facade = FakeFacade()
    facade.result = make_result()
    facade.status_result = make_result()
    facade.report_result = make_report()
    app = build_app(lambda _config, _repository: facade)
    runner = CliRunner()

    status = runner.invoke(app, ["status", "run-1", "--json"])
    report = runner.invoke(app, ["report", "run-1"])
    approve = runner.invoke(app, ["approve", "run-1", "--decision", "approve"])

    assert status.exit_code == 0, status.output
    assert json.loads(status.output)["run_id"] == "run-1"
    assert report.exit_code == 0, report.output
    assert "# Coding run run-1" in report.output
    assert approve.exit_code == 0, approve.output
    assert facade.calls == ["status", "report", "resume"]
    assert "feedback" in runner.invoke(app, ["--help"]).output


def test_v0_mcp_http_and_sse_configs_remain_valid_and_stdio_is_additive() -> None:
    from orchid_ai.config.schema_mcp import OrchidMCPServerConfig

    http = OrchidMCPServerConfig.model_validate({"name": "remote", "url": "https://example.com/mcp"})
    sse = OrchidMCPServerConfig.model_validate({"name": "sse", "transport": "sse", "url": "https://example.com/sse"})
    stdio = OrchidMCPServerConfig.model_validate(
        {
            "name": "local",
            "transport": "stdio",
            "command": ["python", "server.py"],
            "env": {"MODE": "test"},
            "allow_stdio": True,
        }
    )

    assert http.transport == "streamable_http"
    assert http.url == "https://example.com/mcp"
    assert sse.transport == "sse"
    assert sse.url == "https://example.com/sse"
    assert stdio.transport == "stdio"
    assert stdio.command == ["python", "server.py"]
    assert stdio.allow_stdio is True
    with pytest.raises(ValueError):
        OrchidMCPServerConfig.model_validate({"name": "bad", "transport": "streamable_http"})
    with pytest.raises(ValueError):
        OrchidMCPServerConfig.model_validate(
            {"name": "bad", "transport": "streamable_http", "url": "https://x", "command": ["python"]}
        )
    with pytest.raises(ValueError):
        OrchidMCPServerConfig.model_validate(
            {"name": "bad", "transport": "stdio", "url": "https://x", "command": ["python"]}
        )


@pytest.mark.asyncio
async def test_v1_features_enabled_keep_the_framework_gauge_zero(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    (root / "skills" / "build").mkdir(parents=True)
    (root / "AGENTS.md").write_text("Keep the suite green.", encoding="utf-8")
    (root / "skills" / "build" / "SKILL.md").write_text(
        "---\nname: build\ndescription: Build the repository\n---\nRun the build.\n",
        encoding="utf-8",
    )
    config = CodingConfig(
        roles=RolesConfig(
            planner=RoleConfig(agent="planner"),
            implementer=RoleConfig(agent="implementer"),
            verifier=RoleConfig(agent="verifier"),
            reviewer=RoleConfig(agent="reviewer"),
        ),
        compat=CompatConfig(read_agents_md=True, read_skill_md=True, skill_paths=["skills"]),
        review=ReviewConfig(mode="always"),
        memory=MemoryConfig(promotion=PromotionConfig(enabled=True)),
    )
    provider = build_instructions_provider(config.compat, root)
    assert provider is not None
    catalog = SkillCatalog.from_config(root, config.compat)
    gate = MemoryGate(config.memory.promotion)

    assert (
        "Keep the suite green."
        in provider(
            type("Task", (), {"goal": "Fix", "target_paths": ("src/app.py",)})(),
            None,
        ).text
    )
    assert catalog.render().count("build: Build the repository") == 1
    assert "Run the build." not in catalog.render()
    decision = gate.evaluate(
        PromotionProposal(
            kind="convention",
            statement="Keep the suite green.",
            evidence=(EvidenceRef("path", "AGENTS.md", run_id=RUN_ID),),
            source_scope="run",
            proposed_scope="tenant",
            confidence=0.9,
        ),
        now=datetime(2026, 12, 14, 10, 0, tzinfo=UTC),
    )
    assert decision.action == "promote"

    from orchid_coding.store import UsageWindow

    store = FakeStore(
        run=make_run(),
        tasks=(make_task(),),
        usage=(
            UsageWindow(
                window_key="5h:2026-12-10",
                model="implementer-model",
                role="implementer",
                prompt_tokens=10,
                completion_tokens=5,
                calls=1,
                estimated_tokens=0,
                estimated_calls=0,
            ),
            UsageWindow(
                window_key="5h:2026-12-10",
                model="reviewer-model",
                role="reviewer",
                prompt_tokens=10,
                completion_tokens=5,
                calls=1,
                estimated_tokens=0,
                estimated_calls=0,
            ),
        ),
    )
    report = await ReportBuilder().build(store, RUN_ID)

    assert report.counters.calls_per_role == {"implementer": 1, "reviewer": 1}
    assert report.counters.framework_initiated_calls == 0
    assert "framework-initiated calls: 0 (expected 0)" in report.markdown
