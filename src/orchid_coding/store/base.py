"""The coding store port.

The run session depends on :class:`OrchidCodingStore` only; the SQLite adapter
is one implementation. This module imports the standard library and ``typing``
only, so fakes and alternate adapters can replace the database without pulling
in ``aiosqlite`` or a schema.

Timestamps are ISO-8601 strings in UTC; the store persists text and never
invents ordering from a local clock.
"""

from __future__ import annotations

import types
from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Self

__all__ = [
    "CodingApproval",
    "CodingContextManifest",
    "CodingDecision",
    "CodingEdit",
    "CodingHeartbeat",
    "CodingJobBinding",
    "CodingMemory",
    "CodingRun",
    "CodingRunEvent",
    "CodingSession",
    "CodingSkillActivation",
    "CodingSymbolCache",
    "CodingTask",
    "CodingUsage",
    "DecisionOutcome",
    "HostToolInvocation",
    "OrchidCodingStore",
    "StoreConflictError",
    "UsageWindow",
]

DecisionOutcome = Literal["decided", "already_decided", "conflict", "not_found"]


class StoreConflictError(RuntimeError):
    """The configured database already belongs to another store.

    The coding store refuses to create its tables in a chat/event database;
    the operator must point ``coding.store.path`` at a separate file.
    """

    code = "store_conflict"


@dataclass(frozen=True, slots=True)
class CodingRunEvent:
    """One durable, ordered, redacted run-progress event."""

    run_id: str
    seq: int
    event_type: str
    payload: Mapping[str, Any]
    created_at: str

    @property
    def type(self) -> str:
        """Alias matching the public event envelope field name."""

        return self.event_type

    @property
    def timestamp(self) -> str:
        """Alias matching the public event envelope field name."""

        return self.created_at


@dataclass(frozen=True, slots=True)
class CodingRun:
    """One coding run; ``status`` is owned by the run session."""

    id: str
    goal: str
    status: str
    workspace_path: str
    created_at: str
    updated_at: str
    base_ref: str | None = None
    base_sha: str | None = None
    head_sha: str | None = None
    branch: str | None = None
    config_hash: str | None = None
    tenant_key: str | None = None
    report_path: str | None = None
    started_at: str | None = None
    finished_at: str | None = None


@dataclass(frozen=True, slots=True)
class CodingTask:
    """A planned task; ``sequence`` is the deterministic execution order."""

    id: str
    run_id: str
    sequence: int
    goal: str
    status: str
    created_at: str
    updated_at: str
    acceptance: tuple[str, ...] = ()
    target_paths: tuple[str, ...] = ()
    attempts: int = 0
    verifier_verdict: str | None = None
    payload: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class CodingEdit:
    """One journal entry; ``author`` is ``agent`` or ``human``."""

    id: str
    run_id: str
    path: str
    anchor: Mapping[str, Any]
    op: str
    author: str
    applied_at: str
    task_id: str | None = None
    before_hash: str | None = None
    after_hash: str | None = None
    rationale: str | None = None


@dataclass(frozen=True, slots=True)
class CodingApproval:
    """A human decision request. ``decided_at`` is the CAS guard."""

    id: str
    run_id: str
    kind: str
    request: Mapping[str, Any]
    created_at: str
    task_id: str | None = None
    decision: str | None = None
    feedback: str | None = None
    edits: tuple[Mapping[str, Any], ...] = ()
    remember: bool = False
    decided_at: str | None = None
    resume_requested_at: str | None = None


@dataclass(frozen=True, slots=True)
class CodingUsage:
    """One model call. ``window_key`` is ``"{kind}:{bucket}"``."""

    id: str
    run_id: str
    agent: str
    role: str
    model: str
    window_key: str
    prompt_tokens: int
    completion_tokens: int
    created_at: str
    estimated: bool = False


@dataclass(frozen=True, slots=True)
class UsageWindow:
    """Aggregated tokens and calls for one window/model/role tuple."""

    window_key: str
    model: str
    role: str
    prompt_tokens: int
    completion_tokens: int
    calls: int
    estimated_tokens: int
    estimated_calls: int


