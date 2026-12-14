"""Load-time quota policy.

The matrix is validated twice for different reasons. The config loader checks
that every role agent's resolved primary and fallback model is a key in
``coding.quota.models`` so a typo fails before a run starts. This module adds the
policy checks that need the resolved role models: every role has a route, a
fallback never collapses onto its primary, and every declared limit is positive.

``assert_independent`` is the v1 reviewer invariant. It exists now, with no
reviewer role executed, so the rule and its normalisation are tested before the
reviewer arrives.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from ..config.schema import CodingConfig, QuotaModelConfig, QuotaWindow
from ..store.base import OrchidCodingStore
from .ledger import QuotaLedger, QuotaRoute

__all__ = [
    "QuotaPolicy",
    "QuotaPolicyError",
    "assert_independent",
    "normalise_model",
    "validate_quota_policy",
]

_ROLE_NAMES: tuple[str, ...] = ("planner", "implementer", "verifier")
_OPTIONAL_ROLE_NAMES: tuple[str, ...] = ("reviewer",)
_HIGH_FREQUENCY_ROLES: frozenset[str] = frozenset({"planner", "implementer"})
_SCARCE_TIERS: frozenset[str] = frozenset({"review", "escalation"})


class QuotaPolicyError(ValueError):
    """A quota allocation cannot be used; the message names the model and role."""

    code = "config_invalid"


_PROVIDER_ALIASES: frozenset[str] = frozenset(
    {
        "anthropic",
        "azure",
        "azure_ai",
        "bedrock",
        "claude",
        "cohere",
        "deepseek",
        "fireworks_ai",
        "gemini",
        "google",
        "groq",
        "litellm",
        "mistral",
        "moonshot",
        "ollama",
        "ollama_chat",
        "openai",
        "openrouter",
        "qwen",
        "together_ai",
        "vertex",
        "vertex_ai",
        "xai",
    }
)


def normalise_model(model: str) -> str:
    """Strip a known provider alias and lowercase, so aliases compare equal."""

    value = model.strip().lower()
    prefix, separator, rest = value.partition("/")
    if separator and prefix in _PROVIDER_ALIASES:
        return rest
    return value


def assert_independent(reviewer_model: str, implementer_model: str) -> None:
    """Fail when a reviewer would run on the implementer's model.

    This is the v1 invariant; v0 defines and tests it without executing a
    reviewer role.
    """

    if normalise_model(reviewer_model) == normalise_model(implementer_model):
        raise QuotaPolicyError(f"reviewer model must differ from implementer model; both resolve to {reviewer_model!r}")


@dataclass(frozen=True, slots=True)
class QuotaPolicy:
    """A validated allocation ready to build a ledger."""

    windows: tuple[QuotaWindow, ...]
    models: Mapping[str, QuotaModelConfig]
    on_exhausted: str
    routes: Mapping[str, QuotaRoute]
    warnings: tuple[str, ...] = ()

    def ledger(self, store: OrchidCodingStore, *, clock: Any | None = None) -> QuotaLedger:
        return QuotaLedger(
            store,
            models=self.models,
            windows=self.windows,
            on_exhausted=self.on_exhausted,  # type: ignore[arg-type]
            clock=clock,
        )


def validate_quota_policy(
    config: CodingConfig,
    role_models: Mapping[str, tuple[str, str | None]],
) -> QuotaPolicy:
    """Validate a resolved allocation and return the policy.

    ``role_models`` is the caller's resolved ``role -> (primary, fallback)``
    mapping; resolving agents to models is the role layer's job, so this
    function never reads YAML or imports an agent.
    """

    quota = config.quota
    if not quota.windows:
        raise QuotaPolicyError("coding.quota.windows must declare at least one window")
    routes: dict[str, QuotaRoute] = {}
    for role in (*_ROLE_NAMES, *_OPTIONAL_ROLE_NAMES):
        if role not in role_models:
            if role in _OPTIONAL_ROLE_NAMES:
                continue
            raise QuotaPolicyError(f"coding.roles.{role} is not resolved")
        primary, fallback = role_models[role]
        if not primary or not primary.strip():
            raise QuotaPolicyError(f"coding.roles.{role} has no primary model")
        if primary not in quota.models:
            raise QuotaPolicyError(f"coding.quota.models is missing model {primary!r} used by coding.roles.{role}")
        if fallback is not None and fallback not in quota.models:
            raise QuotaPolicyError(
                f"coding.quota.models is missing fallback_model {fallback!r} used by coding.roles.{role}"
            )
        if fallback is not None and normalise_model(fallback) == normalise_model(primary):
            raise QuotaPolicyError(
                f"coding.roles.{role}.fallback_model resolves to the same model as "
                f"llm.model ({primary!r}); declare a different model"
            )
        routes[role] = QuotaRoute(role=role, primary=primary, fallback=fallback)
    for model, model_config in quota.models.items():
        for window, limit in model_config.limits.items():
            if limit <= 0:
                raise QuotaPolicyError(f"coding.quota.models.{model}.limits.{window} must be positive")
    warnings: list[str] = []
    for role, route in routes.items():
        tier = quota.models[route.primary].role
        if role in _HIGH_FREQUENCY_ROLES and tier in _SCARCE_TIERS:
            warnings.append(
                f"coding.roles.{role} uses {tier} model {route.primary!r}; "
                "reserve high-scarcity models for review or escalation"
            )
    return QuotaPolicy(
        windows=tuple(quota.windows),
        models=dict(quota.models),
        on_exhausted=quota.on_exhausted,
        routes=routes,
        warnings=tuple(warnings),
    )
