"""The quota ledger: one row per call per window and the next model selection.

Quota is account-wide, not per-run. ``run_id`` attributes a call to a run, but a
window is exhausted by every run's usage, so selection reads the global
aggregate. A model call writes one row per declared window because
``coding_llm_usage.window_key`` carries one horizon; reading the rows back
reconstructs the concurrent 5-hour, weekly and monthly budgets.

The 5-hour horizon is rolling at hour granularity: a call is keyed by its UTC
hour and the current window sums the current hour plus the previous four. The
weekly and monthly horizons use the ISO week and the calendar month.

Exhaustion never raises mid-task. :meth:`QuotaLedger.select` returns the declared
fallback and records one downgrade decision; only a task call ceiling or a run
with no usable model raises, and that signal is a :class:`PauseRequested` the run
session maps to a paused run.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from ..config.schema import DEFAULT_QUOTA_WINDOWS, QuotaModelConfig, QuotaWindow
from ..run.session import BudgetSnapshot, CallCeilingReached
from ..store.base import CodingDecision, CodingUsage, OrchidCodingStore, UsageWindow

__all__ = [
    "ModelSelection",
    "QuotaBudgetCounter",
    "QuotaError",
    "QuotaLedger",
    "QuotaRoute",
    "TaskCallCounter",
    "WindowUsage",
    "active_window_keys",
    "window_keys",
]

_WINDOW_ORDER: dict[str, int] = {"5h": 0, "week": 1, "month": 2}
_KNOWN_WINDOWS: frozenset[str] = frozenset(_WINDOW_ORDER)


class QuotaError(RuntimeError):
    """A ledger or counter contract was violated."""

    code = "quota_invalid"


def _clock_now(clock: Any) -> datetime:
    """Accept the ledger's callable and the run session's ``.now()`` protocol."""

    if callable(clock):
        return clock()
    now = getattr(clock, "now", None)
    if callable(now):
        return now()
    raise QuotaError("the quota clock must be callable or expose now()")


def _utc(at: datetime) -> datetime:
    if at.tzinfo is None:
        return at.replace(tzinfo=UTC)
    return at.astimezone(UTC)


def _iso(at: datetime) -> str:
    return _utc(at).isoformat()


def _bucket(kind: QuotaWindow, at: datetime) -> str:
    if kind == "5h":
        return at.strftime("%Y-%m-%dT%H")
    if kind == "week":
        iso = at.isocalendar()
        return f"{iso.year}-W{iso.week:02d}"
    if kind == "month":
        return at.strftime("%Y-%m")
    raise QuotaError(f"unknown quota window {kind!r}; accepted: {', '.join(sorted(_KNOWN_WINDOWS))}")


def window_keys(
    at: datetime,
    windows: Sequence[QuotaWindow] = DEFAULT_QUOTA_WINDOWS,
) -> dict[QuotaWindow, str]:
    """Return the ``{kind}:{bucket}`` key for every declared window at ``at``."""

    moment = _utc(at)
    keys: dict[QuotaWindow, str] = {}
    for kind in windows:
        if kind not in _KNOWN_WINDOWS:
            raise QuotaError(f"unknown quota window {kind!r}; accepted: {', '.join(sorted(_KNOWN_WINDOWS))}")
        keys[kind] = f"{kind}:{_bucket(kind, moment)}"
    return keys


def active_window_keys(
    at: datetime,
    kind: QuotaWindow,
    windows: Sequence[QuotaWindow] = DEFAULT_QUOTA_WINDOWS,
) -> frozenset[str]:
    """Return every bucket key that contributes to ``kind`` at ``at``.

    Only the 5-hour horizon spans several stored buckets; the weekly and
    monthly horizons are a single bucket. A known horizon that the ledger did
    not declare contributes nothing.
    """

    if kind not in _KNOWN_WINDOWS:
        raise QuotaError(f"unknown quota window {kind!r}; accepted: {', '.join(sorted(_KNOWN_WINDOWS))}")
    if kind not in windows:
        return frozenset()
    moment = _utc(at)
    if kind != "5h":
        return frozenset({window_keys(moment, (kind,))[kind]})
    return frozenset(window_keys(moment - timedelta(hours=offset), ("5h",))["5h"] for offset in range(5))


def _kind_from_key(window_key: str) -> str | None:
    kind, _, _ = window_key.partition(":")
    return kind if kind in _KNOWN_WINDOWS else None


@dataclass(frozen=True, slots=True)
class WindowUsage:
    """Current usage for one model and one horizon."""

    kind: QuotaWindow
    window_key: str
    model: str
    prompt_tokens: int
    completion_tokens: int
    calls: int
    estimated_tokens: int
    estimated_calls: int
    limit: int | None = None

    @property
    def used_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens

    @property
    def remaining_tokens(self) -> int | None:
        if self.limit is None:
            return None
        return max(0, self.limit - self.used_tokens)

    @property
    def exhausted(self) -> bool:
        return self.limit is not None and self.used_tokens >= self.limit

    @property
    def estimated(self) -> bool:
        return self.estimated_calls > 0


@dataclass(frozen=True, slots=True)
class ModelSelection:
    """The model a caller should use for the next call."""

    model: str
    primary: str
    fallback: str | None
    downgraded: bool
    exhausted: bool
    exhausted_windows: tuple[str, ...] = ()
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class QuotaRoute:
    """A role's primary and declared fallback model."""

    role: str
    primary: str
    fallback: str | None = None