@dataclass(frozen=True, slots=True)
class CodingSymbolCache:
    """One parsed file entry, keyed by repository root, path, content hash and version/scope."""

    repo_root: str
    path: str
    sha256: str
    symbols: Mapping[str, Any]
    updated_at: str
    backend_version: str = ""
    scope_hash: str = ""
    target_include_hash: str = ""
    target_exclude_hash: str = ""
    last_used_at: str | None = None


@dataclass(frozen=True, slots=True)
class CodingContextManifest:
    """What the model saw for one task, including what was dropped."""

    id: str
    run_id: str
    created_at: str
    task_id: str | None = None
    included: tuple[Mapping[str, Any], ...] = ()
    dropped: tuple[Mapping[str, Any], ...] = ()
    segment_tokens: Mapping[str, int] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class CodingDecision:
    """A decision-point outcome; v0 rule outcomes use ``provider="(rule)"``."""

    id: str
    run_id: str
    point: str
    provider: str
    outcome: str
    created_at: str
    task_id: str | None = None
    model: str | None = None
    latency_ms: int | None = None
    confidence: float | None = None
    fallback: bool = False


@dataclass(frozen=True, slots=True)
class CodingHeartbeat:
    """Liveness for duplicate-start refusal and stale-run recovery."""

    run_id: str
    beat_at: str
    host: str
    pid: int


@dataclass(frozen=True, slots=True)
class CodingJobBinding:
    """The deduplication key between a Bloom job attempt and a coding run."""

    run_id: str
    job_run_id: str
    bound_at: str
    attempt_number: int = 1
    trigger_id: str | None = None


@dataclass(frozen=True, slots=True)
class CodingSession:
    """An interactive session, resumable after the terminal closes."""

    id: str
    workspace: str
    lane: str
    created_at: str
    updated_at: str
    branch: str | None = None
    current_run_id: str | None = None


@dataclass(frozen=True, slots=True)
class CodingMemory:
    """One promoted memory row; v0 rows expose their content as the statement."""

    id: str
    scope: str
    statement: str
    created_at: str
    kind: str | None = None
    source_scope: str | None = None
    proposed_scope: str | None = None
    confidence: float | None = None
    evidence: tuple[Mapping[str, Any], ...] = ()
    provenance: tuple[str, ...] = ()
    status: str = "active"
    expires_at: str | None = None
    promoted_at: str | None = None
    updated_at: str | None = None
    tenant_key: str | None = None


@dataclass(frozen=True, slots=True)
class CodingSkillActivation:
    """One skill activation journal row; the body itself is never stored."""

    id: str
    run_id: str
    skill: str
    activated_at: str
    task_id: str | None = None
    source_path: str | None = None
    body_sha256: str | None = None
    outcome: str | None = None
    skipped_commands: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class HostToolInvocation:
    """Audit row for a declared host tool; env values are never stored."""

    id: str
    run_id: str
    tool: str
    argv: tuple[str, ...]
    cwd: str
    invoked_at: str
    exit_code: int | None = None
    duration_ms: int | None = None
    approver: str | None = None


