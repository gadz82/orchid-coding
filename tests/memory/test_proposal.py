"""PromotionProposal value objects and scope rules."""

from __future__ import annotations

import pytest

from orchid_coding.memory.proposal import (
    EvidenceRef,
    PromotionProposal,
    ProposalError,
    promotion_scope_allowed,
)


def _proposal(**overrides: object) -> PromotionProposal:
    values: dict[str, object] = {
        "kind": "convention",
        "statement": "The repository builds with make -C workspace-py.",
        "evidence": (EvidenceRef("path", "Makefile"), EvidenceRef("run", "run-1", run_id="run-1")),
        "source_scope": "run",
        "proposed_scope": "tenant",
        "confidence": 0.82,
    }
    values.update(overrides)
    return PromotionProposal(**values)  # type: ignore[arg-type]


def test_a_proposal_round_trips_with_its_evidence() -> None:
    proposal = _proposal()

    payload = proposal.as_dict()
    restored = PromotionProposal.from_dict(payload)

    assert restored == proposal
    assert payload["evidence"][1] == {"kind": "run", "value": "run-1", "run_id": "run-1"}


def test_evidence_is_required_and_typed() -> None:
    with pytest.raises(ProposalError, match="evidence"):
        _proposal(evidence=())
    with pytest.raises(ProposalError, match="EvidenceRef"):
        _proposal(evidence=("Makefile",))


def test_statement_kind_scope_and_confidence_are_validated() -> None:
    with pytest.raises(ProposalError, match="statement"):
        _proposal(statement=" ")
    with pytest.raises(ProposalError, match="kind"):
        _proposal(kind="guess")
    with pytest.raises(ProposalError, match="scope"):
        _proposal(proposed_scope="planet")
    with pytest.raises(ProposalError, match="confidence"):
        _proposal(confidence=1.2)


def test_evidence_kind_and_empty_values_are_validated() -> None:
    with pytest.raises(ProposalError, match="evidence kind"):
        EvidenceRef("guess", "x")
    with pytest.raises(ProposalError, match="evidence kind"):
        EvidenceRef(["path"], "x")  # type: ignore[arg-type]
    with pytest.raises(ProposalError, match="non-empty"):
        EvidenceRef("path", " ")


def test_malformed_kinds_are_typed_errors_not_type_error() -> None:
    with pytest.raises(ProposalError, match="proposal kind"):
        PromotionProposal.from_dict(
            {
                "kind": ["convention"],
                "statement": "x",
                "evidence": [{"kind": "path", "value": "Makefile"}],
                "source_scope": "run",
                "proposed_scope": "tenant",
                "confidence": 0.5,
            }
        )
    with pytest.raises(ProposalError, match="evidence kind"):
        PromotionProposal.from_dict(
            {
                "kind": "convention",
                "statement": "x",
                "evidence": [{"kind": ["path"], "value": "Makefile"}],
                "source_scope": "run",
                "proposed_scope": "tenant",
                "confidence": 0.5,
            }
        )


def test_a_scope_ceiling_is_ordered_run_tenant_global() -> None:
    assert promotion_scope_allowed(_proposal(proposed_scope="run"), "run")
    assert promotion_scope_allowed(_proposal(proposed_scope="tenant"), "tenant")
    assert promotion_scope_allowed(_proposal(proposed_scope="global"), "global")
    assert not promotion_scope_allowed(_proposal(proposed_scope="global"), "tenant")
    with pytest.raises(ProposalError):
        promotion_scope_allowed(_proposal(), "planet")
