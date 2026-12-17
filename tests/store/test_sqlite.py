"""Operation and compare-and-set tests for the SQLite coding store."""

from __future__ import annotations

import dataclasses
import os
import sqlite3
import stat
from pathlib import Path

import aiosqlite
import pytest
import pytest_asyncio

from orchid_coding.store import (
    CodingApproval,
    CodingContextManifest,
    CodingDecision,
    CodingEdit,
    CodingHeartbeat,
    CodingJobBinding,
    CodingRun,
    CodingSession,
    CodingSkillActivation,
    CodingTask,
    CodingUsage,
    HostToolInvocation,
    OrchidSQLiteCodingStore,
    StoreConflictError,
)
from orchid_coding.store.migrations import v001_initial

NOW = "2026-01-01T00:00:00+00:00"
LATER = "2026-01-01T00:05:00+00:00"
LATEST = "2026-01-01T00:10:00+00:00"


def make_run(run_id: str = "run-1", **overrides: object) -> CodingRun:
    data: dict[str, object] = {
        "id": run_id,
        "goal": "Add the endpoint",
        "status": "running",
        "workspace_path": "/tmp/worktree",
        "created_at": NOW,
        "updated_at": NOW,
    }
    data.update(overrides)
    return CodingRun(**data)  # type: ignore[arg-type]


def make_task(task_id: str = "task-1", run_id: str = "run-1", sequence: int = 1, **overrides: object) -> CodingTask:
    data: dict[str, object] = {
        "id": task_id,
        "run_id": run_id,
        "sequence": sequence,
        "goal": f"task {sequence}",
        "status": "pending",
        "created_at": NOW,
        "updated_at": NOW,
    }
    data.update(overrides)
    return CodingTask(**data)  # type: ignore[arg-type]


@pytest_asyncio.fixture
async def store(tmp_path: Path):
    coding_store = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    await coding_store.open()
    yield coding_store
    await coding_store.close()


async def test_migrations_create_every_table_and_are_idempotent(store: OrchidSQLiteCodingStore) -> None:
    await store.close()
    await store.open()

    connection = sqlite3.connect(store.path)
    try:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        versions = connection.execute("SELECT version FROM _coding_migrations").fetchall()
        skill_rows = connection.execute("SELECT COUNT(*) FROM coding_skill_activations").fetchone()[0]
        memory_rows = connection.execute("SELECT COUNT(*) FROM coding_memory").fetchone()[0]
    finally:
        connection.close()

    expected = {
        "coding_runs",
        "coding_tasks",
        "coding_edits",
        "coding_approvals",
        "coding_llm_usage",
        "coding_context_manifests",
        "coding_symbol_cache",
        "coding_host_tool_invocations",
        "coding_heartbeats",
        "coding_job_bindings",
        "coding_decisions",
        "coding_sessions",
        "coding_skill_activations",
        "coding_memory",
        "coding_run_events",
    }
    assert expected <= tables
    assert versions == [("001",), ("002",), ("003",), ("004",), ("005",), ("006",)]
    assert skill_rows == 0
    assert memory_rows == 0


async def test_a_v001_database_is_upgraded_additively(tmp_path: Path) -> None:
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
            "INSERT INTO coding_skill_activations (id, run_id, skill, activated_at) VALUES (?, ?, ?, ?)",
            ("old-row", "run-1", "legacy", NOW),
        )
        await connection.commit()

    store = OrchidSQLiteCodingStore(path)
    await store.open()
    try:
        rows = await store.list_skill_activations("run-1")
        await store.record_skill_activation(
            CodingSkillActivation(
                id="new-row",
                run_id="run-1",
                task_id="task-1",
                skill="build",
                source_path="skills/build/SKILL.md",
                body_sha256="a" * 64,
                outcome="activated",
                activated_at=NOW,
            )
        )
        rows_after = await store.list_skill_activations("run-1")
    finally:
        await store.close()

    assert [(row.id, row.skill, row.task_id) for row in rows] == [("old-row", "legacy", None)]
    assert [row.id for row in rows_after] == ["old-row", "new-row"]

    connection = sqlite3.connect(path)
    try:
        versions = connection.execute("SELECT version FROM _coding_migrations ORDER BY version").fetchall()
    finally:
        connection.close()
    assert versions == [("001",), ("002",), ("003",), ("004",), ("005",), ("006",)]


