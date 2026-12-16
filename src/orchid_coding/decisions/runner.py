"""Deterministic short-circuits, model calls and audit rows for coding decisions.

The runner is a small adapter over the public ``orchid_ai`` decision contracts.
It never imports a provider: concrete models are injected as a mapping or via a
lazy builder at the composition root. Deterministic rules always run before a
model is consulted, and every outcome (rule, model or fallback) produces one
bounded ``CodingDecision`` audit row when a store/run is configured.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from orchid_ai import (
    OrchidDecisionError,
    OrchidDecisionModel,
    OrchidDecisionQuestion,
    OrchidDecisionState,
)

from ..store.base import CodingDecision

__all__ = [
    "COUNCIL_QUESTION",
    "DIFF_RISK_OPTIONS",
    "DIFF_RISK_QUESTION",
    "HIGH_RISK_APPROVAL_KINDS",
    "RISKY_PATH_MARKERS",
    "DecisionBinding",
    "DecisionCallUsage",
    "DecisionOutcome",
    "DecisionRunner",
    "council_invocation_question",
    "council_invocation_rule",
    "council_invocation_state",
    "diff_risk_question",
    "diff_risk_state",
    "normalise_diff_stat",
    "risky_council_signal",
]

COUNCIL_QUESTION = "council_invocation"
DIFF_RISK_QUESTION = "diff_risk"
DIFF_RISK_OPTIONS: tuple[str, ...] = ("high", "medium", "low")
HIGH_RISK_APPROVAL_KINDS: frozenset[str] = frozenset({"agents_md_write"})
RISKY_PATH_MARKERS: tuple[str, ...] = (
    "auth",
    "security",
    "secret",
    "crypto",
    "permission",
    "login",
    "token",
)
_LARGE_SCOPE_PATHS = 8
_MAX_PATHS = 50
_MAX_PATH_LENGTH = 200
_MAX_TEXT_LENGTH = 1000
_MAX_REASON_LENGTH = 300
_MAX_DIFF_COUNT = 1_000_000
_MAX_OPTIONS = 20


@dataclass(frozen=True, slots=True)
class DecisionBinding:
    """Resolved binding data for one decision point."""

    model: str | None = None
    confidence_threshold: float = 0.75
    timeout_seconds: float | None = None
    options: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class DecisionCallUsage:
    """Bounded metadata handed to the composition root after an actual model call."""

    point: str
    provider: str
    model: str
    usage: Mapping[str, int]
    latency_ms: float


@dataclass(frozen=True, slots=True)
class DecisionOutcome:
    """Result of evaluating one decision point."""

    point: str
    value: bool | str
    source: str
    provider: str
    rule: str | None = None
    fallback: bool = False
    model: str | None = None
    confidence: float | None = None
    latency_ms: int | None = None
    usage: Mapping[str, int] = field(default_factory=dict)
    reason: str | None = None


def council_invocation_rule(
    *,
    enabled: bool,
    invocation: str,
    task_constraints: Sequence[str] = (),
    target_paths: Sequence[str] = (),
) -> tuple[bool, str] | None:
    """Return a deterministic ``(value, rule)`` outcome, or ``None`` to consult a model.

    ``always`` and obvious ``risky`` signals are decisive and never call a
    model; disabled council is always false. ``risky`` without a risky signal
    and ``decision`` are inconclusive here.
    """

    constraints = _as_string_sequence(task_constraints, "task_constraints")
    paths = _as_string_sequence(target_paths, "target_paths")
    if not enabled:
        return False, "disabled"
    if invocation == "always":
        return True, "always"
    if invocation == "risky":
        if risky_council_signal(constraints, paths) is True:
            return True, "risky"
        return None
    if invocation == "decision":
        return None
    return None


def council_invocation_question() -> OrchidDecisionQuestion:
    """Typed boolean question used by the council invocation decision point."""

    return OrchidDecisionQuestion(
        name=COUNCIL_QUESTION,
        kind="boolean",
        instructions=(
            "Answer true only when this task clearly benefits from council deliberation; "
            "otherwise false selects the normal single-implementer path."
        ),
    )


def diff_risk_question() -> OrchidDecisionQuestion:
    """Typed choice question ordered most-conservative-first."""

    return OrchidDecisionQuestion(
        name=DIFF_RISK_QUESTION,
        kind="choice",
        instructions="Classify the applied change risk; choose high when uncertain.",
        options=DIFF_RISK_OPTIONS,
    )


def risky_council_signal(
    task_constraints: Sequence[str] = (),
    target_paths: Sequence[str] = (),
) -> bool | None:
    """Return ``True`` for an obvious risky task, ``None`` when inconclusive.

    The conservative signal mirrors the v1 review heuristic: security-sensitive
    paths/constraints or a large target scope. Any other result is inconclusive
    so an explicitly bound decision model may be consulted; without a model the
    caller falls back to no council.
    """

    constraints = _as_string_sequence(task_constraints, "task_constraints")
    paths = _as_string_sequence(target_paths, "target_paths")
    haystacks = [item.lower() for item in paths] + [item.lower() for item in constraints]
    if any(marker in text for text in haystacks for marker in RISKY_PATH_MARKERS):
        return True
    if len(paths) >= _LARGE_SCOPE_PATHS:
        return True
    return None


def _clip_text(value: Any, limit: int = _MAX_TEXT_LENGTH) -> str:
    text = "" if value is None else str(value)
    return text[:limit]


def _bounded_paths(paths: Sequence[str]) -> tuple[list[str], int]:
    bounded = [_clip_text(path, _MAX_PATH_LENGTH) for path in list(paths)[:_MAX_PATHS]]
    return bounded, len(paths)


def _bounded_strings(values: Sequence[str], limit: int = _MAX_OPTIONS) -> list[str]:
    return [_clip_text(value, _MAX_PATH_LENGTH) for value in list(values)[:limit]]


def _as_string_sequence(values: Any, name: str) -> list[str]:
    if not isinstance(values, Sequence) or isinstance(values, (str, bytes, bytearray)):
        raise ValueError(f"{name} must be a sequence of strings")  # noqa: TRY004 - public call validation
    items: list[str] = []
    for item in values:
        if not isinstance(item, str):
            raise ValueError(f"{name} entries must be strings")  # noqa: TRY004 - public call validation
        items.append(item)
    return items


def _bounded_count(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return max(0, min(value, _MAX_DIFF_COUNT))
    if isinstance(value, (list, tuple, set, frozenset)):
        return min(len(value), _MAX_DIFF_COUNT)
    return 0


def normalise_diff_stat(diff_stat: Mapping[str, Any] | None) -> dict[str, int]:
    """Return bounded counts from the common diff-stat spellings."""

    if diff_stat is None:
        return {"files": 0, "lines_added": 0, "lines_removed": 0, "deleted": 0}
    if not isinstance(diff_stat, Mapping):
        raise ValueError("diff_stat must be a mapping or None")  # noqa: TRY004 - public call validation

    def first(*names: str) -> Any:
        for name in names:
            if name in diff_stat:
                return diff_stat[name]
        return 0

    return {
        "files": _bounded_count(first("files", "files_changed", "changed_files")),
        "lines_added": _bounded_count(first("lines_added", "added", "insertions")),
        "lines_removed": _bounded_count(first("lines_removed", "removed")),
        "deleted": _bounded_count(first("deleted", "files_deleted", "deletions_count", "deletions")),
    }


def council_invocation_state(
    *,
    goal: str | None = None,
    invocation: str = "decision",
    task_constraints: Sequence[str] = (),
    target_paths: Sequence[str] = (),
) -> OrchidDecisionState:
    """Build bounded JSON-safe state for a council invocation decision call."""

    path_list = _as_string_sequence(target_paths, "target_paths")
    constraint_list = _as_string_sequence(task_constraints, "task_constraints")
    paths, path_count = _bounded_paths(path_list)
    constraints = _bounded_strings(constraint_list, limit=10)
    return OrchidDecisionState(
        text=_clip_text(goal),
        payload={
            "invocation": invocation,
            "task_constraints": constraints,
            "target_paths": paths,
            "target_path_count": path_count,
            "risky_signal": risky_council_signal(constraints, paths),
        },
    )


def diff_risk_state(
    *,
    diff_stat: Mapping[str, Any] | None,
    touched_paths: Sequence[str],
    include: Sequence[str],
    exclude: Sequence[str],
    allow_delete: bool,
    approval_kind: str | None,
    deletion_count: int | None,
    out_of_scope: bool,
) -> OrchidDecisionState:
    """Build bounded JSON-safe state for a diff risk decision call."""

    path_list = _as_string_sequence(touched_paths, "touched_paths")
    include_list = _as_string_sequence(include, "include")
    exclude_list = _as_string_sequence(exclude, "exclude")
    paths, path_count = _bounded_paths(path_list)
    counts = normalise_diff_stat(diff_stat)
    return OrchidDecisionState(
        text="classify applied coding diff risk",
        payload={
            "diff_stat": counts,
            "touched_paths": paths,
            "touched_count": path_count,
            "scope": {
                "include": _bounded_strings(include_list),
                "exclude": _bounded_strings(exclude_list),
                "result": "out_of_scope" if out_of_scope else "in_scope",
            },
            "allow_delete": bool(allow_delete),
            "approval_kind": _clip_text(approval_kind, 100) if approval_kind else None,
            "deletion_count": _bounded_count(deletion_count),
        },
    )


def _out_of_scope(paths: Sequence[str], include: Sequence[str], exclude: Sequence[str]) -> bool:
    if not include and not exclude:
        return False
    from ..config.globs import matches  # local import keeps decisions import acyclic

    include_patterns = list(include) or ["**/*"]
    exclude_patterns = list(exclude)
    for raw_path in paths:
        path = str(raw_path).replace("\\", "/")
        while path.startswith("./"):
            path = path[2:]
        if not any(matches(path, pattern) for pattern in include_patterns):
            return True
        if any(matches(path, pattern) for pattern in exclude_patterns):
            return True
    return False


# ORCHID-MEM: 01a28004-4fed-72f3-86e1-63e0c2f0e8d0 — Coding decision runner: deterministic short-circuits, bounded model calls, fallbacks and audit rows.
class DecisionRunner:
    """Evaluate coding decision points without hidden model calls.

    ``models`` and ``model_builder`` are injected by the composition root; no
    provider module is imported here. ``bindings`` maps point names to
    ``DecisionBinding``/mapping/framework binding objects, or ``agents_config``
    supplies framework decision resolution. A point without a resolved binding
    never calls a model.
    """

    def __init__(
        self,
        *,
        store: Any | None = None,
        run_id: str | None = None,
        task_id: str | None = None,
        models: Mapping[str, Any] | None = None,
        model_builder: Callable[[str], Any] | None = None,
        bindings: Mapping[str, Any] | None = None,
        agents_config: Any | None = None,
        usage_hook: Callable[[DecisionCallUsage], Any] | None = None,
        clock: Callable[[], Any] | None = None,
    ) -> None:
        if store is not None and (not isinstance(run_id, str) or not run_id.strip()):
            raise ValueError("run_id is required when a decision store is provided")
        self._store = store
        self._run_id = run_id
        self._task_id = task_id
        self._models = dict(models or {})
        self._model_builder = model_builder
        self._bindings = dict(bindings) if bindings is not None else None
        self._agents_config = agents_config
        self._usage_hook = usage_hook
        self._clock = clock

    # ── Public decision points ──────────────────────────────────────────

    async def decide_council_invocation(
        self,
        *,
        enabled: bool,
        invocation: str = "decision",
        goal: str | None = None,
        task_constraints: Sequence[str] = (),
        target_paths: Sequence[str] = (),
        timeout: float | None = None,
    ) -> DecisionOutcome:
        """Decide whether council deliberation should run for one task."""

        if invocation not in {"decision", "always", "risky"}:
            raise ValueError("invocation must be one of: decision, always, risky")
        constraints = _as_string_sequence(task_constraints, "task_constraints")
        paths = _as_string_sequence(target_paths, "target_paths")
        rule = council_invocation_rule(
            enabled=enabled,
            invocation=invocation,
            task_constraints=constraints,
            target_paths=paths,
        )
        if rule is not None:
            value, rule_name = rule
            return await self._rule_council(rule_name, value, fallback=False)
        binding = self._binding("council_invocation")
        if binding is None:
            if invocation == "risky":
                return await self._rule_council("risky_unbound", False, fallback=True)
            return await self._rule_council("unbound", False, fallback=False)
        return await self._consult_council(
            binding,
            goal=goal,
            invocation=invocation,
            task_constraints=constraints,
            target_paths=paths,
            timeout=timeout,
        )

    async def decide_diff_risk(
        self,
        *,
        diff_stat: Mapping[str, Any] | None = None,
        touched_paths: Sequence[str] = (),
        include: Sequence[str] = (),
        exclude: Sequence[str] = (),
        allow_delete: bool = False,
        approval_kind: str | None = None,
        approval_risk: str | None = None,
        deletion_count: int | None = None,
        timeout: float | None = None,
    ) -> DecisionOutcome:
        """Classify an applied diff as ``high``, ``medium`` or ``low``.

        Deterministic short-circuits run before any model lookup: out-of-scope
        paths, forbidden deletions and high-risk approvals are always ``high``;
        an empty diff is always ``low``. Otherwise a bound decision model may
        be consulted and any error/low-confidence/invalid answer falls back to
        ``high``.
        """

        paths = _as_string_sequence(touched_paths, "touched_paths")
        includes = _as_string_sequence(include, "include")
        excludes = _as_string_sequence(exclude, "exclude")
        if deletion_count is not None and (
            isinstance(deletion_count, bool) or not isinstance(deletion_count, int) or deletion_count < 0
        ):
            raise ValueError("deletion_count must be a non-negative integer or None")
        counts = normalise_diff_stat(diff_stat)
        out_of_scope = _out_of_scope(paths, includes, excludes)
        if out_of_scope:
            return await self._rule_diff("out_of_scope", "high", fallback=False)
        deletions = counts["deleted"] + _bounded_count(deletion_count)
        if not allow_delete and deletions > 0:
            return await self._rule_diff("deletion_disallowed", "high", fallback=False)
        if (approval_kind is not None and approval_kind in HIGH_RISK_APPROVAL_KINDS) or approval_risk == "high":
            return await self._rule_diff("high_risk_approval", "high", fallback=False)
        if (
            not paths
            and counts["files"] == 0
            and counts["lines_added"] == 0
            and counts["lines_removed"] == 0
            and counts["deleted"] == 0
            and not deletion_count
        ):
            return await self._rule_diff("empty_diff", "low", fallback=False)
        binding = self._binding("diff_risk")
        if binding is None:
            return await self._rule_diff("unbound", "high", fallback=True)
        return await self._consult_diff(
            binding,
            diff_stat=diff_stat,
            touched_paths=paths,
            include=includes,
            exclude=excludes,
            allow_delete=allow_delete,
            approval_kind=approval_kind,
            deletion_count=deletion_count,
            out_of_scope=False,
            timeout=timeout,
        )

    # ── Rules and audit ─────────────────────────────────────────────────

    async def _rule_council(self, rule: str, value: bool, *, fallback: bool) -> DecisionOutcome:
        outcome = DecisionOutcome(
            point="council_invocation",
            value=value,
            source="fallback" if fallback else "rule",
            provider="(rule)",
            rule=rule,
            fallback=fallback,
            latency_ms=0,
            reason=rule,
        )
        await self._record(outcome)
        return outcome

    async def _rule_diff(
        self,
        rule: str,
        value: str,
        *,
        fallback: bool,
    ) -> DecisionOutcome:
        outcome = DecisionOutcome(
            point="diff_risk",
            value=value,
            source="fallback" if fallback else "rule",
            provider="(rule)",
            rule=rule,
            fallback=fallback,
            latency_ms=0,
            reason=rule,
        )
        await self._record(outcome)
        return outcome

    async def _record(self, outcome: DecisionOutcome, *, id: str | None = None) -> None:
        value: bool | str = outcome.value
        if isinstance(value, str):
            value = _clip_text(value, 100)
        payload: dict[str, Any] = {
            "value": value,
            "source": _clip_text(outcome.source, 32),
            "rule": _clip_text(outcome.rule, 64) if outcome.rule else None,
            "reason": _clip_text(outcome.reason, _MAX_REASON_LENGTH) if outcome.reason else None,
            "usage": _bounded_usage(outcome.usage),
        }
        text = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        while len(text) > 1500 and payload["usage"]:
            payload["usage"].pop(next(iter(payload["usage"])))
            text = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        if len(text) > 1500:
            payload["reason"] = _clip_text(payload.get("reason"), 120)
            text = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        if len(text) > 1500:
            payload["reason"] = None
            text = json.dumps(payload, sort_keys=True, separators=(",", ":"))

        if self._store is None:
            return
        decision = CodingDecision(
            id=id or uuid.uuid4().hex,
            run_id=self._run_id or "",
            task_id=self._task_id,
            point=outcome.point,
            provider=outcome.provider,
            outcome=text,
            created_at=self._now(),
            model=outcome.model,
            latency_ms=outcome.latency_ms,
            confidence=outcome.confidence,
            fallback=outcome.fallback,
        )
        result = self._store.record_decision(decision)
        if inspect.isawaitable(result):
            await result

    def _now(self) -> str:
        value = self._clock() if self._clock is not None else datetime.now(UTC)
        if isinstance(value, datetime):
            return value.isoformat()
        return str(value)

    # ── Binding/model resolution ────────────────────────────────────────

    def _binding(self, point: str) -> DecisionBinding | None:
        raw: Any = None
        found = False
        if self._bindings is not None and point in self._bindings:
            raw = self._bindings[point]
            found = True
        elif self._agents_config is not None:
            decisions = getattr(self._agents_config, "decisions", None)
            resolve = getattr(decisions, "resolve", None)
            if callable(resolve):
                try:
                    raw = resolve(point)
                except Exception:  # noqa: BLE001 - unreadable/invalid bindings mean unbound
                    raw = None
                found = True
        if not found or raw is None:
            return None
        return self._coerce_binding(raw)

    @staticmethod
    def _coerce_binding(raw: Any) -> DecisionBinding | None:
        if isinstance(raw, DecisionBinding):
            return raw
        if isinstance(raw, Mapping):
            if raw.get("enabled") is False:
                return None
            threshold = raw.get("confidence_threshold", 0.75)
            options = raw.get("options") or {}
            timeout = raw.get("timeout_seconds")
            return DecisionBinding(
                model=raw.get("model"),
                confidence_threshold=float(threshold),
                timeout_seconds=float(timeout) if timeout is not None else None,
                options=dict(options) if isinstance(options, Mapping) else {},
            )
        if getattr(raw, "enabled", None) is False:
            return None
        threshold = getattr(raw, "confidence_threshold", 0.75)
        options = getattr(raw, "options", None) or {}
        timeout = getattr(raw, "timeout_seconds", None)
        return DecisionBinding(
            model=getattr(raw, "model", None),
            confidence_threshold=float(threshold),
            timeout_seconds=float(timeout) if timeout is not None else None,
            options=dict(options) if isinstance(options, Mapping) else {},
        )

    async def _model_for(self, binding: DecisionBinding) -> OrchidDecisionModel | Any | None:
        if not binding.model:
            return None
        model = self._models.get(binding.model)
        if model is not None:
            return model
        if self._model_builder is None:
            return None
        try:
            built = self._model_builder(binding.model)
            if inspect.isawaitable(built):
                built = await built
        except Exception:  # noqa: BLE001 - builder failure falls back safely without a call
            return None
        return built

    # ── Model-backed evaluation ─────────────────────────────────────────

    async def _consult_council(
        self,
        binding: DecisionBinding,
        *,
        goal: str | None,
        invocation: str,
        task_constraints: Sequence[str],
        target_paths: Sequence[str],
        timeout: float | None,
    ) -> DecisionOutcome:
        model = await self._model_for(binding)
        if model is None:
            return await self._fallback_council("model_unavailable")
        state = council_invocation_state(
            goal=goal,
            invocation=invocation,
            task_constraints=task_constraints,
            target_paths=target_paths,
        )
        result, error, latency, error_provider = await self._call_model(
            model,
            state,
            (council_invocation_question(),),
            timeout=timeout if timeout is not None else binding.timeout_seconds,
        )
        if error is not None or result is None:
            return await self._fallback_council(
                error or "model_error",
                latency=latency,
                provider=error_provider or binding.model or "(rule)",
                model=binding.model,
            )
        answer = result.answers.get(COUNCIL_QUESTION)
        valid = (
            answer is not None
            and answer.kind == "boolean"
            and not answer.refusal
            and isinstance(answer.value, bool)
            and answer.confidence >= binding.confidence_threshold
        )
        usage = dict(result.usage)
        if valid and answer is not None:
            outcome = DecisionOutcome(
                point="council_invocation",
                value=bool(answer.value),
                source="model",
                provider=result.provider,
                model=result.model,
                confidence=answer.confidence,
                latency_ms=latency,
                usage=usage,
            )
            await self._record(outcome)
            await self._notify_usage(outcome)
            return outcome
        reason = _invalid_answer_reason(answer, binding.confidence_threshold)
        outcome = DecisionOutcome(
            point="council_invocation",
            value=False,
            source="fallback",
            provider=result.provider,
            model=result.model,
            confidence=answer.confidence if answer is not None else None,
            latency_ms=latency,
            usage=usage,
            fallback=True,
            reason=reason,
        )
        await self._record(outcome)
        await self._notify_usage(outcome)
        return outcome

    async def _fallback_council(
        self,
        reason: str,
        *,
        latency: int = 0,
        provider: str = "(rule)",
        model: str | None = None,
    ) -> DecisionOutcome:
        outcome = DecisionOutcome(
            point="council_invocation",
            value=False,
            source="fallback",
            provider=provider,
            rule="fallback",
            fallback=True,
            model=model,
            latency_ms=latency,
            reason=reason,
        )
        await self._record(outcome)
        if model is not None and provider != "(rule)":
            await self._notify_usage(outcome)
        return outcome

    async def _consult_diff(
        self,
        binding: DecisionBinding,
        *,
        diff_stat: Mapping[str, Any] | None,
        touched_paths: Sequence[str],
        include: Sequence[str],
        exclude: Sequence[str],
        allow_delete: bool,
        approval_kind: str | None,
        deletion_count: int | None,
        out_of_scope: bool,
        timeout: float | None,
    ) -> DecisionOutcome:
        model = await self._model_for(binding)
        if model is None:
            return await self._rule_diff("model_unavailable", "high", fallback=True)
        state = diff_risk_state(
            diff_stat=diff_stat,
            touched_paths=touched_paths,
            include=include,
            exclude=exclude,
            allow_delete=allow_delete,
            approval_kind=approval_kind,
            deletion_count=deletion_count,
            out_of_scope=out_of_scope,
        )
        result, error, latency, error_provider = await self._call_model(
            model,
            state,
            (diff_risk_question(),),
            timeout=timeout if timeout is not None else binding.timeout_seconds,
        )
        if error is not None or result is None:
            outcome = DecisionOutcome(
                point="diff_risk",
                value="high",
                source="fallback",
                provider=error_provider or binding.model or "(rule)",
                model=binding.model,
                latency_ms=latency,
                fallback=True,
                reason=error or "model_error",
            )
            await self._record(outcome)
            await self._notify_usage(outcome)
            return outcome
        answer = result.answers.get(DIFF_RISK_QUESTION)
        valid = (
            answer is not None
            and answer.kind == "choice"
            and not answer.refusal
            and isinstance(answer.value, str)
            and answer.value in DIFF_RISK_OPTIONS
            and answer.confidence >= binding.confidence_threshold
        )
        usage = dict(result.usage)
        if valid and answer is not None:
            outcome = DecisionOutcome(
                point="diff_risk",
                value=str(answer.value),
                source="model",
                provider=result.provider,
                model=result.model,
                confidence=answer.confidence,
                latency_ms=latency,
                usage=usage,
            )
            await self._record(outcome)
            await self._notify_usage(outcome)
            return outcome
        reason = _invalid_answer_reason(answer, binding.confidence_threshold)
        outcome = DecisionOutcome(
            point="diff_risk",
            value="high",
            source="fallback",
            provider=result.provider,
            model=result.model,
            confidence=answer.confidence if answer is not None else None,
            latency_ms=latency,
            usage=usage,
            fallback=True,
            reason=reason,
        )
        await self._record(outcome)
        await self._notify_usage(outcome)
        return outcome

    async def _call_model(
        self,
        model: Any,
        state: OrchidDecisionState,
        questions: tuple[OrchidDecisionQuestion, ...],
        *,
        timeout: float | None,
    ) -> tuple[Any | None, str | None, int, str | None]:
        started = time.perf_counter()
        try:
            result = model.decide(state, questions, timeout=timeout)
            if inspect.isawaitable(result):
                result = await result
        except (OrchidDecisionError, TimeoutError, ValueError, TypeError) as exc:
            elapsed = (time.perf_counter() - started) * 1000.0
            code = getattr(exc, "code", None) or type(exc).__name__.lower()
            provider = getattr(exc, "provider", None) or None
            return None, f"{code}".strip(":"), round(elapsed), provider
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - unknown provider failures must fall back safely
            elapsed = (time.perf_counter() - started) * 1000.0
            return None, f"provider_error:{type(exc).__name__}", round(elapsed), None
        latency_ms = getattr(result, "latency_ms", 0.0)
        if not isinstance(latency_ms, (int, float)) or latency_ms <= 0:
            latency_ms = (time.perf_counter() - started) * 1000.0
        return result, None, max(0, round(latency_ms)), None

    async def _notify_usage(self, outcome: DecisionOutcome) -> None:
        if self._usage_hook is None:
            return
        if outcome.model is None or outcome.provider == "(rule)":
            return
        record = DecisionCallUsage(
            point=outcome.point,
            provider=outcome.provider,
            model=outcome.model,
            usage=dict(outcome.usage),
            latency_ms=float(outcome.latency_ms or 0),
        )
        result = self._usage_hook(record)
        if inspect.isawaitable(result):
            await result


def _bounded_usage(usage: Mapping[str, Any]) -> dict[str, int]:
    bounded: dict[str, int] = {}
    for key in sorted(usage)[:8]:
        value = usage[key]
        if isinstance(value, bool) or not isinstance(value, int):
            continue
        bounded[_clip_text(key, 48)] = max(0, min(value, 1_000_000_000_000))
    return bounded


def _invalid_answer_reason(answer: Any, threshold: float) -> str:
    if answer is None:
        return "missing_answer"
    if answer.refusal:
        return "refusal"
    if answer.confidence < threshold:
        return "low_confidence"
    return "invalid_answer"