# ORCHID-MEM: 01a26995-fead-7ebe-996d-0c1b83fc6591 — Store port; the run session reads and writes coding records only.
class OrchidCodingStore(ABC):
    """Port: the run session reads and writes coding records only."""

    @abstractmethod
    async def open(self) -> None:
        """Open the database and apply idempotent migrations."""

    @abstractmethod
    async def close(self) -> None:
        """Release the connection."""

    async def __aenter__(self) -> Self:
        await self.open()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: types.TracebackType | None,
    ) -> None:
        await self.close()

    # ── Runs ──────────────────────────────────────────────────────────────

    @abstractmethod
    async def create_run(self, run: CodingRun) -> CodingRun:
        """Insert a run; the caller owns the identity and timestamps."""

    @abstractmethod
    async def update_run(self, run_id: str, *, at: str, **changes: Any) -> CodingRun:
        """Update the allowed run fields and ``updated_at``."""

    @abstractmethod
    async def get_run(self, run_id: str) -> CodingRun | None:
        """Return one run or ``None``."""

    @abstractmethod
    async def list_runs(self, *, status: str | None = None, limit: int | None = None) -> list[CodingRun]:
        """List runs newest first, optionally filtered by status."""

    # ── Durable run events ────────────────────────────────────────────────

    @abstractmethod
    async def append_run_event(
        self,
        run_id: str,
        event_type: str,
        payload: Mapping[str, Any],
        *,
        at: str,
        retention_limit: int,
    ) -> CodingRunEvent:
        """Append one event with an atomic next sequence id and retention prune."""

    @abstractmethod
    async def list_run_events(
        self,
        run_id: str,
        *,
        after_seq: int = 0,
        limit: int | None = None,
    ) -> list[CodingRunEvent]:
        """List a run's events after ``after_seq`` in ascending sequence order."""

    @abstractmethod
    async def run_event_bounds(self, run_id: str) -> tuple[int, int, int]:
        """Return ``(min_seq, max_seq, count)``; zeros when the run has no events."""

    # ── Tasks ─────────────────────────────────────────────────────────────

    @abstractmethod
    async def create_task(self, task: CodingTask) -> CodingTask:
        """Insert one planned task."""

    @abstractmethod
    async def update_task(self, task_id: str, *, at: str, **changes: Any) -> CodingTask:
        """Update the allowed task fields and ``updated_at``."""

    @abstractmethod
    async def list_tasks(self, run_id: str) -> list[CodingTask]:
        """List a run's tasks in ``sequence`` order."""

    # ── Edit journal ──────────────────────────────────────────────────────

    @abstractmethod
    async def record_edit(self, edit: CodingEdit) -> CodingEdit:
        """Append one committed edit; an uncommitted edit is never written."""

    @abstractmethod
    async def list_edits(self, run_id: str) -> list[CodingEdit]:
        """List a run's edits in application order."""

    # ── Approvals (compare-and-set) ───────────────────────────────────────

    @abstractmethod
    async def create_approval(self, approval: CodingApproval) -> CodingApproval:
        """Persist a pending approval request."""

    @abstractmethod
    async def get_pending_approval(self, run_id: str) -> CodingApproval | None:
        """Return the newest undecided approval for a run."""

    @abstractmethod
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
        """Close an approval with a single ``decided_at IS NULL`` update."""

    @abstractmethod
    async def list_approvals(self, run_id: str) -> list[CodingApproval]:
        """List every approval for a run, oldest first."""

    @abstractmethod
    async def mark_resume_requested(self, approval_id: str, *, at: str) -> bool:
        """Mark a decided approval as already announced for resume."""

    @abstractmethod
    async def find_unresumed_approvals(self) -> list[CodingApproval]:
        """Decided approvals with no resume binding and no resume announcement."""

    # ── Usage, context, decisions ─────────────────────────────────────────

    @abstractmethod
    async def record_usage(self, usage: CodingUsage) -> CodingUsage:
        """Record one model call, including an estimated usage row."""

    @abstractmethod
    async def usage_windows(self, *, run_id: str | None = None) -> list[UsageWindow]:
        """Aggregate tokens and calls per window/model/role."""

    @abstractmethod
    async def record_context_manifest(self, manifest: CodingContextManifest) -> CodingContextManifest:
        """Persist the context manifest for one task."""

    @abstractmethod
    async def list_context_manifests(self, run_id: str) -> list[CodingContextManifest]:
        """List a run's context manifests in creation order."""

    # ── Memory promotion ─────────────────────────────────────────────────

    @abstractmethod
    async def record_memory(self, item: CodingMemory) -> CodingMemory:
        """Insert or replace one coding-memory row."""

    @abstractmethod
    async def get_memory(self, memory_id: str) -> CodingMemory | None:
        """Return one memory row or ``None``."""

    @abstractmethod
    async def list_memory(
        self,
        *,
        scope: str | None = None,
        status: str | None = None,
        tenant_key: str | None = None,
    ) -> list[CodingMemory]:
        """List memory rows filtered by scope/status, oldest first."""

    @abstractmethod
    async def update_memory(self, memory_id: str, *, at: str, **changes: Any) -> CodingMemory:
        """Update the mutable lifecycle fields of one memory row."""

    # ── Skill activations ────────────────────────────────────────────────

    @abstractmethod
    async def record_skill_activation(self, activation: CodingSkillActivation) -> CodingSkillActivation:
        """Append one skill activation row, never the skill body."""

    @abstractmethod
    async def list_skill_activations(self, run_id: str) -> list[CodingSkillActivation]:
        """List a run's skill activations in activation order."""

    @abstractmethod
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
        """Return the parsed entry for one exact key; non-empty metadata must match."""

    @abstractmethod
    async def put_symbol_cache(self, entry: CodingSymbolCache) -> CodingSymbolCache:
        """Store one parsed file entry and drop older content hashes for that path."""

    @abstractmethod
    async def list_symbol_cache(
        self,
        repo_root: str,
        *,
        scope_hash: str = "",
        backend_version: str = "",
    ) -> list[CodingSymbolCache]:
        """List cached symbol entries for one repository, optionally filtered."""

    async def list_symbol_cache_paths(self, repo_root: str) -> list[str]:
        """List cached path keys for one repository without loading symbol payloads.

        The default delegates to ``list_symbol_cache`` for legacy adapters; SQLite
        overrides it with a path-only query.
        """

        rows = await self.list_symbol_cache(repo_root)
        return [row.path for row in rows]

    @abstractmethod
    async def delete_symbol_cache(
        self,
        repo_root: str,
        paths: Sequence[str],
        *,
        scope_hash: str = "",
        backend_version: str = "",
    ) -> int:
        """Delete cached entries for the given paths; return the number removed."""

    @abstractmethod
    async def prune_symbol_cache(self, repo_root: str, max_entries: int) -> int:
        """Evict oldest entries beyond ``max_entries``; return the number removed."""

    @abstractmethod
    async def symbol_cache_stats(self, repo_root: str | None = None) -> dict[str, int]:
        """Return entry/scope counts only; never symbol content."""

    @abstractmethod
    async def record_decision(self, decision: CodingDecision) -> CodingDecision:
        """Record one decision-point outcome."""

    @abstractmethod
    async def list_decisions(self, run_id: str) -> list[CodingDecision]:
        """List a run's decisions in creation order."""

    # ── Liveness and Bloom bindings ───────────────────────────────────────

    @abstractmethod
    async def write_heartbeat(self, heartbeat: CodingHeartbeat) -> CodingHeartbeat:
        """Upsert the latest heartbeat for a run."""

    @abstractmethod
    async def latest_heartbeat(self, run_id: str) -> CodingHeartbeat | None:
        """Return the latest heartbeat or ``None``."""

    @abstractmethod
    async def bind_job(self, binding: CodingJobBinding) -> CodingJobBinding:
        """Bind one job attempt to a coding run; a reused attempt must agree."""

    @abstractmethod
    async def get_job_binding(self, job_run_id: str, attempt_number: int = 1) -> CodingJobBinding | None:
        """Return the binding for a job attempt or ``None``."""

    # ── Interactive sessions ──────────────────────────────────────────────

    @abstractmethod
    async def create_session(self, session: CodingSession) -> CodingSession:
        """Insert one interactive session."""

    @abstractmethod
    async def update_session(self, session: CodingSession) -> CodingSession:
        """Replace the mutable session fields."""

    @abstractmethod
    async def list_sessions(self, *, workspace: str | None = None) -> list[CodingSession]:
        """List sessions newest first, optionally scoped to a workspace."""

    # ── Host tool audit ───────────────────────────────────────────────────

    @abstractmethod
    async def record_host_tool_invocation(self, invocation: HostToolInvocation) -> HostToolInvocation:
        """Append an audit row; argv and cwd only, never environment values."""

    @abstractmethod
    async def list_host_tool_invocations(self, run_id: str) -> list[HostToolInvocation]:
        """List a run's host tool invocations in invocation order."""