async def test_a_run_tenant_is_persisted_and_filtered(store: OrchidSQLiteCodingStore) -> None:
    await store.create_run(make_run("tenant-run", tenant_key="tenant-a"))
    await store.create_run(make_run("other-run", tenant_key="tenant-b"))

    loaded = await store.get_run("tenant-run")
    runs = await store.list_runs()

    assert loaded is not None
    assert loaded.tenant_key == "tenant-a"
    assert {run.id: run.tenant_key for run in runs} == {
        "tenant-run": "tenant-a",
        "other-run": "tenant-b",
    }


async def test_a_database_at_002_gets_the_tenant_migration(tmp_path: Path) -> None:
    path = tmp_path / "coding.db"
    async with aiosqlite.connect(path) as connection:
        await v001_initial.up(connection)
        await connection.execute(
            """CREATE TABLE _coding_migrations (
                version TEXT PRIMARY KEY,
                description TEXT NOT NULL DEFAULT '',
                applied_at TEXT NOT NULL
            )"""
        )
        await connection.executemany(
            "INSERT INTO _coding_migrations (version, description, applied_at) VALUES (?, ?, ?)",
            [("001", "initial", NOW), ("002", "v1 metadata", NOW)],
        )
        await connection.commit()

    store = OrchidSQLiteCodingStore(path)
    await store.open()
    try:
        await store.create_run(make_run("run-after-002", tenant_key="t1"))
        loaded = await store.get_run("run-after-002")
        columns = await _columns(store, "coding_runs")
    finally:
        await store.close()

    assert loaded is not None
    assert loaded.tenant_key == "t1"
    assert "tenant_key" in columns


async def test_database_uses_wal(store: OrchidSQLiteCodingStore) -> None:
    connection = sqlite3.connect(store.path)
    try:
        mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
    finally:
        connection.close()
    assert mode == "wal"


async def test_foreign_keys_are_enforced(store: OrchidSQLiteCodingStore) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        await store.create_task(make_task(run_id="missing-run"))


async def test_create_get_update_and_list_runs(store: OrchidSQLiteCodingStore) -> None:
    await store.create_run(make_run())
    await store.create_run(make_run("run-2", created_at=LATER))

    fetched = await store.get_run("run-1")
    assert fetched is not None
    assert fetched.goal == "Add the endpoint"

    updated = await store.update_run(
        "run-1",
        at=LATER,
        status="paused",
        head_sha="abc123",
        report_path="/tmp/report.md",
    )
    assert updated.status == "paused"
    assert updated.head_sha == "abc123"
    assert updated.report_path == "/tmp/report.md"
    assert updated.updated_at == LATER

    runs = await store.list_runs()
    assert [run.id for run in runs] == ["run-2", "run-1"]
    assert [run.id for run in await store.list_runs(status="paused")] == ["run-1"]
    assert [run.id for run in await store.list_runs(limit=1)] == ["run-2"]
    assert await store.get_run("absent") is None


async def test_update_run_rejects_unknown_fields(store: OrchidSQLiteCodingStore) -> None:
    await store.create_run(make_run())

    with pytest.raises(ValueError, match="unknown coding_runs update field"):
        await store.update_run("run-1", at=LATER, goal_text="typo")


async def test_tasks_round_trip_in_sequence_order(store: OrchidSQLiteCodingStore) -> None:
    await store.create_run(make_run())
    await store.create_task(make_task("task-3", sequence=3, acceptance=("b",), target_paths=("src/b.py",)))
    await store.create_task(make_task("task-1", sequence=1, acceptance=("a",), payload={"reason": "first"}))
    await store.create_task(make_task("task-2", sequence=2))

    tasks = await store.list_tasks("run-1")
    assert [task.id for task in tasks] == ["task-1", "task-2", "task-3"]
    assert tasks[0].acceptance == ("a",)
    assert tasks[0].payload == {"reason": "first"}
    assert tasks[2].target_paths == ("src/b.py",)

    updated = await store.update_task(
        "task-2",
        at=LATER,
        status="committed",
        attempts=2,
        verifier_verdict="pass",
        payload={"rounds": 2},
    )
    assert updated.status == "committed"
    assert updated.attempts == 2
    assert updated.verifier_verdict == "pass"
    assert updated.payload == {"rounds": 2}

    reloaded = await store.list_tasks("run-1")
    assert reloaded[1].status == "committed"


