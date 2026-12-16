"""Secret material is redacted before the store adapter sees it."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from orchid_coding.report import ReportBuilder
from orchid_coding.store import (
    CodingApproval,
    CodingDecision,
    CodingEdit,
    CodingRun,
    CodingTask,
    HostToolInvocation,
    OrchidSQLiteCodingStore,
)
from orchid_coding.store.redacting import RedactingCodingStore, redacting_store

NOW = "2026-12-10T10:00:00+00:00"
RUN_ID = "run-1"
TASK_ID = "run-1-task-001"
SECRET = "sk-" + "a" * 24


@pytest.mark.asyncio
async def test_secret_material_is_redacted_before_every_store_write(tmp_path: Path) -> None:
    raw = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    await raw.open()
    store = RedactingCodingStore(raw)
    try:
        await store.create_run(
            CodingRun(
                id=RUN_ID,
                goal=f"rotate {SECRET}",
                status="paused",
                workspace_path="/worktrees/run-1",
                created_at=NOW,
                updated_at=NOW,
            )
        )
        await store.create_task(
            CodingTask(
                id=TASK_ID,
                run_id=RUN_ID,
                sequence=1,
                goal=f"inspect {SECRET}",
                status="pending",
                created_at=NOW,
                updated_at=NOW,
                acceptance=(f"pytest --token={SECRET}",),
                target_paths=(f"src/{SECRET}.py",),
                payload={
                    "stdout": f"token {SECRET}",
                    "run": {"diff": f"+TOKEN={SECRET}\n", "diff_stat": f" src/{SECRET}.py | 2 +-"},
                },
            )
        )
        await store.record_edit(
            CodingEdit(
                id="edit-1",
                run_id=RUN_ID,
                task_id=TASK_ID,
                path=f"src/{SECRET}.py",
                anchor={"file": f"src/{SECRET}.py", "symbol": "main"},
                op="replace",
                author="agent",
                applied_at=NOW,
                rationale=f"rotate {SECRET}",
            )
        )
        await store.create_approval(
            CodingApproval(
                id="approval-1",
                run_id=RUN_ID,
                task_id=TASK_ID,
                kind="command",
                request={"summary": f"run {SECRET}", "diff": f"+{SECRET}", "edits": []},
                created_at=NOW,
            )
        )
        await store.record_decision(
            CodingDecision(
                id="decision-1",
                run_id=RUN_ID,
                point="quota_downgrade",
                provider="(ledger)",
                outcome=f"{SECRET}->fallback",
                created_at=NOW,
            )
        )
        await store.record_host_tool_invocation(
            HostToolInvocation(
                id="host-1",
                run_id=RUN_ID,
                tool="pytest",
                argv=("pytest", f"--token={SECRET}"),
                cwd=f"/repo/{SECRET}",
                invoked_at=NOW,
            )
        )

        loaded = await store.get_run(RUN_ID)
        assert loaded is not None
        assert SECRET not in loaded.goal
        assert "[REDACTED:" in loaded.goal
        assert loaded.workspace_path == "/worktrees/run-1"

        report = await ReportBuilder().build(store, RUN_ID)
        assert SECRET not in report.markdown
        assert SECRET not in report.to_json()
        assert report.redactions > 0
    finally:
        await store.close()

    connection = sqlite3.connect(raw.path)
    try:
        columns = [
            connection.execute("SELECT goal FROM coding_runs WHERE id = ?", (RUN_ID,)).fetchone(),
            connection.execute(
                "SELECT goal, acceptance, target_paths, payload FROM coding_tasks WHERE id = ?",
                (TASK_ID,),
            ).fetchone(),
            connection.execute(
                "SELECT path, anchor, rationale FROM coding_edits WHERE id = ?",
                ("edit-1",),
            ).fetchone(),
            connection.execute(
                "SELECT request FROM coding_approvals WHERE id = ?",
                ("approval-1",),
            ).fetchone(),
            connection.execute(
                "SELECT outcome FROM coding_decisions WHERE id = ?",
                ("decision-1",),
            ).fetchone(),
            connection.execute(
                "SELECT argv, cwd FROM coding_host_tool_invocations WHERE id = ?",
                ("host-1",),
            ).fetchone(),
        ]
    finally:
        connection.close()

    persisted = " ".join(str(value) for row in columns if row is not None for value in row)
    assert SECRET not in persisted
    assert "[REDACTED:" in persisted


def test_wrapping_is_idempotent() -> None:
    raw = OrchidSQLiteCodingStore(":memory:")
    wrapped = redacting_store(raw)

    assert isinstance(wrapped, RedactingCodingStore)
    assert redacting_store(wrapped) is wrapped


@pytest.mark.asyncio
async def test_redacting_store_redacts_run_event_type_and_payload_before_persistence(tmp_path: Path) -> None:
    raw = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    await raw.open()
    store = RedactingCodingStore(raw)
    try:
        event = await store.append_run_event(
            RUN_ID,
            f"run.error {SECRET}",
            {
                "detail": f"token {SECRET}",
                "nested": {"api_key": SECRET, "other": f"Bearer {SECRET}"},
            },
            at=NOW,
            retention_limit=10,
        )
        listed = await store.list_run_events(RUN_ID)
        bounds = await store.run_event_bounds(RUN_ID)
    finally:
        await store.close()

    assert SECRET not in event.event_type
    assert SECRET not in str(event.payload)
    assert "[REDACTED:" in event.event_type
    assert "[REDACTED:" in str(event.payload)
    assert [item.event_type for item in listed] == [event.event_type]
    assert bounds == (1, 1, 1)
    connection = sqlite3.connect(raw.path)
    try:
        row = connection.execute(
            "SELECT event_type, payload FROM coding_run_events WHERE run_id = ?",
            (RUN_ID,),
        ).fetchone()
    finally:
        connection.close()
    persisted = " ".join(str(value) for value in row)
    assert SECRET not in persisted
    assert "[REDACTED:" in persisted


@pytest.mark.asyncio
async def test_a_redacting_store_forwards_reads_and_the_path(tmp_path: Path) -> None:
    raw = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    wrapped = RedactingCodingStore(raw)

    assert wrapped.path == raw.path
    await wrapped.open()
    try:
        assert await wrapped.list_runs() == []
    finally:
        await wrapped.close()
