"""Composition service for explicit memory promotion, audit and stale demotion.

The evaluator recommends, the gate decides, and this service owns the durable
side effects: decision rows for the evaluator and gate, a usage row for the
decision-point call, merged/promoted/conflicted memory persistence, tenant
filtering and use-time demotion of stale rows. It never writes development
process state and never calls a model except through an injected evaluator.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..config.schema import DEFAULT_QUOTA_WINDOWS
from ..quota.ledger import window_keys
from ..store.base import CodingDecision, CodingMemory, CodingUsage, OrchidCodingStore
from ..symbols.repo_map import RepoMap
from .evaluator import MemoryPromotionEvaluator
from .gates import MemoryDecision, MemoryGate, demote_if_stale, normalise_statement, statements_conflict
from .proposal import PromotionProposal, promotion_scope_allowed

__all__ = ["MemoryDecisionError", "MemoryPromotionService", "PromotionOutcome"]


class MemoryDecisionError(RuntimeError):
    """A human memory decision targets an unknown, foreign or non-pending row."""

    def __init__(self, detail: str, *, code: str = "memory_decision_invalid") -> None:
        self.code = code
        super().__init__(detail)


@dataclass(frozen=True, slots=True)
class PromotionOutcome:
    """The audited result of one explicit promotion proposal."""

    decision: MemoryDecision
    evaluation: Any = None
    decision_id: str | None = None
    memory_id: str | None = None


def _iso(at: datetime) -> str:
    return (at if at.tzinfo else at.replace(tzinfo=UTC)).astimezone(UTC).isoformat()


# ORCHID-MEM: 01a27856-c864-7a95-8051-dbe80aa954b2 — Memory promotion composition: audited evaluator/gate, tenant-scoped persistence and stale demotion on use.
class MemoryPromotionService:
    """Compose evaluation, gates, persistence and stale demotion for one store."""

    def __init__(
        self,
        store: OrchidCodingStore,
        *,
        gate: MemoryGate,
        evaluator: MemoryPromotionEvaluator | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._store = store
        self._gate = gate
        self._evaluator = evaluator
        self._clock = clock or (lambda: datetime.now(UTC))

    def _now(self) -> datetime:
        now = self._clock()
        return now if now.tzinfo else now.replace(tzinfo=UTC)

    def _visible(self, items: Sequence[CodingMemory], tenant_key: str | None) -> list[CodingMemory]:
        if tenant_key is None:
            return [item for item in items if item.tenant_key is None or item.scope == "global"]
        return [item for item in items if item.tenant_key == tenant_key or item.scope == "global"]

    async def propose(
        self,
        proposal: PromotionProposal,
        *,
        run_id: str,
        tenant_key: str | None = None,
        timeout: float | None = None,
    ) -> PromotionOutcome:
        """Evaluate, gate, audit and persist one explicit proposal."""

        if not self._gate.enabled:
            return PromotionOutcome(decision=MemoryDecision("reject", "memory.promotion is disabled"))
        if self._evaluator is None:
            raise MemoryDecisionError(
                "memory.promotion is enabled but no evaluator was supplied; "
                "inject MemoryPromotionEvaluator so every proposal is audited",
                code="promotion_invalid",
            )
        now = self._now()
        existing = self._visible(await self._store.list_memory(), tenant_key)
        merged = await self._merge_pending_duplicate(
            existing,
            proposal,
            now=now,
            run_id=run_id,
        )
        if merged is not None:
            return merged
        effective = proposal
        evaluation = None
        decision_id: str | None = None
        if self._evaluator is not None:
            evaluation = await self._evaluator.evaluate(proposal, timeout=timeout)
            effective = replace(proposal, proposed_scope=evaluation.scope)
            decision_id = uuid.uuid4().hex
            await self._store.record_decision(
                CodingDecision(
                    id=decision_id,
                    run_id=run_id,
                    point="memory_promotion",
                    provider=evaluation.provider,
                    model=evaluation.model,
                    latency_ms=int(evaluation.latency_ms),
                    confidence=evaluation.score,
                    outcome=json.dumps(
                        {
                            "score": evaluation.score,
                            "rationale": evaluation.rationale,
                            "scope": evaluation.scope,
                            "usage": dict(evaluation.usage),
                        },
                        sort_keys=True,
                    ),
                    created_at=_iso(now),
                )
            )
            await self._record_usage(evaluation, run_id=run_id, at=now)
        if effective.proposed_scope != proposal.proposed_scope:
            merged = await self._merge_pending_duplicate(
                existing,
                effective,
                now=now,
                run_id=run_id,
                evaluation=evaluation,
                decision_id=decision_id,
            )
            if merged is not None:
                return merged
        decision = self._gate.evaluate(effective, existing, now=now, tenant_key=tenant_key)
        gate_id = uuid.uuid4().hex
        await self._store.record_decision(
            CodingDecision(
                id=gate_id,
                run_id=run_id,
                point="memory_gate",
                provider="(rule)",
                outcome=json.dumps(
                    {
                        "action": decision.action,
                        "reason": decision.reason,
                        "requires_human": decision.requires_human,
                        "merged_into": decision.merged_into,
                        "scope": effective.proposed_scope,
                    },
                    sort_keys=True,
                ),
                created_at=_iso(now),
            )
        )
        memory_id: str | None = None
        if decision.action == "merge" and decision.item is not None and decision.requires_human:
            candidate = replace(
                decision.item,
                id=uuid.uuid4().hex,
                scope="global",
                proposed_scope="global",
                status="proposed",
                tenant_key=None,
                promoted_at=None,
                created_at=_iso(now),
                updated_at=_iso(now),
            )
            stored = await self._store.record_memory(candidate)
            memory_id = stored.id
            decision = replace(decision, item=stored)
        elif decision.action in {"promote", "merge"} and decision.item is not None:
            stored = await self._store.record_memory(decision.item)
            memory_id = stored.id
        elif decision.action == "escalate":
            if decision.reason.startswith("conflicting"):
                item = CodingMemory(
                    id=uuid.uuid4().hex,
                    scope=effective.proposed_scope,
                    statement=effective.statement,
                    created_at=_iso(now),
                    kind=effective.kind,
                    source_scope=effective.source_scope,
                    proposed_scope=effective.proposed_scope,
                    confidence=effective.confidence,
                    evidence=tuple(entry.as_dict() for entry in effective.evidence),
                    provenance=tuple(entry.run_id for entry in effective.evidence if entry.run_id is not None),
                    status="conflicted",
                    tenant_key=None if effective.proposed_scope == "global" else tenant_key,
                    updated_at=_iso(now),
                )
                stored = await self._store.record_memory(item)
                memory_id = stored.id
                decision = replace(decision, item=stored)
            elif decision.item is not None:
                stored = await self._store.record_memory(decision.item)
                memory_id = stored.id
        return PromotionOutcome(
            decision=decision,
            evaluation=evaluation,
            decision_id=decision_id or gate_id,
            memory_id=memory_id,
        )

    async def _merge_pending_duplicate(
        self,
        existing: Sequence[CodingMemory],
        proposal: PromotionProposal,
        *,
        now: datetime,
        run_id: str,
        evaluation: Any = None,
        decision_id: str | None = None,
    ) -> PromotionOutcome | None:
        if proposal.proposed_scope == "run" or not promotion_scope_allowed(proposal, self._gate.scope_ceiling):
            return None
        duplicate = next(
            (
                item
                for item in existing
                if item.status in {"proposed", "conflicted"}
                and normalise_statement(item.statement) == normalise_statement(proposal.statement)
            ),
            None,
        )
        if duplicate is None:
            return None
        merged_evidence = _merge_evidence(duplicate.evidence, proposal)
        provenance = tuple(
            dict.fromkeys(
                (
                    *duplicate.provenance,
                    *(entry.run_id for entry in proposal.evidence if entry.run_id is not None),
                )
            )
        )
        updated = await self._store.update_memory(
            duplicate.id,
            at=_iso(now),
            evidence=merged_evidence,
            provenance=provenance,
        )
        gate_id = uuid.uuid4().hex
        suffix = "evaluation skipped" if evaluation is None else "merged after evaluation"
        reason = f"exact duplicate of pending {duplicate.status} {duplicate.id}; {suffix}"
        await self._store.record_decision(
            CodingDecision(
                id=gate_id,
                run_id=run_id,
                point="memory_gate",
                provider="(rule)",
                outcome=json.dumps(
                    {
                        "action": "merge",
                        "reason": reason,
                        "requires_human": True,
                        "merged_into": duplicate.id,
                        "scope": duplicate.scope,
                    },
                    sort_keys=True,
                ),
                created_at=_iso(now),
            )
        )
        return PromotionOutcome(
            decision=MemoryDecision(
                "merge",
                reason,
                requires_human=True,
                item=updated,
                merged_into=duplicate.id,
            ),
            evaluation=evaluation,
            decision_id=decision_id or gate_id,
            memory_id=duplicate.id,
        )

    async def decide(
        self,
        memory_id: str,
        *,
        run_id: str,
        tenant_key: str | None,
        approve: bool,
        feedback: str | None = None,
    ) -> CodingMemory:
        """Approve or reject one pending proposed/conflicted row with a durable decision."""

        now = self._now()
        item = await self._store.get_memory(memory_id)
        if item is None or not self._visible([item], tenant_key):
            raise MemoryDecisionError(f"coding memory {memory_id!r} was not found", code="memory_not_found")
        if item.status not in {"proposed", "conflicted"}:
            raise MemoryDecisionError(
                f"coding memory {memory_id!r} is {item.status!r}; only proposed/conflicted rows can be decided"
            )
        superseded: list[str] = []
        if approve:
            visible = self._visible(await self._store.list_memory(status="active"), tenant_key)
            for other in visible:
                if (
                    other.id != memory_id
                    and other.scope == item.scope
                    and other.tenant_key == item.tenant_key
                    and statements_conflict(item.statement, other.statement)
                ):
                    await self._store.update_memory(other.id, at=_iso(now), status="stale")
                    superseded.append(other.id)
        updated = await self._store.update_memory(
            memory_id,
            at=_iso(now),
            status="active" if approve else "rejected",
            promoted_at=_iso(now) if approve else item.promoted_at,
        )
        await self._store.record_decision(
            CodingDecision(
                id=uuid.uuid4().hex,
                run_id=run_id,
                point="memory_decision",
                provider="(human)",
                outcome=json.dumps(
                    {
                        "memory_id": memory_id,
                        "decision": "approve" if approve else "reject",
                        "feedback": feedback,
                        "tenant_key": tenant_key,
                        "superseded": superseded,
                    },
                    sort_keys=True,
                ),
                created_at=_iso(now),
            )
        )
        return updated

    async def active_memory(
        self,
        *,
        run_id: str,
        tenant_key: str | None,
        root: str | Path,
        repo_map: RepoMap | None = None,
    ) -> tuple[CodingMemory, ...]:
        """Return current active memory for the tenant, demoting stale rows on use."""

        now = self._now()
        root_path = Path(root).expanduser().resolve()
        symbol_names = {symbol.qualname for symbol in repo_map.symbols} if repo_map is not None else None
        items = self._visible(await self._store.list_memory(status="active"), tenant_key)
        healthy: list[CodingMemory] = []
        for item in items:
            stale = demote_if_stale(
                item,
                now=now,
                path_exists=lambda value, base=root_path: _safe_exists(base, value),
                symbol_exists=(lambda value, names=symbol_names: value in names) if symbol_names is not None else None,
            )
            if stale is None:
                healthy.append(item)
                continue
            await self._store.record_memory(stale)
            await self._store.record_decision(
                CodingDecision(
                    id=uuid.uuid4().hex,
                    run_id=run_id,
                    point="memory_stale",
                    provider="(rule)",
                    outcome=json.dumps({"memory_id": item.id, "statement": item.statement}, sort_keys=True),
                    created_at=_iso(now),
                )
            )
        return tuple(healthy)

    async def _record_usage(self, evaluation: Any, *, run_id: str, at: datetime) -> None:
        usage = dict(getattr(evaluation, "usage", {}) or {})
        prompt_tokens = int(usage.get("prompt_tokens", 0) or 0)
        completion_tokens = int(usage.get("completion_tokens", 0) or 0)
        estimated = prompt_tokens == 0 and completion_tokens == 0
        keys = window_keys(at, tuple(DEFAULT_QUOTA_WINDOWS))
        for window_key in keys.values():
            await self._store.record_usage(
                CodingUsage(
                    id=uuid.uuid4().hex,
                    run_id=run_id,
                    agent="memory_promotion",
                    role="memory_promotion",
                    model=str(getattr(evaluation, "model", None) or "unknown"),
                    window_key=window_key,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    created_at=_iso(at),
                    estimated=estimated,
                )
            )


def _merge_evidence(existing: Sequence[dict[str, Any]], proposal: PromotionProposal) -> tuple[dict[str, Any], ...]:
    merged: list[dict[str, Any]] = [dict(entry) for entry in existing]
    seen = {(entry.get("kind"), entry.get("value"), entry.get("run_id")) for entry in merged}
    for entry in proposal.evidence:
        payload = entry.as_dict()
        key = (payload["kind"], payload["value"], payload["run_id"])
        if key not in seen:
            seen.add(key)
            merged.append(payload)
    return tuple(merged)


def _safe_exists(root: Path, value: str) -> bool:
    candidate = (root / value).resolve()
    if not candidate.is_relative_to(root):
        return False
    return candidate.exists()