async def test_edit_journal_round_trip_and_author(store: OrchidSQLiteCodingStore) -> None:
    await store.create_run(make_run())
    edit = CodingEdit(
        id="edit-1",
        run_id="run-1",
        task_id="task-1",
        path="src/app.py",
        anchor={"kind": "symbol", "name": "handler"},
        op="replace",
        before_hash="before",
        after_hash="after",
        author="agent",
        rationale="apply the change",
        applied_at=NOW,
    )

    await store.record_edit(edit)
    edits = await store.list_edits("run-1")

    assert len(edits) == 1
    assert edits[0].anchor == {"kind": "symbol", "name": "handler"}
    assert edits[0].before_hash == "before"
    assert edits[0].after_hash == "after"
    assert edits[0].author == "agent"

    with pytest.raises(ValueError, match="author"):
        await store.record_edit(dataclasses.replace(edit, id="edit-2", author="robot"))


async def test_approval_decision_is_a_compare_and_set(store: OrchidSQLiteCodingStore) -> None:
    await store.create_run(make_run())
    await store.create_approval(
        CodingApproval(
            id="approval-1",
            run_id="run-1",
            kind="delete",
            request={"summary": "delete stale file"},
            created_at=NOW,
        )
    )

    pending = await store.get_pending_approval("run-1")
    assert pending is not None
    assert pending.id == "approval-1"

    outcome = await store.decide_approval(
        "approval-1",
        "approve",
        at=LATER,
        feedback="looks right",
        edits=({"path": "src/app.py", "op": "replace"},),
        remember=True,
    )
    assert outcome == "decided"
    assert await store.get_pending_approval("run-1") is None

    approvals = await store.list_approvals("run-1")
    assert len(approvals) == 1
    assert approvals[0].decision == "approve"
    assert approvals[0].feedback == "looks right"
    assert approvals[0].edits == ({"path": "src/app.py", "op": "replace"},)
    assert approvals[0].remember is True
    assert approvals[0].decided_at == LATER


async def test_the_same_approval_decision_is_idempotent(store: OrchidSQLiteCodingStore) -> None:
    await store.create_run(make_run())
    await store.create_approval(
        CodingApproval(id="approval-1", run_id="run-1", kind="risk", request={}, created_at=NOW)
    )
    assert await store.decide_approval("approval-1", "approve", at=LATER, feedback="first") == "decided"

    assert await store.decide_approval("approval-1", "approve", at=LATEST, feedback="second") == "already_decided"

    approvals = await store.list_approvals("run-1")
    assert approvals[0].feedback == "first"
    assert approvals[0].decided_at == LATER


async def test_a_different_second_decision_conflicts(store: OrchidSQLiteCodingStore) -> None:
    await store.create_run(make_run())
    await store.create_approval(
        CodingApproval(id="approval-1", run_id="run-1", kind="risk", request={}, created_at=NOW)
    )
    await store.decide_approval("approval-1", "approve", at=LATER)

    assert await store.decide_approval("approval-1", "reject", at=LATEST) == "conflict"

    approvals = await store.list_approvals("run-1")
    assert approvals[0].decision == "approve"


async def test_deciding_an_unknown_approval_is_not_found(store: OrchidSQLiteCodingStore) -> None:
    assert await store.decide_approval("missing", "approve", at=LATER) == "not_found"


async def test_find_unresumed_approvals_and_mark_resume_requested(store: OrchidSQLiteCodingStore) -> None:
    await store.create_run(make_run())
    await store.create_approval(
        CodingApproval(id="approval-1", run_id="run-1", kind="risk", request={}, created_at=NOW)
    )
    await store.decide_approval("approval-1", "approve", at=LATER)

    assert [approval.id for approval in await store.find_unresumed_approvals()] == ["approval-1"]
    assert await store.mark_resume_requested("approval-1", at=LATEST) is True
    assert await store.find_unresumed_approvals() == []
    assert await store.mark_resume_requested("approval-1", at=LATEST) is False


