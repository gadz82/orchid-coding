"""Registration of the coding-owned framework decision points.

The specs are declarative data only: names, scopes, fallback policies and an
option validator that rejects unsupported per-point options. Registration is
idempotent and uses the public ``orchid_ai.decision`` registry; importing this
module never imports a provider or performs network/model calls.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from orchid_ai import OrchidDecisionFallbackPolicy, OrchidDecisionPointSpec
from orchid_ai.decision import get_decision_point, register_decision_point

__all__ = [
    "COUNCIL_FALLBACK_MODE",
    "COUNCIL_INVOCATION",
    "DIFF_RISK",
    "DIFF_RISK_FALLBACK_MODE",
    "council_invocation_spec",
    "diff_risk_spec",
    "register_coding_decision_points",
]

COUNCIL_INVOCATION = "council_invocation"
DIFF_RISK = "diff_risk"
COUNCIL_FALLBACK_MODE = "single_implementer"
DIFF_RISK_FALLBACK_MODE = "high"


def _reject_options(label: str):
    """Validate point-specific YAML; both coding points expose no options yet."""

    def validate(binding: Mapping[str, Any]) -> None:
        if not isinstance(binding, Mapping):
            raise ValueError("binding must be a mapping")  # noqa: TRY004 - registry validators raise ValueError
        options = binding.get("options")
        if options is None:
            return
        if not isinstance(options, Mapping):
            raise ValueError(f"{label}.options must be a mapping")  # noqa: TRY004 - registry validator vocabulary
        if options:
            unknown = ", ".join(sorted(str(key) for key in options))
            raise ValueError(f"{label} does not accept options (got: {unknown})")

    return validate


def council_invocation_spec() -> OrchidDecisionPointSpec:
    """Return the fleet-scoped council invocation decision point spec."""

    return OrchidDecisionPointSpec(
        name=COUNCIL_INVOCATION,
        scope="fleet",
        fallback=OrchidDecisionFallbackPolicy(
            mode=COUNCIL_FALLBACK_MODE,
            description="Skip council deliberation and use the normal single-implementer path.",
        ),
        description="Decide whether a task should use the configured council deliberation pipeline.",
        validate_config=_reject_options(f"decisions.points.{COUNCIL_INVOCATION}"),
    )


def diff_risk_spec() -> OrchidDecisionPointSpec:
    """Return the agent-scoped diff risk decision point spec."""

    return OrchidDecisionPointSpec(
        name=DIFF_RISK,
        scope="agent",
        fallback=OrchidDecisionFallbackPolicy(
            mode=DIFF_RISK_FALLBACK_MODE,
            description="Treat an unavailable or uncertain risk judgement as high risk.",
        ),
        description="Classify the risk of an applied change as high, medium or low.",
        validate_config=_reject_options(f"decisions.points.{DIFF_RISK}"),
    )


# ORCHID-MEM: 01a28004-4fc0-7dc3-9938-027d7df22a10 — Coding decision-point registration (council_invocation, diff_risk) via public registry.
def register_coding_decision_points() -> tuple[OrchidDecisionPointSpec, OrchidDecisionPointSpec]:
    """Register both coding decision points idempotently and return their specs."""

    registered: list[OrchidDecisionPointSpec] = []
    for spec in (council_invocation_spec(), diff_risk_spec()):
        try:
            existing = get_decision_point(spec.name)
        except KeyError:
            existing = register_decision_point(spec)
        registered.append(existing)
    return registered[0], registered[1]
