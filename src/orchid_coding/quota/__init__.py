"""Quota accounting: the ledger, the counting delegate and load-time policy."""

from __future__ import annotations

from .counting import (
    CountingChatModel,
    CountingModelError,
    QuotaExhausted,
    UsageTokens,
    estimate_tokens,
    extract_usage,
)
from .ledger import (
    ModelSelection,
    QuotaBudgetCounter,
    QuotaError,
    QuotaLedger,
    QuotaRoute,
    TaskCallCounter,
    WindowUsage,
    active_window_keys,
    window_keys,
)
from .policy import (
    QuotaPolicy,
    QuotaPolicyError,
    assert_independent,
    normalise_model,
    validate_quota_policy,
)

__all__ = [
    "CountingChatModel",
    "CountingModelError",
    "ModelSelection",
    "QuotaBudgetCounter",
    "QuotaError",
    "QuotaExhausted",
    "QuotaLedger",
    "QuotaPolicy",
    "QuotaPolicyError",
    "QuotaRoute",
    "TaskCallCounter",
    "UsageTokens",
    "WindowUsage",
    "active_window_keys",
    "assert_independent",
    "estimate_tokens",
    "extract_usage",
    "normalise_model",
    "validate_quota_policy",
    "window_keys",
]