async def test_a_resume_binding_suppresses_the_sweep(store: OrchidSQLiteCodingStore) -> None:
    await store.create_run(make_run())
    await store.create_approval(
        CodingApproval(id="approval-1", run_id="run-1", kind="risk", request={}, created_at=NOW)
    )
    await store.decide_approval("approval-1", "approve", at=LATER)
    await store.bind_job(CodingJobBinding(run_id="run-1", job_run_id="job-1", attempt_number=2, bound_at=LATER))

    assert await store.find_unresumed_approvals() == []


async def test_usage_round_trip_and_window_aggregation(store: OrchidSQLiteCodingStore) -> None:
    await store.create_run(make_run())
    await store.record_usage(
        CodingUsage(
            id="usage-1",
            run_id="run-1",
            agent="planner_agent",
            role="planner",
            model="primary-model",
            window_key="5h:bucket-1",
            prompt_tokens=100,
            completion_tokens=20,
            created_at=NOW,
        )
    )
    await store.record_usage(
        CodingUsage(
            id="usage-2",
            run_id="run-1",
            agent="planner_agent",
            role="planner",
            model="primary-model",
            window_key="5h:bucket-1",
            prompt_tokens=50,
            completion_tokens=10,
            estimated=True,
            created_at=LATER,
        )
    )
    await store.record_usage(
        CodingUsage(
            id="usage-3",
            run_id="run-1",
            agent="implementer_agent",
            role="implementer",
            model="fallback-model",
            window_key="week:bucket-1",
            prompt_tokens=7,
            completion_tokens=3,
            created_at=LATER,
        )
    )
    await store.close()
    await store.open()

    windows = await store.usage_windows()
    assert len(windows) == 2
    five_hour = next(window for window in windows if window.window_key == "5h:bucket-1")
    assert five_hour.prompt_tokens == 150
    assert five_hour.completion_tokens == 30
    assert five_hour.calls == 2
    assert five_hour.estimated_tokens == 60
    assert five_hour.estimated_calls == 1
    weekly = next(window for window in windows if window.window_key == "week:bucket-1")
    assert weekly.estimated_tokens == 0
    assert weekly.estimated_calls == 0
    assert [window.window_key for window in await store.usage_windows(run_id="other")] == []


async def test_context_manifest_round_trip(store: OrchidSQLiteCodingStore) -> None:
    await store.create_run(make_run())
    manifest = CodingContextManifest(
        id="manifest-1",
        run_id="run-1",
        task_id="task-1",
        included=({"path": "src/app.py", "symbol": "handler", "tokens": 120},),
        dropped=({"path": "src/big.py", "symbol": "huge", "tokens": 9000},),
        segment_tokens={"instructions": 10, "symbols": 220},
        created_at=NOW,
    )

    await store.record_context_manifest(manifest)
    manifests = await store.list_context_manifests("run-1")

    assert len(manifests) == 1
    assert manifests[0].included[0]["symbol"] == "handler"
    assert manifests[0].dropped[0]["tokens"] == 9000
    assert manifests[0].segment_tokens == {"instructions": 10, "symbols": 220}


async def test_decisions_round_trip(store: OrchidSQLiteCodingStore) -> None:
    await store.create_run(make_run())
    decision = CodingDecision(
        id="decision-1",
        run_id="run-1",
        task_id="task-1",
        point="retry",
        provider="(rule)",
        model=None,
        latency_ms=0,
        confidence=1.0,
        outcome="escalate",
        fallback=False,
        created_at=NOW,
    )

    await store.record_decision(decision)
    decisions = await store.list_decisions("run-1")

    assert len(decisions) == 1
    assert decisions[0].provider == "(rule)"
    assert decisions[0].outcome == "escalate"
    assert decisions[0].confidence == 1.0


async def test_heartbeat_upsert_and_latest(store: OrchidSQLiteCodingStore) -> None:
    await store.create_run(make_run())
    assert await store.latest_heartbeat("run-1") is None

    await store.write_heartbeat(CodingHeartbeat(run_id="run-1", beat_at=NOW, host="host-a", pid=1))
    await store.write_heartbeat(CodingHeartbeat(run_id="run-1", beat_at=LATER, host="host-b", pid=2))

    heartbeat = await store.latest_heartbeat("run-1")
    assert heartbeat is not None
    assert heartbeat.beat_at == LATER
    assert heartbeat.host == "host-b"
    assert heartbeat.pid == 2


