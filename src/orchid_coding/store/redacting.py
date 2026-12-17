"""A store decorator that redacts credential-shaped text before persistence.

The adapter owns SQL, not security policy. Wrapping the store at the composition
root means the run session, pause manager, orchestrator, Bloom runner and host
executor all write through the same redaction boundary. Structural fields
(identifiers, hashes, workspace paths and branches) pass through unchanged so a
resume can still locate the worktree; free text, payloads, approval requests,
decisions and host argv are redacted.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

from ..security.redaction import redact_value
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
    UsageWindow,
)

__all__ = ["RedactingCodingStore", "redacting_store"]


# ORCHID-MEM: 01a26995-ff49-7c6b-903c-00cac8980cf3 — Store decorator that redacts credential-shaped text before any write.
class RedactingCodingStore(OrchidCodingStore):
    """Delegate every read and redact every free-text write."""

    def __init__(self, inner: OrchidCodingStore) -> None:
        self._inner = inner

    def __getattr__(self, name: str) -> Any:
        # Reads, liveness and resume markers need no transformation; keeping one
        # forwarding path avoids duplicating the whole port.
        return getattr(self._inner, name)

    async def open(self) -> None:
        await self._inner.open()

    async def close(self) -> None:
        await self._inner.close()

    # ── Runs ──────────────────────────────────────────────────────────────

    async def get_run(self, run_id: str) -> CodingRun | None:
        return await self._inner.get_run(run_id)

    async def list_runs(self, *, status: str | None = None, limit: int | None = None) -> list[CodingRun]:
        return await self._inner.list_runs(status=status, limit=limit)

    async def append_run_event(
        self,
        run_id: str,
        event_type: str,
        payload: Mapping[str, Any],
        *,
        at: str,
        retention_limit: int,
    ) -> CodingRunEvent:
        return await self._inner.append_run_event(
            run_id,
            redact_value(event_type),
            redact_value(payload),
            at=at,
            retention_limit=retention_limit,
        )

    async def list_run_events(
        self,
        run_id: str,
        *,
        after_seq: int = 0,
        limit: int | None = None,
    ) -> list[CodingRunEvent]:
        return await self._inner.list_run_events(run_id, after_seq=after_seq, limit=limit)

    async def run_event_bounds(self, run_id: str) -> tuple[int, int, int]:
        return await self._inner.run_event_bounds(run_id)

    async def create_run(self, run: CodingRun) -> CodingRun:
        return await self._inner.create_run(replace(run, goal=redact_value(run.goal)))

    async def update_run(self, run_id: str, *, at: str, **changes: Any) -> CodingRun:
        return await self._inner.update_run(run_id, at=at, **self._run_changes(changes))

    # ── Tasks ─────────────────────────────────────────────────────────────

    async def list_tasks(self, run_id: str) -> list[CodingTask]:
        return await self._inner.list_tasks(run_id)

    async def create_task(self, task: CodingTask) -> CodingTask:
        return await self._inner.create_task(
            replace(
                task,
                goal=redact_value(task.goal),
                acceptance=redact_value(task.acceptance),
                target_paths=redact_value(task.target_paths),
                verifier_verdict=redact_value(task.verifier_verdict) if task.verifier_verdict else None,
                payload=redact_value(task.payload),
            )
        )

    async def update_task(self, task_id: str, *, at: str, **changes: Any) -> CodingTask:
        return await self._inner.update_task(task_id, at=at, **self._task_changes(changes))

    # ── Edit journal ──────────────────────────────────────────────────────

    async def list_edits(self, run_id: str) -> list[CodingEdit]:
        return await self._inner.list_edits(run_id)

    async def record_edit(self, edit: CodingEdit) -> CodingEdit:
        return await self._inner.record_edit(
            replace(
                edit,
                path=redact_value(edit.path),
                anchor=redact_value(edit.anchor),
                rationale=redact_value(edit.rationale) if edit.rationale else None,
            )
        )

    # ── Approvals ─────────────────────────────────────────────────────────

    async def get_pending_approval(self, run_id: str) -> CodingApproval | None:
        return await self._inner.get_pending_approval(run_id)

    async def list_approvals(self, run_id: str) -> list[CodingApproval]:
        return await self._inner.list_approvals(run_id)

    async def mark_resume_requested(self, approval_id: str, *, at: str) -> bool:
        return await self._inner.mark_resume_requested(approval_id, at=at)

    async def find_unresumed_approvals(self) -> list[CodingApproval]:
        return await self._inner.find_unresumed_approvals()

    async def create_approval(self, approval: CodingApproval) -> CodingApproval:
        return await self._inner.create_approval(
            replace(
                approval,
                request=redact_value(approval.request),
                decision=redact_value(approval.decision) if approval.decision else None,
                feedback=redact_value(approval.feedback) if approval.feedback else None,
                edits=redact_value(approval.edits),
            )
        )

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
        return await self._inner.decide_approval(
            approval_id,
            decision,
            at=at,
            feedback=redact_value(feedback) if feedback else None,
            edits=redact_value(tuple(edits)),
            remember=remember,
        )

    # ── Usage, context, decisions ─────────────────────────────────────────

    async def usage_windows(self, *, run_id: str | None = None) -> list[UsageWindow]:
        return await self._inner.usage_windows(run_id=run_id)

    async def list_context_manifests(self, run_id: str) -> list[CodingContextManifest]:
        return await self._inner.list_context_manifests(run_id)

    async def record_memory(self, item: CodingMemory) -> CodingMemory:
        return await self._inner.record_memory(
            replace(
                item,
                statement=redact_value(item.statement),
                evidence=redact_value(item.evidence),
                provenance=redact_value(item.provenance),
            )
        )

    async def get_memory(self, memory_id: str) -> CodingMemory | None:
        return await self._inner.get_memory(memory_id)

    async def list_memory(
        self,
        *,
        scope: str | None = None,
        status: str | None = None,
        tenant_key: str | None = None,
    ) -> list[CodingMemory]:
        return await self._inner.list_memory(scope=scope, status=status, tenant_key=tenant_key)

    async def update_memory(self, memory_id: str, *, at: str, **changes: Any) -> CodingMemory:
        safe = dict(changes)
        if "statement" in safe:
            safe["statement"] = redact_value(safe["statement"])
        if "evidence" in safe:
            safe["evidence"] = redact_value(safe["evidence"])
        if "provenance" in safe:
            safe["provenance"] = redact_value(safe["provenance"])
        return await self._inner.update_memory(memory_id, at=at, **safe)

    async def record_skill_activation(self, activation: CodingSkillActivation) -> CodingSkillActivation:
        return await self._inner.record_skill_activation(
            replace(
                activation,
                skill=redact_value(activation.skill),
                source_path=redact_value(activation.source_path) if activation.source_path else None,
                outcome=redact_value(activation.outcome) if activation.outcome else None,
                skipped_commands=redact_value(activation.skipped_commands),
            )
        )

    async def list_skill_activations(self, run_id: str) -> list[CodingSkillActivation]:
        return await self._inner.list_skill_activations(run_id)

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
        return await self._inner.get_symbol_cache(
            repo_root,
            path,
            sha256,
            backend_version=backend_version,
            scope_hash=scope_hash,
            target_include_hash=target_include_hash,
            target_exclude_hash=target_exclude_hash,
        )

    async def list_symbol_cache(
        self,
        repo_root: str,
        *,
        scope_hash: str = "",
        backend_version: str = "",
    ) -> list[CodingSymbolCache]:
        return await self._inner.list_symbol_cache(
            repo_root,
            scope_hash=scope_hash,
            backend_version=backend_version,
        )

    async def delete_symbol_cache(
        self,
        repo_root: str,
        paths: Sequence[str],
        *,
        scope_hash: str = "",
        backend_version: str = "",
    ) -> int:
        return await self._inner.delete_symbol_cache(
            repo_root,
            paths,
            scope_hash=scope_hash,
            backend_version=backend_version,
        )

    async def prune_symbol_cache(self, repo_root: str, max_entries: int) -> int:
        return await self._inner.prune_symbol_cache(repo_root, max_entries)

    async def symbol_cache_stats(self, repo_root: str | None = None) -> dict[str, int]:
        return await self._inner.symbol_cache_stats(repo_root)

    async def list_decisions(self, run_id: str) -> list[CodingDecision]:
        return await self._inner.list_decisions(run_id)

    async def record_usage(self, usage: CodingUsage) -> CodingUsage:
        return await self._inner.record_usage(
            replace(
                usage,
                agent=redact_value(usage.agent),
                role=redact_value(usage.role),
                model=redact_value(usage.model),
                window_key=redact_value(usage.window_key),
            )
        )

    async def record_context_manifest(self, manifest: CodingContextManifest) -> CodingContextManifest:
        return await self._inner.record_context_manifest(
            replace(
                manifest,
                included=redact_value(manifest.included),
                dropped=redact_value(manifest.dropped),
                segment_tokens=redact_value(dict(manifest.segment_tokens)),
            )
        )

    async def put_symbol_cache(self, entry: CodingSymbolCache) -> CodingSymbolCache:
        return await self._inner.put_symbol_cache(
            replace(
                entry,
                repo_root=redact_value(entry.repo_root),
                path=redact_value(entry.path),
                symbols=redact_value(entry.symbols),
            ),
        )

    async def record_decision(self, decision: CodingDecision) -> CodingDecision:
        return await self._inner.record_decision(replace(decision, outcome=redact_value(decision.outcome)))

    # ── Liveness and Bloom bindings ───────────────────────────────────────

    async def latest_heartbeat(self, run_id: str) -> CodingHeartbeat | None:
        return await self._inner.latest_heartbeat(run_id)

    async def get_job_binding(self, job_run_id: str, attempt_number: int = 1) -> CodingJobBinding | None:
        return await self._inner.get_job_binding(job_run_id, attempt_number)

    async def write_heartbeat(self, heartbeat: CodingHeartbeat) -> CodingHeartbeat:
        return await self._inner.write_heartbeat(replace(heartbeat, host=redact_value(heartbeat.host)))

    async def bind_job(self, binding: CodingJobBinding) -> CodingJobBinding:
        return await self._inner.bind_job(
            replace(binding, trigger_id=redact_value(binding.trigger_id) if binding.trigger_id else None)
        )

    # ── Interactive sessions ──────────────────────────────────────────────

    async def list_sessions(self, *, workspace: str | None = None) -> list[CodingSession]:
        return await self._inner.list_sessions(workspace=workspace)

    async def create_session(self, session: CodingSession) -> CodingSession:
        return await self._inner.create_session(session)

    async def update_session(self, session: CodingSession) -> CodingSession:
        return await self._inner.update_session(session)

    # ── Host tool audit ───────────────────────────────────────────────────

    async def list_host_tool_invocations(self, run_id: str) -> list[HostToolInvocation]:
        return await self._inner.list_host_tool_invocations(run_id)

    async def record_host_tool_invocation(self, invocation: HostToolInvocation) -> HostToolInvocation:
        return await self._inner.record_host_tool_invocation(
            replace(
                invocation,
                tool=redact_value(invocation.tool),
                argv=redact_value(invocation.argv),
                cwd=redact_value(invocation.cwd),
                approver=redact_value(invocation.approver) if invocation.approver else None,
            )
        )

    # ── Change maps ───────────────────────────────────────────────────────

    @staticmethod
    def _run_changes(changes: Mapping[str, Any]) -> dict[str, Any]:
        redacted = dict(changes)
        if "goal" in redacted:
            redacted["goal"] = redact_value(redacted["goal"])
        return redacted

    @staticmethod
    def _task_changes(changes: Mapping[str, Any]) -> dict[str, Any]:
        redacted = dict(changes)
        for key in ("goal", "acceptance", "target_paths", "verifier_verdict", "payload"):
            if key in redacted:
                redacted[key] = redact_value(redacted[key])
        return redacted


# The read methods are forwarded by ``__getattr__``; clearing the ABC's abstract
# set keeps the decorator concrete without copying the whole port.
RedactingCodingStore.__abstractmethods__ = frozenset()


def redacting_store(store: OrchidCodingStore) -> OrchidCodingStore:
    """Wrap once; a second call with the same decorator is a no-op."""

    return store if isinstance(store, RedactingCodingStore) else RedactingCodingStore(store)
