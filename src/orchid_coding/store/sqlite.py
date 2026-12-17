"""aiosqlite adapter for :class:`OrchidCodingStore`.

The adapter owns one connection for its lifetime, enables WAL and foreign keys,
and applies the package's own idempotent migrations on open. It refuses any
non-empty database that is not a coding store, and any database that mixes
coding tables with chat/event tables, so it never creates coding tables in
another component's database. The coding database is safe to delete.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar

import aiosqlite

from .base import (
    CodingApproval,
    CodingContextManifest,
    CodingDecision,
    CodingEdit,
    CodingHeartbeat,
    CodingJobBinding,
    CodingMemory,
    CodingRun,
    CodingRunEvent,
    CodingSession,
    CodingSkillActivation,
    CodingSymbolCache,
    CodingTask,
    CodingUsage,
    DecisionOutcome,
    HostToolInvocation,
    OrchidCodingStore,
    StoreConflictError,
    UsageWindow,
)
from .migrations import MIGRATIONS
from .migrations.v001_initial import EXPECTED_COLUMNS as V001_EXPECTED_COLUMNS
from .migrations.v001_initial import EXPECTED_TABLES as V001_EXPECTED_TABLES

__all__ = ["DEFAULT_CODING_DB_PATH", "OrchidSQLiteCodingStore"]

DEFAULT_CODING_DB_PATH = Path("~/.orchid/coding/coding.db")
_DEFAULT_CODING_HOME = DEFAULT_CODING_DB_PATH.parent

_RUN_COLUMNS = {
    "goal",
    "status",
    "workspace_path",
    "base_ref",
    "base_sha",
    "head_sha",
    "branch",
    "config_hash",
    "tenant_key",
    "report_path",
    "started_at",
    "finished_at",
}
_TASK_COLUMNS = {
    "sequence",
    "goal",
    "acceptance",
    "target_paths",
    "status",
    "attempts",
    "verifier_verdict",
    "payload",
}
_EDIT_AUTHORS = {"agent", "human"}

# Tables that prove a database belongs to the chat/event store rather than the
# coding store. The guard runs before any PRAGMA or migration writes.
_RESERVED_CHAT_TABLES = {
    "_migrations",
    "agent_configs",
    "chat_messages",
    "chat_sessions",
    "checkpoint_blobs",
    "checkpoint_migrations",
    "checkpoint_writes",
    "checkpoints",
    "conversation_summaries",
    "ingestion_manifest",
    "job_runs",
    "mcp_client_registrations",
    "mcp_gateway_auth_codes",
    "mcp_gateway_clients",
    "mcp_gateway_tokens",
    "mcp_oauth_tokens",
    "schedules",
    "signal_queue",
    "signal_queue_dead_letter",
    "signal_sources",
    "signals",
    "triggers",
    "writes",
}


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")


def _is_default_coding_home(path: Path) -> bool:
    return path.expanduser().resolve() == _DEFAULT_CODING_HOME.expanduser().resolve()


def _dump_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def _load_json(value: str | None, default: Any) -> Any:
    if value is None or value == "":
        return default
    return json.loads(value)


def _row_optional(row: Any, name: str) -> Any:
    try:
        return row[name]
    except (IndexError, KeyError):
        return None


def _run_from_row(row: Any) -> CodingRun:
    return CodingRun(
        id=row["id"],
        goal=row["goal"],
        status=row["status"],
        workspace_path=row["workspace_path"],
        base_ref=row["base_ref"],
        base_sha=row["base_sha"],
        head_sha=row["head_sha"],
        branch=row["branch"],
        config_hash=row["config_hash"],
        tenant_key=_row_optional(row, "tenant_key"),
        report_path=row["report_path"],
        started_at=row["started_at"],
        finished_at=row["finished_at"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _run_event_from_row(row: Any) -> CodingRunEvent:
    payload = _load_json(row["payload"], {})
    if not isinstance(payload, Mapping):
        payload = {"value": payload}
    return CodingRunEvent(
        run_id=row["run_id"],
        seq=int(row["seq"]),
        event_type=row["event_type"],
        payload=dict(payload),
        created_at=row["created_at"],
    )


def _task_from_row(row: Any) -> CodingTask:
    return CodingTask(
        id=row["id"],
        run_id=row["run_id"],
        sequence=row["sequence"],
        goal=row["goal"],
        status=row["status"],
        acceptance=tuple(_load_json(row["acceptance"], [])),
        target_paths=tuple(_load_json(row["target_paths"], [])),
        attempts=row["attempts"],
        verifier_verdict=row["verifier_verdict"],
        payload=_load_json(row["payload"], {}),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _edit_from_row(row: Any) -> CodingEdit:
    return CodingEdit(
        id=row["id"],
        run_id=row["run_id"],
        task_id=row["task_id"],
        path=row["path"],
        anchor=_load_json(row["anchor"], {}),
        op=row["op"],
        before_hash=row["before_hash"],
        after_hash=row["after_hash"],
        author=row["author"],
        rationale=row["rationale"],
        applied_at=row["applied_at"],
    )


def _approval_from_row(row: Any) -> CodingApproval:
    return CodingApproval(
        id=row["id"],
        run_id=row["run_id"],
        task_id=row["task_id"],
        kind=row["kind"],
        request=_load_json(row["request"], {}),
        decision=row["decision"],
        feedback=row["feedback"],
        edits=tuple(_load_json(row["edits_json"], [])),
        remember=bool(row["remember"]),
        created_at=row["created_at"],
        decided_at=row["decided_at"],
        resume_requested_at=row["resume_requested_at"],
    )


def _usage_from_row(row: Any) -> CodingUsage:
    return CodingUsage(
        id=row["id"],
        run_id=row["run_id"],
        agent=row["agent"],
        role=row["role"],
        model=row["model"],
        window_key=row["window_key"],
        prompt_tokens=row["prompt_tokens"],
        completion_tokens=row["completion_tokens"],
        estimated=bool(row["estimated"]),
        created_at=row["created_at"],
    )


def _manifest_from_row(row: Any) -> CodingContextManifest:
    return CodingContextManifest(
        id=row["id"],
        run_id=row["run_id"],
        task_id=row["task_id"],
        included=tuple(_load_json(row["included"], [])),
        dropped=tuple(_load_json(row["dropped"], [])),
        segment_tokens=_load_json(row["segment_tokens"], {}),
        created_at=row["created_at"],
    )


def _symbol_cache_from_row(row: Any) -> CodingSymbolCache:
    payload = _load_json(row["symbols"], {})
    return CodingSymbolCache(
        repo_root=row["repo_root"],
        path=row["path"],
        sha256=row["sha256"],
        symbols=payload if isinstance(payload, Mapping) else {"value": payload},
        updated_at=row["updated_at"],
        backend_version=_row_optional(row, "backend_version") or "",
        scope_hash=_row_optional(row, "scope_hash") or "",
        target_include_hash=_row_optional(row, "target_include_hash") or "",
        target_exclude_hash=_row_optional(row, "target_exclude_hash") or "",
        last_used_at=_row_optional(row, "last_used_at"),
    )


def _memory_from_row(row: Any) -> CodingMemory:
    try:
        evidence = _load_json(row["evidence_json"], [])
    except (IndexError, KeyError):
        evidence = []
    try:
        provenance = _load_json(row["provenance_json"], [])
    except (IndexError, KeyError):
        provenance = []
    return CodingMemory(
        id=row["id"],
        scope=row["scope"] or "run",
        statement=row["statement"] or row["content"] or "",
        created_at=row["created_at"],
        kind=row["kind"],
        source_scope=row["source_scope"],
        proposed_scope=row["proposed_scope"],
        confidence=row["confidence"],
        evidence=tuple(item for item in evidence if isinstance(item, Mapping)),
        provenance=tuple(str(item) for item in provenance),
        status=row["status"] or "active",
        expires_at=row["expires_at"],
        promoted_at=row["promoted_at"],
        updated_at=row["updated_at"] or row["created_at"],
        tenant_key=_row_optional(row, "tenant_key"),
    )


def _skill_activation_from_row(row: Any) -> CodingSkillActivation:
    return CodingSkillActivation(
        id=row["id"],
        run_id=row["run_id"] or "",
        task_id=row["task_id"],
        skill=row["skill"],
        source_path=row["source_path"],
        body_sha256=row["body_sha256"],
        outcome=row["outcome"],
        skipped_commands=tuple(_load_json(row["skipped_commands_json"], [])),
        activated_at=row["activated_at"],
    )


def _decision_from_row(row: Any) -> CodingDecision:
    return CodingDecision(
        id=row["id"],
        run_id=row["run_id"],
        task_id=row["task_id"],
        point=row["point"],
        provider=row["provider"],
        model=row["model"],
        latency_ms=row["latency_ms"],
        confidence=row["confidence"],
        outcome=row["outcome"],
        fallback=bool(row["fallback"]),
        created_at=row["created_at"],
    )


def _heartbeat_from_row(row: Any) -> CodingHeartbeat:
    return CodingHeartbeat(run_id=row["run_id"], beat_at=row["beat_at"], host=row["host"], pid=row["pid"])


def _binding_from_row(row: Any) -> CodingJobBinding:
    return CodingJobBinding(
        run_id=row["run_id"],
        job_run_id=row["job_run_id"],
        attempt_number=row["attempt_number"],
        trigger_id=row["trigger_id"],
        bound_at=row["bound_at"],
    )


def _session_from_row(row: Any) -> CodingSession:
    return CodingSession(
        id=row["id"],
        workspace=row["workspace"],
        branch=row["branch"],
        current_run_id=row["current_run_id"],
        lane=row["lane"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _host_tool_from_row(row: Any) -> HostToolInvocation:
    return HostToolInvocation(
        id=row["id"],
        run_id=row["run_id"],
        tool=row["tool"],
        argv=tuple(_load_json(row["argv"], [])),
        cwd=row["cwd"],
        exit_code=row["exit_code"],
        duration_ms=row["duration_ms"],
        approver=row["approver"],
        invoked_at=row["invoked_at"],
    )


# ORCHID-MEM: 01a26995-fefb-73c2-8504-ed9e1291c7b6 — SQLite adapter: WAL, foreign keys, idempotent migrations and the approval CAS.
class OrchidSQLiteCodingStore(OrchidCodingStore):
    """SQLite-backed coding store with idempotent, package-owned migrations."""

    def __init__(self, path: str | Path = DEFAULT_CODING_DB_PATH) -> None:
        self._path = Path(path).expanduser()
        self._connection: aiosqlite.Connection | None = None
        self._open_lock = asyncio.Lock()
        self._event_lock = asyncio.Lock()
        self._symbol_cache_lock = asyncio.Lock()

    @property
    def path(self) -> Path:
        return self._path

    @property
    def _is_memory(self) -> bool:
        return str(self._path) == ":memory:"

    async def open(self) -> None:
        async with self._open_lock:
            if self._connection is not None:
                return
            created_database = not self._is_memory and not self._path.exists()
            created_parent = False
            if not self._is_memory:
                parent = self._path.parent
                if not parent.exists():
                    parent.mkdir(parents=True, mode=0o700)
                    created_parent = True
                    self._chmod(parent, 0o700)
            connection = await aiosqlite.connect(str(self._path))
            try:
                connection.row_factory = aiosqlite.Row
                await self._guard_database(connection)
                await connection.execute("PRAGMA foreign_keys = ON")
                await connection.execute("PRAGMA busy_timeout = 5000")
                if not self._is_memory:
                    cursor = await connection.execute("PRAGMA journal_mode = WAL")
                    await cursor.fetchone()
                await self._migrate(connection)
                await connection.commit()
            except Exception:
                if created_database and not self._is_memory:
                    self._chmod(self._path, 0o600)
                await connection.close()
                raise
            self._connection = connection
            if not self._is_memory:
                if created_parent or _is_default_coding_home(self._path.parent):
                    self._chmod(self._path.parent, 0o700)
                self._chmod(self._path, 0o600)

    @staticmethod
    def _chmod(path: Path, mode: int) -> None:
        try:
            path.chmod(mode)
        except OSError:
            pass

    async def close(self) -> None:
        async with self._open_lock:
            if self._connection is not None:
                await self._connection.close()
                self._connection = None

    def _conn(self) -> aiosqlite.Connection:
        if self._connection is None:
            raise RuntimeError("coding store is not open; call open() or use async with")
        return self._connection

    async def _migrate(self, connection: aiosqlite.Connection) -> None:
        await connection.execute(
            """
            CREATE TABLE IF NOT EXISTS _coding_migrations (
                version      TEXT PRIMARY KEY,
                description  TEXT NOT NULL DEFAULT '',
                applied_at   TEXT NOT NULL
            )
            """
        )
        cursor = await connection.execute("SELECT version FROM _coding_migrations")
        applied = {row["version"] for row in await cursor.fetchall()}
        for migration in MIGRATIONS:
            if migration.VERSION in applied:
                continue
            await migration.up(connection)
            await connection.execute(
                "INSERT INTO _coding_migrations (version, description, applied_at) VALUES (?, ?, ?)",
                (migration.VERSION, migration.DESCRIPTION, _now()),
            )
            await connection.commit()

    async def _guard_database(self, connection: aiosqlite.Connection) -> None:
        cursor = await connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        tables = {row["name"] for row in await cursor.fetchall()}
        conflicts = sorted(tables & _RESERVED_CHAT_TABLES)
        if "_coding_migrations" not in tables:
            if not tables:
                return
            if conflicts:
                detail = f"contains reserved chat/event table(s) {', '.join(conflicts)}"
            else:
                detail = f"contains non-coding table(s) {', '.join(sorted(tables))}"
            raise StoreConflictError(
                f"refusing to use {self._path} as a coding store: it {detail} and no "
                "_coding_migrations; configure a separate coding.store.path"
            )
        if conflicts:
            raise StoreConflictError(
                f"refusing to use {self._path} as a coding store: it mixes coding tables with "
                f"reserved chat/event table(s) {', '.join(conflicts)}; "
                "configure a separate coding.store.path"
            )
        missing = sorted(V001_EXPECTED_TABLES - tables)
        if missing:
            raise StoreConflictError(
                f"refusing to use {self._path} as a coding store: _coding_migrations exists but "
                f"expected coding table(s) are missing: {', '.join(missing)}; "
                "delete the file or restore it from a valid coding database"
            )
        for table, expected_columns in V001_EXPECTED_COLUMNS.items():
            cursor = await connection.execute(f"PRAGMA table_info({table})")
            actual_columns = {row["name"] for row in await cursor.fetchall()}
            missing_columns = sorted(expected_columns - actual_columns)
            if missing_columns:
                raise StoreConflictError(
                    f"refusing to use {self._path} as a coding store: table {table} is missing "
                    f"expected column(s) {', '.join(missing_columns)}; "
                    "delete the file or restore it from a valid coding database"
                )

    async def _fetchone(self, sql: str, parameters: Sequence[Any] = ()) -> Any:
        cursor = await self._conn().execute(sql, tuple(parameters))
        return await cursor.fetchone()

    async def _fetchall(self, sql: str, parameters: Sequence[Any] = ()) -> list[Any]:
        cursor = await self._conn().execute(sql, tuple(parameters))
        return list(await cursor.fetchall())

    @staticmethod
    def _reject_unknown(changes: Mapping[str, Any], allowed: set[str], table: str) -> None:
        unknown = sorted(set(changes) - allowed)
        if unknown:
            raise ValueError(
                f"unknown {table} update field(s): {', '.join(unknown)}; allowed: {', '.join(sorted(allowed))}"
            )

    # ── Runs ──────────────────────────────────────────────────────────────

    async def create_run(self, run: CodingRun) -> CodingRun:
        connection = self._conn()
        await connection.execute(
            """
            INSERT INTO coding_runs (
                id, goal, status, workspace_path, base_ref, base_sha, head_sha,
                branch, config_hash, tenant_key, report_path, started_at, finished_at,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run.id,
                run.goal,
                run.status,
                run.workspace_path,
                run.base_ref,
                run.base_sha,
                run.head_sha,
                run.branch,
                run.config_hash,
                run.tenant_key,
                run.report_path,
                run.started_at,
                run.finished_at,
                run.created_at,
                run.updated_at,
            ),
        )
        await connection.commit()
        return run

    async def update_run(self, run_id: str, *, at: str, **changes: Any) -> CodingRun:
        self._reject_unknown(changes, _RUN_COLUMNS, "coding_runs")
        connection = self._conn()
        assignments = ["updated_at = ?"]
        parameters: list[Any] = [at]
        for column, value in changes.items():
            assignments.append(f"{column} = ?")
            parameters.append(value)
        parameters.append(run_id)
        cursor = await connection.execute(
            f"UPDATE coding_runs SET {', '.join(assignments)} WHERE id = ?",
            tuple(parameters),
        )
        await connection.commit()
        if cursor.rowcount == 0:
            raise KeyError(f"coding run not found: {run_id}")
        row = await self._fetchone("SELECT * FROM coding_runs WHERE id = ?", (run_id,))
        return _run_from_row(row)

    async def get_run(self, run_id: str) -> CodingRun | None:
        row = await self._fetchone("SELECT * FROM coding_runs WHERE id = ?", (run_id,))
        return _run_from_row(row) if row is not None else None

    async def list_runs(self, *, status: str | None = None, limit: int | None = None) -> list[CodingRun]:
        if limit is not None and limit <= 0:
            raise ValueError("limit must be positive")
        sql = "SELECT * FROM coding_runs"
        parameters: list[Any] = []
        if status is not None:
            sql += " WHERE status = ?"
            parameters.append(status)
        sql += " ORDER BY created_at DESC, rowid DESC"
        if limit is not None:
            sql += " LIMIT ?"
            parameters.append(limit)
        return [_run_from_row(row) for row in await self._fetchall(sql, parameters)]

    # ── Durable run events ────────────────────────────────────────────────

    async def append_run_event(
        self,
        run_id: str,
        event_type: str,
        payload: Mapping[str, Any],
        *,
        at: str,
        retention_limit: int,
    ) -> CodingRunEvent:
        if not isinstance(run_id, str) or not run_id.strip():
            raise ValueError("run_id must be non-empty")
        if not isinstance(event_type, str) or not event_type.strip():
            raise ValueError("event_type must be non-empty")
        if not isinstance(payload, Mapping):
            raise TypeError("event payload must be a mapping")
        if not isinstance(retention_limit, int) or isinstance(retention_limit, bool) or retention_limit < 1:
            raise ValueError("retention_limit must be a positive integer")
        connection = self._conn()
        payload_text = _dump_json(dict(payload))
        stored_payload = _load_json(payload_text, {})
        if not isinstance(stored_payload, Mapping):
            stored_payload = {"value": stored_payload}
        async with self._event_lock:
            await connection.execute("BEGIN IMMEDIATE")
            try:
                row = await (
                    await connection.execute(
                        "SELECT COALESCE(MAX(seq), 0) AS max_seq FROM coding_run_events WHERE run_id = ?",
                        (run_id,),
                    )
                ).fetchone()
                seq = int(row["max_seq"]) + 1
                await connection.execute(
                    """
                    INSERT INTO coding_run_events (run_id, seq, event_type, payload, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (run_id, seq, event_type, payload_text, at),
                )
                count_row = await (
                    await connection.execute(
                        "SELECT COUNT(*) AS count FROM coding_run_events WHERE run_id = ?",
                        (run_id,),
                    )
                ).fetchone()
                excess = int(count_row["count"]) - retention_limit
                if excess > 0:
                    await connection.execute(
                        """
                        DELETE FROM coding_run_events
                        WHERE run_id = ? AND seq IN (
                            SELECT seq FROM coding_run_events
                            WHERE run_id = ?
                            ORDER BY seq ASC
                            LIMIT ?
                        )
                        """,
                        (run_id, run_id, excess),
                    )
                await connection.commit()
            except Exception:
                await connection.rollback()
                raise
        return CodingRunEvent(
            run_id=run_id,
            seq=seq,
            event_type=event_type,
            payload=dict(stored_payload),
            created_at=at,
        )

    async def list_run_events(
        self,
        run_id: str,
        *,
        after_seq: int = 0,
        limit: int | None = None,
    ) -> list[CodingRunEvent]:
        if not isinstance(after_seq, int) or isinstance(after_seq, bool) or after_seq < 0:
            raise ValueError("after_seq must be a non-negative integer")
        if limit is not None and (not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0):
            raise ValueError("limit must be positive")
        sql = "SELECT * FROM coding_run_events WHERE run_id = ? AND seq > ? ORDER BY seq ASC"
        parameters: list[Any] = [run_id, after_seq]
        if limit is not None:
            sql += " LIMIT ?"
            parameters.append(limit)
        return [_run_event_from_row(row) for row in await self._fetchall(sql, parameters)]

    async def run_event_bounds(self, run_id: str) -> tuple[int, int, int]:
        row = await self._fetchone(
            """
            SELECT MIN(seq) AS min_seq, MAX(seq) AS max_seq, COUNT(*) AS count
            FROM coding_run_events WHERE run_id = ?
            """,
            (run_id,),
        )
        count = int(row["count"] or 0)
        if count == 0:
            return (0, 0, 0)
        return (int(row["min_seq"]), int(row["max_seq"]), count)

    # ── Tasks ─────────────────────────────────────────────────────────────

    async def create_task(self, task: CodingTask) -> CodingTask:
        connection = self._conn()
        await connection.execute(
            """
            INSERT INTO coding_tasks (
                id, run_id, sequence, goal, acceptance, target_paths, status,
                attempts, verifier_verdict, payload, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                task.id,
                task.run_id,
                task.sequence,
                task.goal,
                _dump_json(list(task.acceptance)),
                _dump_json(list(task.target_paths)),
                task.status,
                task.attempts,
                task.verifier_verdict,
                _dump_json(dict(task.payload)),
                task.created_at,
                task.updated_at,
            ),
        )
        await connection.commit()
        return task

    async def update_task(self, task_id: str, *, at: str, **changes: Any) -> CodingTask:
        self._reject_unknown(changes, _TASK_COLUMNS, "coding_tasks")
        connection = self._conn()
        assignments = ["updated_at = ?"]
        parameters: list[Any] = [at]
        for column, value in changes.items():
            assignments.append(f"{column} = ?")
            if column in {"acceptance", "target_paths"}:
                parameters.append(_dump_json(list(value)))
            elif column == "payload":
                parameters.append(_dump_json(dict(value)))
            else:
                parameters.append(value)
        parameters.append(task_id)
        cursor = await connection.execute(
            f"UPDATE coding_tasks SET {', '.join(assignments)} WHERE id = ?",
            tuple(parameters),
        )
        await connection.commit()
        if cursor.rowcount == 0:
            raise KeyError(f"coding task not found: {task_id}")
        row = await self._fetchone("SELECT * FROM coding_tasks WHERE id = ?", (task_id,))
        return _task_from_row(row)

    async def list_tasks(self, run_id: str) -> list[CodingTask]:
        rows = await self._fetchall(
            "SELECT * FROM coding_tasks WHERE run_id = ? ORDER BY sequence ASC, rowid ASC",
            (run_id,),
        )
        return [_task_from_row(row) for row in rows]

    # ── Edit journal ──────────────────────────────────────────────────────

    async def record_edit(self, edit: CodingEdit) -> CodingEdit:
        if edit.author not in _EDIT_AUTHORS:
            raise ValueError(f"coding edit author must be one of {sorted(_EDIT_AUTHORS)}, got {edit.author!r}")
        connection = self._conn()
        await connection.execute(
            """
            INSERT INTO coding_edits (
                id, run_id, task_id, path, anchor, op, before_hash,
                after_hash, author, rationale, applied_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                edit.id,
                edit.run_id,
                edit.task_id,
                edit.path,
                _dump_json(dict(edit.anchor)),
                edit.op,
                edit.before_hash,
                edit.after_hash,
                edit.author,
                edit.rationale,
                edit.applied_at,
            ),
        )
        await connection.commit()
        return edit

    async def list_edits(self, run_id: str) -> list[CodingEdit]:
        rows = await self._fetchall(
            "SELECT * FROM coding_edits WHERE run_id = ? ORDER BY applied_at ASC, rowid ASC",
            (run_id,),
        )
        return [_edit_from_row(row) for row in rows]

    # ── Approvals ─────────────────────────────────────────────────────────

    async def create_approval(self, approval: CodingApproval) -> CodingApproval:
        connection = self._conn()
        await connection.execute(
            """
            INSERT INTO coding_approvals (
                id, run_id, task_id, kind, request, decision, feedback,
                edits_json, remember, created_at, decided_at, resume_requested_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                approval.id,
                approval.run_id,
                approval.task_id,
                approval.kind,
                _dump_json(dict(approval.request)),
                approval.decision,
                approval.feedback,
                _dump_json([dict(edit) for edit in approval.edits]),
                int(approval.remember),
                approval.created_at,
                approval.decided_at,
                approval.resume_requested_at,
            ),
        )
        await connection.commit()
        return approval

    async def get_pending_approval(self, run_id: str) -> CodingApproval | None:
        row = await self._fetchone(
            """
            SELECT * FROM coding_approvals
            WHERE run_id = ? AND decided_at IS NULL
            ORDER BY created_at DESC, rowid DESC
            LIMIT 1
            """,
            (run_id,),
        )
        return _approval_from_row(row) if row is not None else None

    async def decide_approval(
        self,
        approval_id: str,
        decision: str,
        *,
        at: str,
        feedback: str | None = None,
        edits: Sequence[Mapping[str, Any]] = (),
        remember: bool = False,
    ) -> DecisionOutcome:
        if not decision or not decision.strip():
            raise ValueError("approval decision must be non-empty")
        connection = self._conn()
        cursor = await connection.execute(
            """
            UPDATE coding_approvals
            SET decision = ?, feedback = ?, edits_json = ?, remember = ?, decided_at = ?
            WHERE id = ? AND decided_at IS NULL
            """,
            (
                decision,
                feedback,
                _dump_json([dict(edit) for edit in edits]),
                int(remember),
                at,
                approval_id,
            ),
        )
        await connection.commit()
        if cursor.rowcount == 1:
            return "decided"
        row = await self._fetchone("SELECT decision FROM coding_approvals WHERE id = ?", (approval_id,))
        if row is None:
            return "not_found"
        return "already_decided" if row["decision"] == decision else "conflict"

    async def list_approvals(self, run_id: str) -> list[CodingApproval]:
        rows = await self._fetchall(
            "SELECT * FROM coding_approvals WHERE run_id = ? ORDER BY created_at ASC, rowid ASC",
            (run_id,),
        )
        return [_approval_from_row(row) for row in rows]

    async def mark_resume_requested(self, approval_id: str, *, at: str) -> bool:
        connection = self._conn()
        cursor = await connection.execute(
            "UPDATE coding_approvals SET resume_requested_at = ? WHERE id = ? AND resume_requested_at IS NULL",
            (at, approval_id),
        )
        await connection.commit()
        return cursor.rowcount == 1

    async def find_unresumed_approvals(self) -> list[CodingApproval]:
        rows = await self._fetchall(
            """
            SELECT a.* FROM coding_approvals AS a
            WHERE a.decided_at IS NOT NULL
              AND a.resume_requested_at IS NULL
              AND NOT EXISTS (
                  SELECT 1 FROM coding_job_bindings AS b
                  WHERE b.run_id = a.run_id AND b.bound_at >= a.decided_at
              )
            ORDER BY a.decided_at ASC, a.rowid ASC
            """
        )
        return [_approval_from_row(row) for row in rows]

    # ── Usage, context, decisions ─────────────────────────────────────────

    async def record_usage(self, usage: CodingUsage) -> CodingUsage:
        connection = self._conn()
        await connection.execute(
            """
            INSERT INTO coding_llm_usage (
                id, run_id, agent, role, model, window_key,
                prompt_tokens, completion_tokens, estimated, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                usage.id,
                usage.run_id,
                usage.agent,
                usage.role,
                usage.model,
                usage.window_key,
                usage.prompt_tokens,
                usage.completion_tokens,
                int(usage.estimated),
                usage.created_at,
            ),
        )
        await connection.commit()
        return usage

    async def usage_windows(self, *, run_id: str | None = None) -> list[UsageWindow]:
        sql = """
            SELECT window_key, model, role,
                   SUM(prompt_tokens) AS prompt_tokens,
                   SUM(completion_tokens) AS completion_tokens,
                   COUNT(*) AS calls,
                   SUM(
                       CASE WHEN estimated = 1
                            THEN prompt_tokens + completion_tokens
                            ELSE 0 END
                   ) AS estimated_tokens,
                   SUM(CASE WHEN estimated = 1 THEN 1 ELSE 0 END) AS estimated_calls
            FROM coding_llm_usage
        """
        parameters: list[Any] = []
        if run_id is not None:
            sql += " WHERE run_id = ?"
            parameters.append(run_id)
        sql += " GROUP BY window_key, model, role ORDER BY window_key ASC, model ASC, role ASC"
        rows = await self._fetchall(sql, parameters)
        return [
            UsageWindow(
                window_key=row["window_key"],
                model=row["model"],
                role=row["role"],
                prompt_tokens=row["prompt_tokens"],
                completion_tokens=row["completion_tokens"],
                calls=row["calls"],
                estimated_tokens=row["estimated_tokens"],
                estimated_calls=row["estimated_calls"],
            )
            for row in rows
        ]

    async def record_context_manifest(self, manifest: CodingContextManifest) -> CodingContextManifest:
        connection = self._conn()
        await connection.execute(
            """
            INSERT INTO coding_context_manifests (
                id, run_id, task_id, included, dropped, segment_tokens, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                manifest.id,
                manifest.run_id,
                manifest.task_id,
                _dump_json([dict(symbol) for symbol in manifest.included]),
                _dump_json([dict(symbol) for symbol in manifest.dropped]),
                _dump_json(dict(manifest.segment_tokens)),
                manifest.created_at,
            ),
        )
        await connection.commit()
        return manifest

    async def list_context_manifests(self, run_id: str) -> list[CodingContextManifest]:
        rows = await self._fetchall(
            "SELECT * FROM coding_context_manifests WHERE run_id = ? ORDER BY created_at ASC, rowid ASC",
            (run_id,),
        )
        return [_manifest_from_row(row) for row in rows]

    # ── Memory promotion ─────────────────────────────────────────────────

    _MEMORY_FIELDS: ClassVar[set[str]] = {
        "kind",
        "statement",
        "source_scope",
        "proposed_scope",
        "confidence",
        "evidence",
        "provenance",
        "status",
        "expires_at",
        "promoted_at",
        "tenant_key",
    }

    async def record_memory(self, item: CodingMemory) -> CodingMemory:
        if not item.statement.strip():
            raise ValueError("memory statement must be non-empty")
        connection = self._conn()
        await connection.execute(
            """
            INSERT OR REPLACE INTO coding_memory (
                id, scope, content, statement, kind, source_scope, proposed_scope,
                confidence, evidence_json, provenance_json, status, expires_at,
                promoted_at, created_at, updated_at, tenant_key
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                item.id,
                item.scope,
                item.statement,
                item.statement,
                item.kind,
                item.source_scope,
                item.proposed_scope,
                item.confidence,
                _dump_json([dict(entry) for entry in item.evidence]),
                _dump_json(list(item.provenance)),
                item.status,
                item.expires_at,
                item.promoted_at,
                item.created_at,
                item.updated_at or item.created_at,
                item.tenant_key,
            ),
        )
        await connection.commit()
        return item

    async def get_memory(self, memory_id: str) -> CodingMemory | None:
        row = await self._fetchone("SELECT * FROM coding_memory WHERE id = ?", (memory_id,))
        return _memory_from_row(row) if row is not None else None

    async def list_memory(
        self,
        *,
        scope: str | None = None,
        status: str | None = None,
        tenant_key: str | None = None,
    ) -> list[CodingMemory]:
        sql = "SELECT * FROM coding_memory"
        clauses: list[str] = []
        parameters: list[Any] = []
        if scope is not None:
            clauses.append("scope = ?")
            parameters.append(scope)
        if status is not None:
            clauses.append("status = ?")
            parameters.append(status)
        if tenant_key is not None:
            clauses.append("tenant_key = ?")
            parameters.append(tenant_key)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY created_at ASC, rowid ASC"
        return [_memory_from_row(row) for row in await self._fetchall(sql, parameters)]

    async def update_memory(self, memory_id: str, *, at: str, **changes: Any) -> CodingMemory:
        self._reject_unknown(changes, self._MEMORY_FIELDS, "coding_memory")
        assignments = ["updated_at = ?"]
        parameters: list[Any] = [at]
        for column, value in changes.items():
            if column == "statement":
                assignments.extend(["statement = ?", "content = ?"])
                parameters.extend([value, value])
            elif column == "evidence":
                assignments.append("evidence_json = ?")
                parameters.append(_dump_json([dict(entry) for entry in value]))
            elif column == "provenance":
                assignments.append("provenance_json = ?")
                parameters.append(_dump_json(list(value)))
            else:
                assignments.append(f"{column} = ?")
                parameters.append(value)
        parameters.append(memory_id)
        cursor = await self._conn().execute(
            f"UPDATE coding_memory SET {', '.join(assignments)} WHERE id = ?",
            tuple(parameters),
        )
        await self._conn().commit()
        if cursor.rowcount == 0:
            raise KeyError(f"coding memory not found: {memory_id}")
        row = await self._fetchone("SELECT * FROM coding_memory WHERE id = ?", (memory_id,))
        return _memory_from_row(row)

    # ── Skill activations ────────────────────────────────────────────────

    async def record_skill_activation(self, activation: CodingSkillActivation) -> CodingSkillActivation:
        if not activation.skill.strip():
            raise ValueError("skill name must be non-empty")
        connection = self._conn()
        await connection.execute(
            """
            INSERT INTO coding_skill_activations (
                id, run_id, task_id, skill, source_path, body_sha256,
                outcome, skipped_commands_json, activated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                activation.id,
                activation.run_id,
                activation.task_id,
                activation.skill,
                activation.source_path,
                activation.body_sha256,
                activation.outcome,
                _dump_json(list(activation.skipped_commands)),
                activation.activated_at,
            ),
        )
        await connection.commit()
        return activation

    async def list_skill_activations(self, run_id: str) -> list[CodingSkillActivation]:
        rows = await self._fetchall(
            "SELECT * FROM coding_skill_activations WHERE run_id = ? ORDER BY activated_at ASC, rowid ASC",
            (run_id,),
        )
        return [_skill_activation_from_row(row) for row in rows]

    # ── Symbol cache ─────────────────────────────────────────────────────

    async def get_symbol_cache(
        self,
        repo_root: str,
        path: str,
        sha256: str,
        *,
        backend_version: str = "",
        scope_hash: str = "",
        target_include_hash: str = "",
        target_exclude_hash: str = "",
    ) -> CodingSymbolCache | None:
        filters = ["repo_root = ?", "path = ?", "sha256 = ?"]
        parameters: list[Any] = [repo_root, path, sha256]
        for column, value in (
            ("backend_version", backend_version),
            ("scope_hash", scope_hash),
            ("target_include_hash", target_include_hash),
            ("target_exclude_hash", target_exclude_hash),
        ):
            if not isinstance(value, str):
                raise ValueError(f"{column} must be a string")  # noqa: TRY004 - public validation
            if value:
                filters.append(f"{column} = ?")
                parameters.append(value)
        row = await self._fetchone(
            f"SELECT * FROM coding_symbol_cache WHERE {' AND '.join(filters)}",
            parameters,
        )
        return None if row is None else _symbol_cache_from_row(row)

    async def put_symbol_cache(self, entry: CodingSymbolCache) -> CodingSymbolCache:
        for field_name in (
            "repo_root",
            "path",
            "sha256",
            "updated_at",
            "backend_version",
            "scope_hash",
            "target_include_hash",
            "target_exclude_hash",
        ):
            if not isinstance(getattr(entry, field_name), str):
                raise ValueError(f"symbol cache {field_name} must be a string")  # noqa: TRY004
        if entry.last_used_at is not None and not isinstance(entry.last_used_at, str):
            raise ValueError("symbol cache last_used_at must be a string or None")
        connection = self._conn()
        async with self._symbol_cache_lock:
            await connection.execute(
                "DELETE FROM coding_symbol_cache WHERE repo_root = ? AND path = ? AND sha256 <> ?",
                (entry.repo_root, entry.path, entry.sha256),
            )
            await connection.execute(
                """
                INSERT OR REPLACE INTO coding_symbol_cache (
                    repo_root, path, sha256, symbols, updated_at,
                    backend_version, scope_hash, target_include_hash, target_exclude_hash, last_used_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry.repo_root,
                    entry.path,
                    entry.sha256,
                    _dump_json(dict(entry.symbols)),
                    entry.updated_at,
                    entry.backend_version,
                    entry.scope_hash,
                    entry.target_include_hash,
                    entry.target_exclude_hash,
                    entry.last_used_at,
                ),
            )
            await connection.commit()
        return entry

    async def list_symbol_cache(
        self,
        repo_root: str,
        *,
        scope_hash: str = "",
        backend_version: str = "",
    ) -> list[CodingSymbolCache]:
        filters = ["repo_root = ?"]
        parameters: list[Any] = [repo_root]
        for column, value in (("scope_hash", scope_hash), ("backend_version", backend_version)):
            if not isinstance(value, str):
                raise ValueError(f"{column} must be a string")  # noqa: TRY004 - public validation
            if value:
                filters.append(f"{column} = ?")
                parameters.append(value)
        rows = await self._fetchall(
            f"SELECT * FROM coding_symbol_cache WHERE {' AND '.join(filters)} ORDER BY path ASC, sha256 ASC",
            parameters,
        )
        return [_symbol_cache_from_row(row) for row in rows]

    async def list_symbol_cache_paths(self, repo_root: str) -> list[str]:
        rows = await self._fetchall(
            "SELECT path FROM coding_symbol_cache WHERE repo_root = ? ORDER BY path ASC, sha256 ASC",
            (repo_root,),
        )
        return [str(row["path"]) for row in rows]

    async def delete_symbol_cache(
        self,
        repo_root: str,
        paths: Sequence[str],
        *,
        scope_hash: str = "",
        backend_version: str = "",
    ) -> int:
        if isinstance(paths, (str, bytes, bytearray)):
            raise ValueError("paths must be a sequence of repository-relative paths")  # noqa: TRY004
        materialised = list(paths)
        for path in materialised:
            if not isinstance(path, str):
                raise ValueError("paths entries must be strings")  # noqa: TRY004
        for column, value in (("scope_hash", scope_hash), ("backend_version", backend_version)):
            if not isinstance(value, str):
                raise ValueError(f"{column} must be a string")  # noqa: TRY004 - public validation
        if not materialised:
            return 0
        connection = self._conn()
        deleted = 0
        extra_filters: list[str] = []
        extra_values: list[Any] = []
        if scope_hash:
            extra_filters.append("scope_hash = ?")
            extra_values.append(scope_hash)
        if backend_version:
            extra_filters.append("backend_version = ?")
            extra_values.append(backend_version)
        async with self._symbol_cache_lock:
            for start in range(0, len(materialised), 500):
                chunk = materialised[start : start + 500]
                placeholders = ", ".join("?" for _ in chunk)
                clauses = ["repo_root = ?", f"path IN ({placeholders})", *extra_filters]
                cursor = await connection.execute(
                    f"DELETE FROM coding_symbol_cache WHERE {' AND '.join(clauses)}",
                    [repo_root, *chunk, *extra_values],
                )
                deleted += max(0, cursor.rowcount)
            await connection.commit()
        return deleted

    async def prune_symbol_cache(self, repo_root: str, max_entries: int) -> int:
        if isinstance(max_entries, bool) or not isinstance(max_entries, int) or max_entries <= 0:
            raise ValueError("max_entries must be a positive integer")
        connection = self._conn()
        async with self._symbol_cache_lock:
            cursor = await connection.execute(
                """
                DELETE FROM coding_symbol_cache
                WHERE rowid IN (
                    SELECT rowid FROM coding_symbol_cache
                    WHERE repo_root = ?
                    ORDER BY COALESCE(last_used_at, updated_at) ASC, updated_at ASC,
                             path ASC, sha256 ASC
                    LIMIT MAX(0, (SELECT COUNT(*) FROM coding_symbol_cache WHERE repo_root = ?) - ?)
                )
                """,
                (repo_root, repo_root, max_entries),
            )
            removed = max(0, cursor.rowcount)
            await connection.commit()
        return removed

    async def symbol_cache_stats(self, repo_root: str | None = None) -> dict[str, int]:
        if repo_root is not None and not isinstance(repo_root, str):
            raise ValueError("repo_root must be a string or None")
        if repo_root is None:
            row = await self._fetchone(
                "SELECT COUNT(*) AS entries, COUNT(DISTINCT scope_hash) AS scopes FROM coding_symbol_cache"
            )
        else:
            row = await self._fetchone(
                "SELECT COUNT(*) AS entries, COUNT(DISTINCT scope_hash) AS scopes "
                "FROM coding_symbol_cache WHERE repo_root = ?",
                (repo_root,),
            )
        return {
            "entries": int(row["entries"] if row is not None else 0),
            "scopes": int(row["scopes"] if row is not None else 0),
        }

    async def record_decision(self, decision: CodingDecision) -> CodingDecision:
        connection = self._conn()
        await connection.execute(
            """
            INSERT INTO coding_decisions (
                id, run_id, task_id, point, provider, model, latency_ms,
                confidence, outcome, fallback, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                decision.id,
                decision.run_id,
                decision.task_id,
                decision.point,
                decision.provider,
                decision.model,
                decision.latency_ms,
                decision.confidence,
                decision.outcome,
                int(decision.fallback),
                decision.created_at,
            ),
        )
        await connection.commit()
        return decision

    async def list_decisions(self, run_id: str) -> list[CodingDecision]:
        rows = await self._fetchall(
            "SELECT * FROM coding_decisions WHERE run_id = ? ORDER BY created_at ASC, rowid ASC",
            (run_id,),
        )
        return [_decision_from_row(row) for row in rows]

    # ── Liveness and Bloom bindings ───────────────────────────────────────

    async def write_heartbeat(self, heartbeat: CodingHeartbeat) -> CodingHeartbeat:
        connection = self._conn()
        await connection.execute(
            """
            INSERT INTO coding_heartbeats (run_id, beat_at, host, pid)
            VALUES (?, ?, ?, ?)
            ON CONFLICT (run_id) DO UPDATE SET
                beat_at = excluded.beat_at,
                host = excluded.host,
                pid = excluded.pid
            """,
            (heartbeat.run_id, heartbeat.beat_at, heartbeat.host, heartbeat.pid),
        )
        await connection.commit()
        return heartbeat

    async def latest_heartbeat(self, run_id: str) -> CodingHeartbeat | None:
        row = await self._fetchone("SELECT * FROM coding_heartbeats WHERE run_id = ?", (run_id,))
        return _heartbeat_from_row(row) if row is not None else None

    async def bind_job(self, binding: CodingJobBinding) -> CodingJobBinding:
        connection = self._conn()
        await connection.execute(
            """
            INSERT INTO coding_job_bindings (job_run_id, attempt_number, run_id, trigger_id, bound_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT (job_run_id, attempt_number) DO NOTHING
            """,
            (
                binding.job_run_id,
                binding.attempt_number,
                binding.run_id,
                binding.trigger_id,
                binding.bound_at,
            ),
        )
        await connection.commit()
        row = await self._fetchone(
            "SELECT * FROM coding_job_bindings WHERE job_run_id = ? AND attempt_number = ?",
            (binding.job_run_id, binding.attempt_number),
        )
        if row is None:
            raise RuntimeError(f"coding job binding disappeared after insert: {binding.job_run_id}")
        stored = _binding_from_row(row)
        if stored.run_id != binding.run_id:
            raise ValueError(
                f"job run {binding.job_run_id!r} attempt {binding.attempt_number} "
                f"is already bound to coding run {stored.run_id!r}"
            )
        return stored

    async def get_job_binding(self, job_run_id: str, attempt_number: int = 1) -> CodingJobBinding | None:
        row = await self._fetchone(
            "SELECT * FROM coding_job_bindings WHERE job_run_id = ? AND attempt_number = ?",
            (job_run_id, attempt_number),
        )
        return _binding_from_row(row) if row is not None else None

    # ── Interactive sessions ──────────────────────────────────────────────

    async def create_session(self, session: CodingSession) -> CodingSession:
        connection = self._conn()
        await connection.execute(
            """
            INSERT INTO coding_sessions (
                id, workspace, branch, current_run_id, lane, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                session.id,
                session.workspace,
                session.branch,
                session.current_run_id,
                session.lane,
                session.created_at,
                session.updated_at,
            ),
        )
        await connection.commit()
        return session

    async def update_session(self, session: CodingSession) -> CodingSession:
        connection = self._conn()
        cursor = await connection.execute(
            """
            UPDATE coding_sessions
            SET workspace = ?, branch = ?, current_run_id = ?, lane = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                session.workspace,
                session.branch,
                session.current_run_id,
                session.lane,
                session.updated_at,
                session.id,
            ),
        )
        await connection.commit()
        if cursor.rowcount == 0:
            raise KeyError(f"coding session not found: {session.id}")
        return session

    async def list_sessions(self, *, workspace: str | None = None) -> list[CodingSession]:
        sql = "SELECT * FROM coding_sessions"
        parameters: list[Any] = []
        if workspace is not None:
            sql += " WHERE workspace = ?"
            parameters.append(workspace)
        sql += " ORDER BY updated_at DESC, rowid DESC"
        rows = await self._fetchall(sql, parameters)
        return [_session_from_row(row) for row in rows]

    # ── Host tool audit ───────────────────────────────────────────────────

    async def record_host_tool_invocation(self, invocation: HostToolInvocation) -> HostToolInvocation:
        connection = self._conn()
        await connection.execute(
            """
            INSERT INTO coding_host_tool_invocations (
                id, run_id, tool, argv, cwd, exit_code, duration_ms, approver, invoked_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                invocation.id,
                invocation.run_id,
                invocation.tool,
                _dump_json(list(invocation.argv)),
                invocation.cwd,
                invocation.exit_code,
                invocation.duration_ms,
                invocation.approver,
                invocation.invoked_at,
            ),
        )
        await connection.commit()
        return invocation

    async def list_host_tool_invocations(self, run_id: str) -> list[HostToolInvocation]:
        rows = await self._fetchall(
            "SELECT * FROM coding_host_tool_invocations WHERE run_id = ? ORDER BY invoked_at ASC, rowid ASC",
            (run_id,),
        )
        return [_host_tool_from_row(row) for row in rows]