async def test_job_binding_is_idempotent_and_detects_conflicts(store: OrchidSQLiteCodingStore) -> None:
    await store.create_run(make_run())
    await store.create_run(make_run("run-2"))
    binding = CodingJobBinding(run_id="run-1", job_run_id="job-1", attempt_number=1, trigger_id="trig", bound_at=NOW)

    await store.bind_job(binding)
    again = await store.bind_job(CodingJobBinding(run_id="run-1", job_run_id="job-1", attempt_number=1, bound_at=LATER))

    assert again.bound_at == NOW
    assert (await store.get_job_binding("job-1")) is not None

    with pytest.raises(ValueError, match="already bound"):
        await store.bind_job(CodingJobBinding(run_id="run-2", job_run_id="job-1", attempt_number=1, bound_at=LATER))


async def test_sessions_round_trip_and_update(store: OrchidSQLiteCodingStore) -> None:
    session = CodingSession(
        id="session-1",
        workspace="/tmp/repo",
        lane="ask",
        created_at=NOW,
        updated_at=NOW,
    )
    await store.create_session(session)

    sessions = await store.list_sessions()
    assert [item.id for item in sessions] == ["session-1"]
    assert [item.id for item in await store.list_sessions(workspace="/tmp/other")] == []

    updated = await store.update_session(
        CodingSession(
            id="session-1",
            workspace="/tmp/repo",
            lane="task",
            current_run_id="run-1",
            branch="coding/run-1",
            created_at=NOW,
            updated_at=LATER,
        )
    )
    assert updated.lane == "task"
    assert (await store.list_sessions())[0].current_run_id == "run-1"


async def test_host_tool_audit_round_trip(store: OrchidSQLiteCodingStore) -> None:
    await store.create_run(make_run())
    invocation = HostToolInvocation(
        id="invocation-1",
        run_id="run-1",
        tool="make",
        argv=("make", "test"),
        cwd="/tmp/repo",
        exit_code=0,
        duration_ms=1234,
        approver="operator",
        invoked_at=NOW,
    )

    await store.record_host_tool_invocation(invocation)
    invocations = await store.list_host_tool_invocations("run-1")

    assert len(invocations) == 1
    assert invocations[0].argv == ("make", "test")
    assert invocations[0].exit_code == 0
    assert invocations[0].duration_ms == 1234

    connection = sqlite3.connect(store.path)
    try:
        ddl = connection.execute(
            "SELECT sql FROM sqlite_master WHERE name = 'coding_host_tool_invocations'"
        ).fetchone()[0]
        columns = {row[1] for row in connection.execute("PRAGMA table_info(coding_host_tool_invocations)")}
    finally:
        connection.close()
    assert "env" not in columns
    assert "environment" not in ddl