@dataclass(slots=True)
class TaskCallCounter:
    """The per-task model-call budget shared by every role and decision call."""

    limit: int
    used: int = 0

    def __post_init__(self) -> None:
        if self.limit <= 0:
            raise QuotaError("the per-task call ceiling must be positive")

    @property
    def remaining(self) -> int:
        return max(0, self.limit - self.used)

    def check(self) -> None:
        """Raise the typed pause signal when no further call may start."""

        if self.used >= self.limit:
            raise CallCeilingReached(f"per-task call ceiling reached: {self.used}/{self.limit}")

    def record(self) -> None:
        self.used += 1


@dataclass(slots=True)
class _Accumulator:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    calls: int = 0
    estimated_tokens: int = 0
    estimated_calls: int = 0

    def add(self, row: UsageWindow) -> None:
        self.prompt_tokens += row.prompt_tokens
        self.completion_tokens += row.completion_tokens
        self.calls += row.calls
        self.estimated_tokens += row.estimated_tokens
        self.estimated_calls += row.estimated_calls


# ORCHID-MEM: 01a26995-ff94-7bb4-8970-7429fec78b96 — Window ledger: usage rows, estimated counts, fallback selection and the call ceiling.
class QuotaLedger:
    """Record calls and answer which model may be used next.

    ``models`` is the model-id-keyed quota matrix from ``coding.quota.models``.
    A model without a limit for a declared window is unbounded for that window.
    """

    def __init__(
        self,
        store: OrchidCodingStore,
        *,
        models: Mapping[str, QuotaModelConfig],
        windows: Sequence[QuotaWindow] = DEFAULT_QUOTA_WINDOWS,
        on_exhausted: Literal["fallback", "stop"] = "fallback",
        clock: Any | None = None,
    ) -> None:
        self._store = store
        self._models = dict(models)
        self._windows = tuple(windows)
        self._on_exhausted = on_exhausted
        self._clock = clock or (lambda: datetime.now(UTC))
        self._last_selection: dict[tuple[str, str], str] = {}
        self._validate()

    def _validate(self) -> None:
        if not self._windows:
            raise QuotaError("the quota ledger needs at least one window")
        if len(set(self._windows)) != len(self._windows):
            raise QuotaError("the quota ledger windows must be unique")
        for kind in self._windows:
            if kind not in _KNOWN_WINDOWS:
                raise QuotaError(f"unknown quota window {kind!r}")
        if self._on_exhausted not in ("fallback", "stop"):
            raise QuotaError("quota.on_exhausted must be 'fallback' or 'stop'")
        for model, config in self._models.items():
            if not model.strip():
                raise QuotaError("a quota model id must not be blank")
            unknown = sorted(set(config.limits) - set(self._windows))
            if unknown:
                raise QuotaError(f"quota model {model!r} declares unknown window(s) {', '.join(unknown)}")
            for window, limit in config.limits.items():
                if limit <= 0:
                    raise QuotaError(f"quota model {model!r} window {window!r} must be positive")

    @property
    def windows(self) -> tuple[QuotaWindow, ...]:
        return self._windows

    @property
    def models(self) -> Mapping[str, QuotaModelConfig]:
        return dict(self._models)

    @property
    def on_exhausted(self) -> str:
        return self._on_exhausted

    def supports(self, model: str) -> bool:
        """Whether ``model`` is declared in the quota matrix."""

        return model in self._models

    def _now(self, at: datetime | None) -> datetime:
        return _utc(at) if at is not None else _utc(_clock_now(self._clock))

    async def record(
        self,
        *,
        run_id: str,
        agent: str,
        role: str,
        model: str,
        prompt_tokens: int,
        completion_tokens: int,
        estimated: bool = False,
        at: datetime | None = None,
    ) -> tuple[CodingUsage, ...]:
        """Record one model call, one row per declared window."""

        if model not in self._models:
            raise QuotaError(f"model {model!r} is not declared in coding.quota.models")
        if prompt_tokens < 0 or completion_tokens < 0:
            raise QuotaError("token counts must not be negative")
        moment = self._now(at)
        rows: list[CodingUsage] = []
        for window_key in window_keys(moment, self._windows).values():
            row = CodingUsage(
                id=uuid.uuid4().hex,
                run_id=run_id,
                agent=agent,
                role=role,
                model=model,
                window_key=window_key,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                created_at=_iso(moment),
                estimated=estimated,
            )
            await self._store.record_usage(row)
            rows.append(row)
        return tuple(rows)

    async def usage(self, *, run_id: str | None = None, at: datetime | None = None) -> list[WindowUsage]:
        """Aggregate the current window per model, summing roles."""

        moment = self._now(at)
        rows = await self._store.usage_windows(run_id=run_id)
        active = {kind: active_window_keys(moment, kind, self._windows) for kind in self._windows}
        totals: dict[tuple[str, QuotaWindow], _Accumulator] = {}
        for row in rows:
            kind = _kind_from_key(row.window_key)
            if kind is None or kind not in active:
                continue
            if row.window_key not in active[kind]:
                continue
            key = (row.model, kind)  # type: ignore[index]
            totals.setdefault(key, _Accumulator()).add(row)
        # A model seen in any bucket keeps a zero row for the current bucket, so
        # a report shows "0 / limit" instead of silently omitting the model.
        for model in {row.model for row in rows}:
            for kind in self._windows:
                totals.setdefault((model, kind), _Accumulator())
        current_keys = window_keys(moment, self._windows)
        result: list[WindowUsage] = []
        for (model, kind), acc in sorted(totals.items(), key=lambda item: (item[0][0], _WINDOW_ORDER[item[0][1]])):
            config = self._models.get(model)
            limit = config.limits.get(kind) if config is not None else None
            result.append(
                WindowUsage(
                    kind=kind,
                    window_key=current_keys[kind],
                    model=model,
                    prompt_tokens=acc.prompt_tokens,
                    completion_tokens=acc.completion_tokens,
                    calls=acc.calls,
                    estimated_tokens=acc.estimated_tokens,
                    estimated_calls=acc.estimated_calls,
                    limit=limit,
                )
            )
        return result

    async def select(
        self,
        *,
        run_id: str,
        role: str,
        primary: str,
        fallback: str | None = None,
        at: datetime | None = None,
    ) -> ModelSelection:
        """Return the next model and record a downgrade when one happens."""

        moment = self._now(at)
        selection = await self._resolve_selection(
            primary=primary,
            fallback=fallback,
            at=moment,
        )
        if selection.downgraded and self._last_selection.get((run_id, role)) != selection.model:
            await self._record_downgrade(
                run_id=run_id,
                role=role,
                primary=primary,
                fallback=selection.model,
                reason=selection.reason or "",
                at=moment,
            )
        if not selection.exhausted:
            self._last_selection[(run_id, role)] = selection.model
        return selection

    async def _resolve_selection(
        self,
        *,
        primary: str,
        fallback: str | None,
        at: datetime,
    ) -> ModelSelection:
        if primary not in self._models:
            raise QuotaError(f"model {primary!r} is not declared in coding.quota.models")
        if fallback is not None and fallback not in self._models:
            raise QuotaError(f"fallback model {fallback!r} is not declared in coding.quota.models")
        states = await self.usage(at=at)
        by_model: dict[str, list[WindowUsage]] = {}
        for state in states:
            by_model.setdefault(state.model, []).append(state)
        primary_exhausted = [state for state in by_model.get(primary, []) if state.exhausted]
        if not primary_exhausted:
            return ModelSelection(
                model=primary,
                primary=primary,
                fallback=fallback,
                downgraded=False,
                exhausted=False,
            )
        exhausted_keys = tuple(state.window_key for state in primary_exhausted)
        reason = f"quota exhausted: {', '.join(exhausted_keys)}"
        if self._on_exhausted == "stop" or fallback is None:
            return ModelSelection(
                model=primary,
                primary=primary,
                fallback=fallback,
                downgraded=False,
                exhausted=True,
                exhausted_windows=exhausted_keys,
                reason=reason,
            )
        fallback_exhausted = [state for state in by_model.get(fallback, []) if state.exhausted]
        if fallback_exhausted:
            fallback_keys = tuple(state.window_key for state in fallback_exhausted)
            return ModelSelection(
                model=fallback,
                primary=primary,
                fallback=fallback,
                downgraded=False,
                exhausted=True,
                exhausted_windows=exhausted_keys + fallback_keys,
                reason=f"{reason}; fallback exhausted: {', '.join(fallback_keys)}",
            )
        return ModelSelection(
            model=fallback,
            primary=primary,
            fallback=fallback,
            downgraded=True,
            exhausted=False,
            exhausted_windows=exhausted_keys,
            reason=reason,
        )

    async def _record_downgrade(
        self,
        *,
        run_id: str,
        role: str,
        primary: str,
        fallback: str,
        reason: str,
        at: datetime,
    ) -> None:
        await self._store.record_decision(
            CodingDecision(
                id=uuid.uuid4().hex,
                run_id=run_id,
                point="quota_downgrade",
                provider="(ledger)",
                outcome=f"{primary}->{fallback}",
                created_at=_iso(at),
                model=fallback,
                latency_ms=0,
                fallback=True,
            )
        )

    async def snapshot(
        self,
        run_id: str,
        *,
        routes: Sequence[QuotaRoute] = (),
        at: datetime | None = None,
    ) -> BudgetSnapshot:
        """Return a run's call/token totals and whether no model is usable.

        Every call has one row per window, so totals are read from a single
        horizon to avoid counting a call three times. Without routes the ledger
        can only report exhaustion under the ``stop`` policy: under ``fallback``
        it does not know which fallback belongs to a run's roles.
        """

        moment = self._now(at)
        rows = await self._store.usage_windows(run_id=run_id)
        count_kind = self._windows[-1]
        calls = prompt_tokens = completion_tokens = 0
        for row in rows:
            if _kind_from_key(row.window_key) != count_kind:
                continue
            calls += row.calls
            prompt_tokens += row.prompt_tokens
            completion_tokens += row.completion_tokens
        exhausted = False
        if routes:
            for route in routes:
                selection = await self._resolve_selection(
                    primary=route.primary,
                    fallback=route.fallback,
                    at=moment,
                )
                exhausted = exhausted or selection.exhausted
        elif self._on_exhausted == "stop":
            states = await self.usage(at=moment)
            exhausted = any(state.exhausted for state in states)
        return BudgetSnapshot(
            calls=calls,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            exhausted=exhausted,
        )

    def for_run(self, run_id: str, *, routes: Sequence[QuotaRoute] = ()) -> QuotaBudgetCounter:
        """Bind the ledger to one run for the run session's ``BudgetCounter`` port."""

        return QuotaBudgetCounter(self, run_id, routes=tuple(routes))


class QuotaBudgetCounter:
    """The run-session budget port backed by the shared quota ledger."""

    def __init__(self, ledger: QuotaLedger, run_id: str, *, routes: Sequence[QuotaRoute] = ()) -> None:
        self._ledger = ledger
        self._run_id = run_id
        self._routes = tuple(routes)

    async def snapshot(self) -> BudgetSnapshot:
        return await self._ledger.snapshot(self._run_id, routes=self._routes)
