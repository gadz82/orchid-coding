"""Initial coding store schema.

The coding database is separate from every chat/event database. It is created
on first use, migrated in order, and safe to delete: it is run history, not a
system of record for another component.
"""

from __future__ import annotations

VERSION = "001"
DESCRIPTION = "Initial coding run, task, edit, approval and audit schema"

# Only the v001 columns are verified. A future migration that changes a v001
# table must extend this map; verifying later migration versions is a tracked
# follow-up rather than a silent assumption.
EXPECTED_COLUMNS: dict[str, frozenset[str]] = {
    "coding_runs": frozenset(
        {
            "id",
            "goal",
            "status",
            "workspace_path",
            "base_ref",
            "base_sha",
            "head_sha",
            "branch",
            "config_hash",
            "report_path",
            "started_at",
            "finished_at",
            "created_at",
            "updated_at",
        }
    ),
    "coding_tasks": frozenset(
        {
            "id",
            "run_id",
            "sequence",
            "goal",
            "acceptance",
            "target_paths",
            "status",
            "attempts",
            "verifier_verdict",
            "payload",
            "created_at",
            "updated_at",
        }
    ),
    "coding_edits": frozenset(
        {
            "id",
            "run_id",
            "task_id",
            "path",
            "anchor",
            "op",
            "before_hash",
            "after_hash",
            "author",
            "rationale",
            "applied_at",
        }
    ),
    "coding_approvals": frozenset(
        {
            "id",
            "run_id",
            "task_id",
            "kind",
            "request",
            "decision",
            "feedback",
            "edits_json",
            "remember",
            "created_at",
            "decided_at",
            "resume_requested_at",
        }
    ),
    "coding_llm_usage": frozenset(
        {
            "id",
            "run_id",
            "agent",
            "role",
            "model",
            "window_key",
            "prompt_tokens",
            "completion_tokens",
            "estimated",
            "created_at",
        }
    ),
    "coding_context_manifests": frozenset(
        {"id", "run_id", "task_id", "included", "dropped", "segment_tokens", "created_at"}
    ),
    "coding_symbol_cache": frozenset({"repo_root", "path", "sha256", "symbols", "updated_at"}),
    "coding_host_tool_invocations": frozenset(
        {"id", "run_id", "tool", "argv", "cwd", "exit_code", "duration_ms", "approver", "invoked_at"}
    ),
    "coding_heartbeats": frozenset({"run_id", "beat_at", "host", "pid"}),
    "coding_job_bindings": frozenset({"job_run_id", "attempt_number", "run_id", "trigger_id", "bound_at"}),
    "coding_decisions": frozenset(
        {
            "id",
            "run_id",
            "task_id",
            "point",
            "provider",
            "model",
            "latency_ms",
            "confidence",
            "outcome",
            "fallback",
            "created_at",
        }
    ),
    "coding_sessions": frozenset({"id", "workspace", "branch", "current_run_id", "lane", "created_at", "updated_at"}),
    "coding_skill_activations": frozenset({"id", "run_id", "skill", "activated_at"}),
    "coding_memory": frozenset({"id", "scope", "content", "created_at"}),
}

EXPECTED_TABLES = frozenset(EXPECTED_COLUMNS)