async def test_old_chat_database_is_untouched(tmp_path: Path) -> None:
    chat_database = tmp_path / "chats.db"
    connection = sqlite3.connect(chat_database)
    try:
        connection.executescript(
            """
            CREATE TABLE chat_sessions (id TEXT PRIMARY KEY, title TEXT NOT NULL);
            CREATE TABLE chat_messages (id TEXT PRIMARY KEY, chat_id TEXT NOT NULL);
            CREATE TABLE job_runs (run_id TEXT PRIMARY KEY, spec TEXT NOT NULL);
            INSERT INTO chat_sessions (id, title) VALUES ('chat-1', 'Old chat');
            INSERT INTO chat_messages (id, chat_id) VALUES ('message-1', 'chat-1');
            INSERT INTO job_runs (run_id, spec) VALUES ('job-1', '{}');
            """
        )
        connection.commit()
        before_schema = list(connection.execute("SELECT name, sql FROM sqlite_master ORDER BY name"))
        before_counts = {
            table: connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("chat_sessions", "chat_messages", "job_runs")
        }
    finally:
        connection.close()
    before_bytes = chat_database.read_bytes()

    coding_store = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    await coding_store.open()
    await coding_store.close()

    assert chat_database.read_bytes() == before_bytes

    connection = sqlite3.connect(chat_database)
    try:
        after_schema = list(connection.execute("SELECT name, sql FROM sqlite_master ORDER BY name"))
        after_counts = {
            table: connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("chat_sessions", "chat_messages", "job_runs")
        }
    finally:
        connection.close()

    assert after_schema == before_schema
    assert after_counts == before_counts

    connection = sqlite3.connect(tmp_path / "coding.db")
    try:
        coding_tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    finally:
        connection.close()
    assert "coding_runs" in coding_tables
    assert "chat_sessions" not in coding_tables
    assert "job_runs" not in coding_tables


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes are not meaningful on Windows")
async def test_the_store_creates_a_private_database_directory(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "deeper" / "coding.db"
    coding_store = OrchidSQLiteCodingStore(path)
    await coding_store.open()
    await coding_store.close()

    assert path.is_file()
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes are not meaningful on Windows")
async def test_a_preexisting_shared_parent_keeps_its_mode(tmp_path: Path) -> None:
    parent = tmp_path / "shared"
    parent.mkdir()
    parent.chmod(0o755)
    other_file = parent / "other.txt"
    other_file.write_text("keep\n", encoding="utf-8")
    path = parent / "coding.db"
    path.write_bytes(b"")
    path.chmod(0o644)

    coding_store = OrchidSQLiteCodingStore(path)
    await coding_store.open()
    await coding_store.close()

    assert stat.S_IMODE(parent.stat().st_mode) == 0o755
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert other_file.read_text(encoding="utf-8") == "keep\n"


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes are not meaningful on Windows")
async def test_the_default_coding_home_is_tightened(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    default_home = home / ".orchid/coding"
    default_home.mkdir(parents=True)
    default_home.chmod(0o755)

    coding_store = OrchidSQLiteCodingStore()
    await coding_store.open()
    await coding_store.close()

    assert coding_store.path.parent == default_home.resolve()
    assert stat.S_IMODE(default_home.stat().st_mode) == 0o700
    assert stat.S_IMODE(coding_store.path.stat().st_mode) == 0o600


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes are not meaningful on Windows")
async def test_a_failed_open_still_tightens_a_created_database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "private" / "coding.db"
    coding_store = OrchidSQLiteCodingStore(path)

    async def fail_migration(connection: object) -> None:
        raise RuntimeError("migration failed")

    monkeypatch.setattr(coding_store, "_migrate", fail_migration)

    with pytest.raises(RuntimeError, match="migration failed"):
        await coding_store.open()

    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


async def test_refuses_to_use_a_chat_database(tmp_path: Path) -> None:
    chat_database = tmp_path / "chats.db"
    connection = sqlite3.connect(chat_database)
    try:
        connection.executescript(
            """
            CREATE TABLE chat_sessions (id TEXT PRIMARY KEY, title TEXT NOT NULL);
            CREATE TABLE chat_messages (id TEXT PRIMARY KEY, chat_id TEXT NOT NULL);
            CREATE TABLE job_runs (run_id TEXT PRIMARY KEY, spec TEXT NOT NULL);
            INSERT INTO chat_sessions (id, title) VALUES ('chat-1', 'Old chat');
            """
        )
        connection.commit()
        before_schema = list(connection.execute("SELECT name, sql FROM sqlite_master ORDER BY name"))
    finally:
        connection.close()
    before_bytes = chat_database.read_bytes()

    coding_store = OrchidSQLiteCodingStore(chat_database)
    with pytest.raises(StoreConflictError) as caught:
        await coding_store.open()

    assert caught.value.code == "store_conflict"
    assert "chat_sessions" in str(caught.value)
    assert chat_database.read_bytes() == before_bytes

    connection = sqlite3.connect(chat_database)
    try:
        after_schema = list(connection.execute("SELECT name, sql FROM sqlite_master ORDER BY name"))
    finally:
        connection.close()
    assert after_schema == before_schema
    assert "_coding_migrations" not in {name for name, _ in after_schema}
    assert "coding_runs" not in {name for name, _ in after_schema}


async def test_refuses_an_arbitrary_non_coding_database(tmp_path: Path) -> None:
    path = tmp_path / "other.db"
    connection = sqlite3.connect(path)
    try:
        connection.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT)")
        connection.commit()
    finally:
        connection.close()

    coding_store = OrchidSQLiteCodingStore(path)
    with pytest.raises(StoreConflictError) as caught:
        await coding_store.open()

    assert caught.value.code == "store_conflict"
    assert "non-coding table(s) users" in str(caught.value)


async def test_reserved_ingestion_manifest_is_named(tmp_path: Path) -> None:
    path = tmp_path / "events.db"
    connection = sqlite3.connect(path)
    try:
        connection.execute("CREATE TABLE ingestion_manifest (path TEXT PRIMARY KEY)")
        connection.commit()
    finally:
        connection.close()

    coding_store = OrchidSQLiteCodingStore(path)
    with pytest.raises(StoreConflictError) as caught:
        await coding_store.open()

    assert "ingestion_manifest" in str(caught.value)


async def test_refuses_a_mixed_chat_and_coding_database(tmp_path: Path) -> None:
    path = tmp_path / "mixed.db"
    coding_store = OrchidSQLiteCodingStore(path)
    await coding_store.open()
    await coding_store.close()

    connection = sqlite3.connect(path)
    try:
        connection.execute("CREATE TABLE chat_sessions (id TEXT PRIMARY KEY)")
        connection.commit()
    finally:
        connection.close()

    reopened = OrchidSQLiteCodingStore(path)
    with pytest.raises(StoreConflictError) as caught:
        await reopened.open()

    assert "mixes coding tables" in str(caught.value)
    assert "chat_sessions" in str(caught.value)

    connection = sqlite3.connect(path)
    try:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    finally:
        connection.close()
    assert "coding_runs" in tables


async def test_refuses_a_partial_coding_marker(tmp_path: Path) -> None:
    path = tmp_path / "partial.db"
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            """
            CREATE TABLE _coding_migrations (
                version TEXT PRIMARY KEY,
                description TEXT NOT NULL DEFAULT '',
                applied_at TEXT NOT NULL
            )
            """
        )
        connection.commit()
    finally:
        connection.close()

    coding_store = OrchidSQLiteCodingStore(path)
    with pytest.raises(StoreConflictError) as caught:
        await coding_store.open()

    message = str(caught.value)
    assert "expected coding table(s) are missing" in message
    assert "coding_runs" in message


