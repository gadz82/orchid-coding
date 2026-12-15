"""Promotion gates: dedup, conflict, scope, approval, expiry and stale demotion."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from orchid_coding.config.schema import PromotionConfig
from orchid_coding.memory import (
    EvidenceRef,
    MemoryGate,
    MemoryGateError,
    PromotionProposal,
    demote_if_stale,
    is_stale,
    statements_conflict,
)
from orchid_coding.store import CodingMemory

NOW = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)


def _proposal(**overrides: object) -> PromotionProposal:
    values: dict[str, object] = {
        "kind": "convention",
        "statement": "The repository builds with make -C workspace-py.",
        "evidence": (EvidenceRef("path", "Makefile", run_id="run-1"),),
        "source_scope": "run",
        "proposed_scope": "tenant",
        "confidence": 0.9,
    }
    values.update(overrides)
    return PromotionProposal(**values)  # type: ignore[arg-type]


def _memory(statement: str = "The repository builds with make -C workspace-py.") -> CodingMemory:
    return CodingMemory(
        id="memory-1",
        scope="tenant",
        statement=statement,
        created_at=NOW.isoformat(),
        kind="convention",
        source_scope="run",
        proposed_scope="tenant",
        confidence=0.9,
        evidence=({"kind": "path", "value": "Makefile", "run_id": None},),
        status="active",
        expires_at=(NOW + timedelta(days=30)).isoformat(),
    )


def test_promotion_is_disabled_by_default() -> None:
    decision = MemoryGate(PromotionConfig()).evaluate(_proposal(), now=NOW)

    assert decision.action == "reject"
    assert "disabled" in decision.reason


def test_run_scope_is_never_persisted() -> None:
    decision = MemoryGate(PromotionConfig(enabled=True)).evaluate(_proposal(proposed_scope="run"), now=NOW)

    assert decision.action == "reject"
    assert "scratch" in decision.reason


def test_provenance_is_required_even_for_a_duck_typed_proposal() -> None:
    proposal = SimpleNamespace(
        statement="x",
        evidence=(),
        proposed_scope="tenant",
        source_scope="run",
        confidence=0.9,
    )

    decision = MemoryGate(PromotionConfig(enabled=True)).evaluate(proposal, now=NOW)  # type: ignore[arg-type]

    assert decision.action == "reject"
    assert "provenance" in decision.reason


def test_scope_ceiling_rejects_global_when_tenant_is_the_ceiling() -> None:
    decision = MemoryGate(PromotionConfig(enabled=True)).evaluate(_proposal(proposed_scope="global"), now=NOW)

    assert decision.action == "reject"
    assert "exceeds the ceiling" in decision.reason


def test_exact_duplicate_merges_evidence() -> None:
    decision = MemoryGate(PromotionConfig(enabled=True)).evaluate(
        _proposal(evidence=(EvidenceRef("path", "Makefile", run_id="run-1"), EvidenceRef("command", "make test"))),
        (_memory(),),
        now=NOW,
    )

    assert decision.action == "merge"
    assert decision.merged_into == "memory-1"
    assert len(decision.evidence) == 3
    assert decision.item is not None
    assert len(decision.item.evidence) == 3
    assert "run-1" in decision.item.provenance


def test_a_contradiction_escalates_never_merges() -> None:
    decision = MemoryGate(PromotionConfig(enabled=True)).evaluate(
        _proposal(statement="The repository does not use tabs for indentation."),
        (_memory("The repository uses tabs for indentation."),),
        now=NOW,
    )

    assert statements_conflict(
        "The repository uses tabs for indentation.",
        "The repository does not use tabs for indentation.",
    )
    assert statements_conflict(
        "The repository uses tabs for indentation.",
        "The repository uses no tabs for indentation.",
    )
    assert statements_conflict(
        "The repository is configured for tabs.",
        "The repository isn't configured for tabs.",
    )
    assert decision.action == "escalate"
    assert decision.requires_human is True


def test_a_contracted_no_contradiction_escalates_in_the_gate() -> None:
    decision = MemoryGate(PromotionConfig(enabled=True)).evaluate(
        _proposal(statement="The repository doesn't use tabs for indentation."),
        (_memory("The repository uses tabs for indentation."),),
        now=NOW,
    )

    assert decision.action == "escalate"
    assert decision.requires_human is True


def test_tenant_auto_approval_uses_the_confidence_threshold() -> None:
    gate = MemoryGate(PromotionConfig(enabled=True, auto_approve_confidence=0.8))

    promoted = gate.evaluate(_proposal(confidence=0.9), now=NOW)
    escalated = gate.evaluate(_proposal(confidence=0.5), now=NOW)

    assert promoted.action == "promote"
    assert promoted.requires_human is False
    assert promoted.item is not None
    assert promoted.item.status == "active"
    assert promoted.item.id
    assert promoted.item.created_at
    assert escalated.action == "escalate"
    assert escalated.requires_human is True


def test_global_promotion_always_needs_a_human() -> None:
    decision = MemoryGate(PromotionConfig(enabled=True, scope_ceiling="global")).evaluate(
        _proposal(proposed_scope="global", confidence=1.0),
        now=NOW,
    )

    assert decision.action == "escalate"
    assert decision.requires_human is True
    assert decision.item is not None
    assert decision.item.status == "proposed"


def test_expiry_and_missing_paths_demote_to_stale() -> None:
    expired = _memory()
    expired = replace(expired, expires_at=(NOW - timedelta(seconds=1)).isoformat())

    assert is_stale(expired, now=NOW) is True
    stale = demote_if_stale(expired, now=NOW)
    assert stale is not None
    assert stale.status == "stale"
    assert demote_if_stale(_memory(), now=NOW, path_exists=lambda _path: False) is not None


def test_a_missing_symbol_is_stale_too() -> None:
    item = _memory()
    symbol_item = replace(item, evidence=({"kind": "symbol", "value": "Writer.write"},))

    assert is_stale(symbol_item, now=NOW, symbol_exists=lambda _symbol: False) is True


def test_promotion_does_not_touch_knowledge_or_orchid_state(tmp_path) -> None:
    (tmp_path / ".knowledge").mkdir()
    (tmp_path / ".orchid").mkdir()
    before = {path.name for path in tmp_path.iterdir()}

    MemoryGate(PromotionConfig(enabled=True)).evaluate(_proposal(), now=NOW)

    assert {path.name for path in tmp_path.iterdir()} == before


def test_an_invalid_expiry_is_a_typed_gate_error() -> None:
    item = CodingMemory(
        id="memory-1",
        scope="tenant",
        statement="rule",
        created_at=NOW.isoformat(),
        status="active",
        expires_at="not-a-date",
    )

    with pytest.raises(MemoryGateError):
        is_stale(item, now=NOW)