_SQLITE_UP = [
    # ── Runs ──────────────────────────────────────────────────────────────
    """
    CREATE TABLE IF NOT EXISTS coding_runs (
        id              TEXT PRIMARY KEY,
        goal            TEXT NOT NULL,
        status          TEXT NOT NULL,
        workspace_path  TEXT NOT NULL,
        base_ref        TEXT,
        base_sha        TEXT,
        head_sha        TEXT,
        branch          TEXT,
        config_hash     TEXT,
        report_path     TEXT,
        started_at      TEXT,
        finished_at     TEXT,
        created_at      TEXT NOT NULL,
        updated_at      TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS coding_runs_status_idx
        ON coding_runs (status, created_at DESC)
    """,
    # ── Tasks ─────────────────────────────────────────────────────────────
    """
    CREATE TABLE IF NOT EXISTS coding_tasks (
        id                TEXT PRIMARY KEY,
        run_id            TEXT NOT NULL REFERENCES coding_runs(id) ON DELETE CASCADE,
        sequence          INTEGER NOT NULL,
        goal              TEXT NOT NULL,
        acceptance        TEXT NOT NULL DEFAULT '[]',
        target_paths      TEXT NOT NULL DEFAULT '[]',
        status            TEXT NOT NULL,
        attempts          INTEGER NOT NULL DEFAULT 0,
        verifier_verdict  TEXT,
        payload           TEXT NOT NULL DEFAULT '{}',
        created_at        TEXT NOT NULL,
        updated_at        TEXT NOT NULL,
        UNIQUE (run_id, sequence)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS coding_tasks_run_idx
        ON coding_tasks (run_id, sequence)
    """,
    # ── Edit journal ──────────────────────────────────────────────────────
    """
    CREATE TABLE IF NOT EXISTS coding_edits (
        id           TEXT PRIMARY KEY,
        run_id       TEXT NOT NULL REFERENCES coding_runs(id) ON DELETE CASCADE,
        task_id      TEXT,
        path         TEXT NOT NULL,
        anchor       TEXT NOT NULL,
        op           TEXT NOT NULL,
        before_hash  TEXT,
        after_hash   TEXT,
        author       TEXT NOT NULL CHECK (author IN ('agent', 'human')),
        rationale    TEXT,
        applied_at   TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS coding_edits_run_idx
        ON coding_edits (run_id, applied_at)
    """,
    # ── Approvals ─────────────────────────────────────────────────────────
    """
    CREATE TABLE IF NOT EXISTS coding_approvals (
        id                   TEXT PRIMARY KEY,
        run_id               TEXT NOT NULL REFERENCES coding_runs(id) ON DELETE CASCADE,
        task_id              TEXT,
        kind                 TEXT NOT NULL,
        request              TEXT NOT NULL,
        decision             TEXT,
        feedback             TEXT,
        edits_json           TEXT NOT NULL DEFAULT '[]',
        remember             INTEGER NOT NULL DEFAULT 0,
        created_at           TEXT NOT NULL,
        decided_at           TEXT,
        resume_requested_at  TEXT
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS coding_approvals_run_idx
        ON coding_approvals (run_id, created_at)
    """,
    """
    CREATE INDEX IF NOT EXISTS coding_approvals_pending_idx
        ON coding_approvals (run_id)
        WHERE decided_at IS NULL
    """,
    # ── LLM usage ─────────────────────────────────────────────────────────
    """
    CREATE TABLE IF NOT EXISTS coding_llm_usage (
        id                 TEXT PRIMARY KEY,
        run_id             TEXT NOT NULL REFERENCES coding_runs(id) ON DELETE CASCADE,
        agent              TEXT NOT NULL,
        role               TEXT NOT NULL,
        model              TEXT NOT NULL,
        window_key         TEXT NOT NULL,
        prompt_tokens      INTEGER NOT NULL DEFAULT 0,
        completion_tokens  INTEGER NOT NULL DEFAULT 0,
        estimated          INTEGER NOT NULL DEFAULT 0,
        created_at         TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS coding_llm_usage_window_idx
        ON coding_llm_usage (window_key, created_at)
    """,
    """
    CREATE INDEX IF NOT EXISTS coding_llm_usage_run_idx
        ON coding_llm_usage (run_id, created_at)
    """,
    # ── Context manifests ─────────────────────────────────────────────────
    """
    CREATE TABLE IF NOT EXISTS coding_context_manifests (
        id              TEXT PRIMARY KEY,
        run_id          TEXT NOT NULL REFERENCES coding_runs(id) ON DELETE CASCADE,
        task_id         TEXT,
        included        TEXT NOT NULL DEFAULT '[]',
        dropped         TEXT NOT NULL DEFAULT '[]',
        segment_tokens  TEXT NOT NULL DEFAULT '{}',
        created_at      TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS coding_context_manifests_run_idx
        ON coding_context_manifests (run_id, created_at)
    """,
    # ── Symbol cache (lives in the store, never in the worktree) ──────────
    """
    CREATE TABLE IF NOT EXISTS coding_symbol_cache (
        repo_root   TEXT NOT NULL,
        path        TEXT NOT NULL,
        sha256      TEXT NOT NULL,
        symbols     TEXT NOT NULL,
        updated_at  TEXT NOT NULL,
        PRIMARY KEY (repo_root, path, sha256)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS coding_symbol_cache_lookup_idx
        ON coding_symbol_cache (repo_root, path)
    """,
    # ── Host tool audit ───────────────────────────────────────────────────
    """
    CREATE TABLE IF NOT EXISTS coding_host_tool_invocations (
        id           TEXT PRIMARY KEY,
        run_id       TEXT NOT NULL REFERENCES coding_runs(id) ON DELETE CASCADE,
        tool         TEXT NOT NULL,
        argv         TEXT NOT NULL,
        cwd          TEXT NOT NULL,
        exit_code    INTEGER,
        duration_ms  INTEGER,
        approver     TEXT,
        invoked_at   TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS coding_host_tool_invocations_run_idx
        ON coding_host_tool_invocations (run_id, invoked_at)
    """,
    # ── Heartbeats ────────────────────────────────────────────────────────
    """
    CREATE TABLE IF NOT EXISTS coding_heartbeats (
        run_id   TEXT PRIMARY KEY REFERENCES coding_runs(id) ON DELETE CASCADE,
        beat_at  TEXT NOT NULL,
        host     TEXT NOT NULL,
        pid      INTEGER NOT NULL
    )
    """,
    # ── Job bindings (deduplication key for resume) ───────────────────────
    """
    CREATE TABLE IF NOT EXISTS coding_job_bindings (
        job_run_id      TEXT NOT NULL,
        attempt_number  INTEGER NOT NULL,
        run_id          TEXT NOT NULL REFERENCES coding_runs(id) ON DELETE CASCADE,
        trigger_id      TEXT,
        bound_at        TEXT NOT NULL,
        PRIMARY KEY (job_run_id, attempt_number)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS coding_job_bindings_run_idx
        ON coding_job_bindings (run_id, bound_at)
    """,
    # ── Decisions ─────────────────────────────────────────────────────────
    """
    CREATE TABLE IF NOT EXISTS coding_decisions (
        id           TEXT PRIMARY KEY,
        run_id       TEXT NOT NULL REFERENCES coding_runs(id) ON DELETE CASCADE,
        task_id      TEXT,
        point        TEXT NOT NULL,
        provider     TEXT NOT NULL,
        model        TEXT,
        latency_ms   INTEGER,
        confidence   REAL,
        outcome      TEXT NOT NULL,
        fallback     INTEGER NOT NULL DEFAULT 0,
        created_at   TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS coding_decisions_run_idx
        ON coding_decisions (run_id, created_at)
    """,
    # ── Interactive sessions ──────────────────────────────────────────────
    """
    CREATE TABLE IF NOT EXISTS coding_sessions (
        id              TEXT PRIMARY KEY,
        workspace       TEXT NOT NULL,
        branch          TEXT,
        current_run_id  TEXT,
        lane            TEXT NOT NULL,
        created_at      TEXT NOT NULL,
        updated_at      TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS coding_sessions_workspace_idx
        ON coding_sessions (workspace, updated_at DESC)
    """,
    # ── Reserved v1 tables: created empty, no v0 writer ───────────────────
    """
    CREATE TABLE IF NOT EXISTS coding_skill_activations (
        id            TEXT PRIMARY KEY,
        run_id        TEXT,
        skill         TEXT NOT NULL,
        activated_at  TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS coding_memory (
        id          TEXT PRIMARY KEY,
        scope       TEXT,
        content     TEXT NOT NULL,
        created_at  TEXT NOT NULL
    )
    """,
]

# Reverse order so FK-dependent tables drop before their referents.
_DOWN = [
    "DROP TABLE IF EXISTS coding_memory",
    "DROP TABLE IF EXISTS coding_skill_activations",
    "DROP TABLE IF EXISTS coding_sessions",
    "DROP TABLE IF EXISTS coding_decisions",
    "DROP TABLE IF EXISTS coding_job_bindings",
    "DROP TABLE IF EXISTS coding_heartbeats",
    "DROP TABLE IF EXISTS coding_host_tool_invocations",
    "DROP TABLE IF EXISTS coding_symbol_cache",
    "DROP TABLE IF EXISTS coding_context_manifests",
    "DROP TABLE IF EXISTS coding_llm_usage",
    "DROP TABLE IF EXISTS coding_approvals",
    "DROP TABLE IF EXISTS coding_edits",
    "DROP TABLE IF EXISTS coding_tasks",
    "DROP TABLE IF EXISTS coding_runs",
]


async def up(conn) -> None:
    for statement in _SQLITE_UP:
        await conn.execute(statement)


async def down(conn) -> None:
    for statement in _DOWN:
        await conn.execute(statement)