async def test_refuses_a_coding_table_with_missing_columns(tmp_path: Path) -> None:
    path = tmp_path / "coding.db"
    coding_store = OrchidSQLiteCodingStore(path)
    await coding_store.open()
    await coding_store.close()

    connection = sqlite3.connect(path)
    try:
        connection.execute("ALTER TABLE coding_runs RENAME COLUMN report_path TO report_path_old")
        connection.commit()
    finally:
        connection.close()

    reopened = OrchidSQLiteCodingStore(path)
    with pytest.raises(StoreConflictError) as caught:
        await reopened.open()

    message = str(caught.value)
    assert "table coding_runs is missing expected column(s) report_path" in message


async def test_a_fresh_empty_database_is_allowed(tmp_path: Path) -> None:
    path = tmp_path / "empty.db"
    sqlite3.connect(path).close()

    coding_store = OrchidSQLiteCodingStore(path)
    await coding_store.open()
    await coding_store.create_run(make_run())
    assert (await coding_store.get_run("run-1")) is not None
    await coding_store.close()


async def test_a_normal_coding_database_reopens(tmp_path: Path) -> None:
    path = tmp_path / "coding.db"
    first = OrchidSQLiteCodingStore(path)
    await first.open()
    await first.create_run(make_run())
    await first.close()

    reopened = OrchidSQLiteCodingStore(path)
    await reopened.open()
    assert (await reopened.get_run("run-1")) is not None
    await reopened.close()


async def test_in_memory_store_works() -> None:
    coding_store = OrchidSQLiteCodingStore(":memory:")
    await coding_store.open()
    await coding_store.create_run(make_run())
    assert (await coding_store.get_run("run-1")) is not None
    await coding_store.close()


async def test_open_is_idempotent(store: OrchidSQLiteCodingStore) -> None:
    await store.open()
    await store.create_run(make_run())
    assert (await store.get_run("run-1")) is not None


async def _columns(store: OrchidSQLiteCodingStore, table: str) -> set[str]:
    connection = await aiosqlite.connect(store.path)
    try:
        cursor = await connection.execute(f"PRAGMA table_info({table})")
        return {row[1] for row in await cursor.fetchall()}
    finally:
        await connection.close()
