"""Deterministic promotion gates and lifecycle helpers.

The evaluator recommends; these gates decide. They never write and never call
a model: dedup, conflict, scope, confidence, provenance, expiry and stale
demotion are deterministic policy that the caller can test and audit.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import ClassVar, Literal

from ..config.schema import PromotionConfig
from ..store.base import CodingMemory
from .proposal import EvidenceRef, PromotionProposal, promotion_scope_allowed

__all__ = [
    "MemoryAction",
    "MemoryDecision",
    "MemoryGate",
    "MemoryGateError",
    "demote_if_stale",
    "is_stale",
    "normalise_statement",
    "statements_conflict",
]

MemoryAction = Literal["promote", "merge", "escalate", "reject"]
_NEGATIONS = frozenset(
    {
        "not",
        "never",
        "no",
        "cannot",
        "can't",
        "cant",
        "don't",
        "dont",
        "doesn't",
        "doesnt",
        "isn't",
        "isnt",
        "without",
    }
)
_WORD = re.compile(r"[a-z0-9_']+")


class MemoryGateError(RuntimeError):
    """A gate input is malformed or the promotion cannot be evaluated."""

    code: ClassVar[str] = "promotion_invalid"


@dataclass(frozen=True, slots=True)
class MemoryDecision:
    """The gate outcome the caller persists or escalates."""

    action: MemoryAction
    reason: str
    requires_human: bool = False
    item: CodingMemory | None = None
    merged_into: str | None = None
    evidence: tuple[EvidenceRef, ...] = ()


# ORCHID-MEM: 01a27517-3c6c-79f6-bf0d-99f94a2ac8c5 — Deterministic promotion gates: dedup, conflict, scope/approval, provenance, expiry and stale demotion.
class MemoryGate:
    """Apply the ordered promotion gates to one explicit proposal."""

    def __init__(self, config: PromotionConfig, *, clock: Callable[[], datetime] | None = None) -> None:
        self._config = config
        self._clock = clock or (lambda: datetime.now(UTC))

    @property
    def enabled(self) -> bool:
        return self._config.enabled

    @property
    def scope_ceiling(self) -> str:
        return self._config.scope_ceiling

    def evaluate(
        self,
        proposal: PromotionProposal,
        existing: Sequence[CodingMemory] = (),
        *,
        now: datetime | None = None,
        tenant_key: str | None = None,
    ) -> MemoryDecision:
        if not self._config.enabled:
            return MemoryDecision("reject", "memory.promotion is disabled")
        if not proposal.evidence:
            return MemoryDecision("reject", "provenance is required")
        if not promotion_scope_allowed(proposal, self._config.scope_ceiling):
            return MemoryDecision("reject", f"proposed scope {proposal.proposed_scope!r} exceeds the ceiling")
        if proposal.proposed_scope == "run":
            return MemoryDecision("reject", "run scope is scratch and is not persisted")
        active = [item for item in existing if item.status == "active"]
        normalized = _normalise(proposal.statement)
        for item in active:
            if _normalise(item.statement) == normalized:
                merged = tuple(_unique_evidence((*item_evidence(item), *proposal.evidence)))
                now_value = now or self._clock()
                return MemoryDecision(
                    "merge",
                    f"exact duplicate of {item.id}; evidence merged",
                    requires_human=proposal.proposed_scope == "global",
                    item=replace(
                        item,
                        evidence=tuple(entry.as_dict() for entry in merged),
                        provenance=tuple(
                            dict.fromkeys(
                                (*item.provenance, *(entry.run_id for entry in proposal.evidence if entry.run_id))
                            )
                        ),
                        updated_at=now_value.astimezone(UTC).isoformat(),
                        tenant_key=None if item.scope == "global" else (item.tenant_key or tenant_key),
                    ),
                    merged_into=item.id,
                    evidence=merged,
                )
        for item in active:
            if statements_conflict(proposal.statement, item.statement):
                return MemoryDecision(
                    "escalate",
                    f"conflicting statement: {item.id}",
                    requires_human=True,
                    item=item,
                    evidence=proposal.evidence,
                )
        requires_human = proposal.proposed_scope == "global" or (
            proposal.proposed_scope == "tenant" and proposal.confidence < self._config.auto_approve_confidence
        )
        expires_at = _expires_at(now or self._clock(), self._config.expiry_days)
        now_value = (now or self._clock()).astimezone(UTC)
        item = CodingMemory(
            id=uuid.uuid4().hex,
            scope=proposal.proposed_scope,
            statement=proposal.statement,
            created_at=now_value.isoformat(),
            kind=proposal.kind,
            source_scope=proposal.source_scope,
            proposed_scope=proposal.proposed_scope,
            confidence=proposal.confidence,
            evidence=tuple(entry.as_dict() for entry in proposal.evidence),
            provenance=tuple(entry.run_id for entry in proposal.evidence if entry.run_id is not None),
            status="proposed" if requires_human else "active",
            expires_at=expires_at,
            promoted_at=None if requires_human else now_value.isoformat(),
            updated_at=now_value.isoformat(),
            tenant_key=None if proposal.proposed_scope == "global" else tenant_key,
        )
        return MemoryDecision(
            "escalate" if requires_human else "promote",
            "human approval required" if requires_human else "within tenant auto-approval threshold",
            requires_human=requires_human,
            item=item,
            evidence=proposal.evidence,
        )


def is_stale(
    item: CodingMemory,
    *,
    now: datetime,
    path_exists: Callable[[str], bool] | None = None,
    symbol_exists: Callable[[str], bool] | None = None,
) -> bool:
    """An expired or missing-evidence item is stale and must leave prompts."""

    if item.status != "active":
        return False
    if item.expires_at:
        try:
            expiry = datetime.fromisoformat(item.expires_at)
        except ValueError as exc:
            raise MemoryGateError(f"memory {item.id} has an invalid expires_at: {item.expires_at!r}") from exc
        if expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=UTC)
        if expiry <= now.astimezone(UTC):
            return True
    if path_exists is not None:
        for evidence in item.evidence:
            if isinstance(evidence, dict) and evidence.get("kind") == "path":
                value = evidence.get("value")
                if isinstance(value, str) and not path_exists(value):
                    return True
    if symbol_exists is not None:
        for evidence in item.evidence:
            if isinstance(evidence, dict) and evidence.get("kind") == "symbol":
                value = evidence.get("value")
                if isinstance(value, str) and not symbol_exists(value):
                    return True
    return False


def demote_if_stale(
    item: CodingMemory,
    *,
    now: datetime,
    path_exists: Callable[[str], bool] | None = None,
    symbol_exists: Callable[[str], bool] | None = None,
) -> CodingMemory | None:
    """Return the stale row to persist, or ``None`` when the item is healthy."""

    if not is_stale(item, now=now, path_exists=path_exists, symbol_exists=symbol_exists):
        return None
    return replace(item, status="stale", updated_at=now.astimezone(UTC).isoformat())


def statements_conflict(left: str, right: str) -> bool:
    """Conservative contradiction heuristic: shared subject + opposite negation.

    A deterministic gate cannot prove semantics without an embedding backend;
    the heuristic intentionally errs toward human escalation, never auto-merge.
    """

    left_tokens = {
        token for token in _WORD.findall(left.lower().replace("’", "'")) if len(token) > 2 or token in _NEGATIONS
    }
    right_tokens = {
        token for token in _WORD.findall(right.lower().replace("’", "'")) if len(token) > 2 or token in _NEGATIONS
    }
    shared = left_tokens & right_tokens
    if len(shared) < 2:
        return False
    left_negative = bool(left_tokens & _NEGATIONS)
    right_negative = bool(right_tokens & _NEGATIONS)
    return left_negative != right_negative


def item_evidence(item: CodingMemory) -> tuple[EvidenceRef, ...]:
    """Read a stored item's evidence back into value objects for merging."""

    values: list[EvidenceRef] = []
    for entry in item.evidence:
        if not isinstance(entry, dict):
            continue
        kind = entry.get("kind")
        value = entry.get("value")
        run_id = entry.get("run_id")
        if isinstance(kind, str) and isinstance(value, str):
            values.append(EvidenceRef(kind=kind, value=value, run_id=run_id if isinstance(run_id, str) else None))
    return tuple(values)


def _unique_evidence(evidence: Iterable[EvidenceRef]) -> tuple[EvidenceRef, ...]:
    seen: set[tuple[str, str, str | None]] = set()
    result: list[EvidenceRef] = []
    for entry in evidence:
        key = (entry.kind, entry.value, entry.run_id)
        if key not in seen:
            seen.add(key)
            result.append(entry)
    return tuple(result)


def normalise_statement(statement: str) -> str:
    """Token-based normalization shared by gate dedup and pending dedup."""

    normalized = " ".join(_WORD.findall(statement.lower()))
    return normalized or statement.casefold().strip()


_normalise = normalise_statement


def _expires_at(now: datetime, days: int) -> str:
    return (now.astimezone(UTC) + timedelta(days=days)).isoformat()
