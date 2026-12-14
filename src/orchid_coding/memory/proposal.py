"""Stdlib value objects for explicit, evidence-backed memory promotion.

Nothing in this module captures knowledge ambiently: a caller must construct a
proposal from a user request, a decision/pipeline job, or a ``propose_memory``
tool call. Evidence is mandatory because confidence without provenance is not a
reason to persist a fact.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, ClassVar, Literal

__all__ = [
    "EvidenceKind",
    "EvidenceRef",
    "PromotionKind",
    "PromotionProposal",
    "PromotionScope",
    "ProposalError",
    "promotion_scope_allowed",
]

PromotionKind = Literal["convention", "gotcha", "repo_fact", "failure_pattern", "skill_refinement"]
EvidenceKind = Literal["run", "path", "symbol", "command"]
PromotionScope = Literal["run", "tenant", "global"]
_SCOPES: tuple[str, ...] = ("run", "tenant", "global")
_KINDS: frozenset[str] = frozenset({"convention", "gotcha", "repo_fact", "failure_pattern", "skill_refinement"})
_EVIDENCE_KINDS: frozenset[str] = frozenset({"run", "path", "symbol", "command"})


class ProposalError(ValueError):
    """A promotion proposal is malformed or missing provenance."""

    code: ClassVar[str] = "promotion_invalid"


@dataclass(frozen=True, slots=True)
class EvidenceRef:
    """One durable pointer that justifies a proposal."""

    kind: EvidenceKind
    value: str
    run_id: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.kind, str) or self.kind not in _EVIDENCE_KINDS:
            raise ProposalError(f"unknown evidence kind {self.kind!r}; accepted: {', '.join(sorted(_EVIDENCE_KINDS))}")
        if not isinstance(self.value, str) or not self.value.strip():
            raise ProposalError("evidence value must be a non-empty string")
        if self.run_id is not None and (not isinstance(self.run_id, str) or not self.run_id.strip()):
            raise ProposalError("evidence run_id must be a non-empty string when set")

    def as_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "value": self.value, "run_id": self.run_id}


# ORCHID-MEM: 01a274fd-15c8-76ae-99d8-b306395fdc53 — Explicit promotion proposal with mandatory evidence and run/tenant/global scope ordering.
@dataclass(frozen=True, slots=True)
class PromotionProposal:
    """One explicit request to promote knowledge from source to proposed scope."""

    kind: PromotionKind
    statement: str
    evidence: tuple[EvidenceRef, ...]
    source_scope: PromotionScope
    proposed_scope: PromotionScope
    confidence: float

    def __post_init__(self) -> None:
        if not isinstance(self.kind, str) or self.kind not in _KINDS:
            raise ProposalError(f"unknown proposal kind {self.kind!r}; accepted: {', '.join(sorted(_KINDS))}")
        if not isinstance(self.statement, str) or not self.statement.strip():
            raise ProposalError("proposal statement must be a non-empty string")
        if not isinstance(self.evidence, (tuple, list)) or not self.evidence:
            raise ProposalError("a proposal needs at least one evidence reference")
        evidence = tuple(self.evidence)
        if any(not isinstance(item, EvidenceRef) for item in evidence):
            raise ProposalError("proposal evidence must be EvidenceRef values")
        if self.source_scope not in _SCOPES:
            raise ProposalError(f"unknown source scope {self.source_scope!r}; accepted: {', '.join(_SCOPES)}")
        if self.proposed_scope not in _SCOPES:
            raise ProposalError(f"unknown proposed scope {self.proposed_scope!r}; accepted: {', '.join(_SCOPES)}")
        if isinstance(self.confidence, bool) or not isinstance(self.confidence, (int, float)):
            raise ProposalError("proposal confidence must be a number")
        value = float(self.confidence)
        if not math.isfinite(value) or not 0.0 <= value <= 1.0:
            raise ProposalError("proposal confidence must be finite and within [0, 1]")
        object.__setattr__(self, "evidence", evidence)
        object.__setattr__(self, "confidence", value)

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "statement": self.statement,
            "evidence": [item.as_dict() for item in self.evidence],
            "source_scope": self.source_scope,
            "proposed_scope": self.proposed_scope,
            "confidence": float(self.confidence),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PromotionProposal:
        evidence = data.get("evidence")
        if not isinstance(evidence, (list, tuple)):
            raise ProposalError("proposal evidence must be a list")
        refs: list[EvidenceRef] = []
        for item in evidence:
            if not isinstance(item, dict):
                raise ProposalError("proposal evidence entries must be objects")
            refs.append(EvidenceRef(kind=item.get("kind"), value=item.get("value"), run_id=item.get("run_id")))
        return cls(
            kind=data.get("kind"),
            statement=data.get("statement"),
            evidence=tuple(refs),
            source_scope=data.get("source_scope"),
            proposed_scope=data.get("proposed_scope"),
            confidence=data.get("confidence"),
        )


def promotion_scope_allowed(proposal: PromotionProposal, scope_ceiling: PromotionScope) -> bool:
    """Return whether the proposal's scope is within the configured ceiling."""

    if scope_ceiling not in _SCOPES:
        raise ProposalError(f"unknown scope ceiling {scope_ceiling!r}; accepted: {', '.join(_SCOPES)}")
    return _SCOPES.index(proposal.proposed_scope) <= _SCOPES.index(scope_ceiling)
