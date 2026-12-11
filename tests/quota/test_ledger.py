"""Quota ledger, counting delegate and load-time policy."""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from pydantic import PrivateAttr

from orchid_coding.config.schema import CodingConfig, QuotaConfig, QuotaModelConfig
from orchid_coding.quota import (
    CountingChatModel,
    CountingModelError,
    ModelSelection,
    QuotaError,
    QuotaExhausted,
    QuotaLedger,
    QuotaPolicyError,
    QuotaRoute,
    TaskCallCounter,
    active_window_keys,
    assert_independent,
    estimate_tokens,
    extract_usage,
    normalise_model,
    validate_quota_policy,
    window_keys,
)
from orchid_coding.run.session import CallCeilingReached
from orchid_coding.store.base import CodingDecision, CodingUsage, UsageWindow

NOW = datetime(2026, 12, 10, 14, 30, tzinfo=UTC)


class FakeUsageStore:
    """The two usage operations the ledger needs, plus the decision journal."""

    def __init__(self) -> None:
        self.rows: list[CodingUsage] = []
        self.decisions: list[CodingDecision] = []

    async def record_usage(self, usage: CodingUsage) -> CodingUsage:
        self.rows.append(usage)
        return usage

    async def usage_windows(self, *, run_id: str | None = None) -> list[UsageWindow]:
        grouped: dict[tuple[str, str, str], list[CodingUsage]] = {}
        for row in self.rows:
            if run_id is not None and row.run_id != run_id:
                continue
            grouped.setdefault((row.window_key, row.model, row.role), []).append(row)
        return [
            UsageWindow(
                window_key=window_key,
                model=model,
                role=role,
                prompt_tokens=sum(row.prompt_tokens for row in rows),
                completion_tokens=sum(row.completion_tokens for row in rows),
                calls=len(rows),
                estimated_tokens=sum(row.prompt_tokens + row.completion_tokens for row in rows if row.estimated),
                estimated_calls=sum(1 for row in rows if row.estimated),
            )
            for (window_key, model, role), rows in sorted(grouped.items())
        ]

    async def record_decision(self, decision: CodingDecision) -> CodingDecision:
        self.decisions.append(decision)
        return decision


class ScriptedChatModel(BaseChatModel):
    """A deterministic chat model with a scripted response and a call log."""

    _response: AIMessage = PrivateAttr()
    _calls: list[Any] = PrivateAttr(default_factory=list)
    _bound: bool = PrivateAttr(default=False)
    _structured: bool = PrivateAttr(default=False)

    def __init__(self, response: AIMessage) -> None:
        super().__init__()
        self._response = response
        self._calls = []
        self._bound = False
        self._structured = False

    @property
    def calls(self) -> list[Any]:
        return self._calls

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def _generate(
        self,
        messages: Any,
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        self._calls.append(messages)
        return ChatResult(generations=[ChatGeneration(message=self._response)])

    async def _agenerate(
        self,
        messages: Any,
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        return self._generate(messages, stop=stop, run_manager=run_manager, **kwargs)

    def bind_tools(self, tools: Sequence[Any], **kwargs: Any) -> Any:
        self._bound = True
        return self

    def with_structured_output(self, schema: Any, **kwargs: Any) -> Any:
        self._structured = True
        return self


class StreamingChatModel(ScriptedChatModel):
    """A scripted model that streams two chunks."""

    def _stream(
        self,
        messages: Any,
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> Any:
        self._calls.append(messages)
        yield ChatGenerationChunk(message=AIMessageChunk(content="ab"))
        yield ChatGenerationChunk(message=AIMessageChunk(content="cd"))

    async def _astream(
        self,
        messages: Any,
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> AsyncIterator[ChatGenerationChunk]:
        self._calls.append(messages)
        yield ChatGenerationChunk(message=AIMessageChunk(content="ab"))
        yield ChatGenerationChunk(message=AIMessageChunk(content="cd"))


class UsageStreamingChatModel(StreamingChatModel):
    """A stream whose final chunk carries provider usage metadata."""

    async def _astream(
        self,
        messages: Any,
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> AsyncIterator[ChatGenerationChunk]:
        self._calls.append(messages)
        yield ChatGenerationChunk(message=AIMessageChunk(content="ab"))
        yield ChatGenerationChunk(
            message=AIMessageChunk(
                content="",
                usage_metadata={"input_tokens": 5, "output_tokens": 2, "total_tokens": 7},
            )
        )


class FailingChatModel(ScriptedChatModel):
    """A provider that fails after consuming the request."""

    async def _agenerate(
        self,
        messages: Any,
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        self._calls.append(messages)
        raise RuntimeError("provider exploded")


class FixedClock:
    """The run session's Clock shape, not a callable."""

    def now(self) -> datetime:
        return NOW


def _models(
    *,
    primary_limits: Mapping[str, int] | None = None,
    fallback_limits: Mapping[str, int] | None = None,
) -> dict[str, QuotaModelConfig]:
    return {
        "primary/model": QuotaModelConfig(
            role="complex",
            limits=dict(primary_limits or {"5h": 100, "week": 1_000, "month": 10_000}),
        ),
        "fallback/model": QuotaModelConfig(
            role="bulk",
            limits=dict(fallback_limits or {"5h": 10_000, "week": 100_000, "month": 1_000_000}),
        ),
    }


def _ledger(
    store: FakeUsageStore,
    *,
    models: Mapping[str, QuotaModelConfig] | None = None,
    on_exhausted: str = "fallback",
) -> QuotaLedger:
    return QuotaLedger(
        store,  # type: ignore[arg-type]
        models=models or _models(),
        on_exhausted=on_exhausted,  # type: ignore[arg-type]
        clock=lambda: NOW,
    )


async def _seed(
    ledger: QuotaLedger,
    *,
    model: str = "primary/model",
    prompt_tokens: int,
    completion_tokens: int = 0,
    run_id: str = "run-1",
    at: datetime = NOW,
) -> None:
    await ledger.record(
        run_id=run_id,
        agent="implementer-agent",
        role="implementer",
        model=model,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        at=at,
    )


# ── Window keys and aggregation ───────────────────────────────────────────


def test_window_keys_are_utc_and_use_the_declared_horizons() -> None:
    keys = window_keys(NOW)

    assert keys["5h"] == "5h:2026-12-10T14"
    assert keys["week"] == "week:2026-W50"
    assert keys["month"] == "month:2026-12"


def test_the_five_hour_window_is_rolling_over_five_hourly_buckets() -> None:
    keys = active_window_keys(NOW, "5h")

    assert keys == {
        "5h:2026-12-10T14",
        "5h:2026-12-10T13",
        "5h:2026-12-10T12",
        "5h:2026-12-10T11",
        "5h:2026-12-10T10",
    }
    assert active_window_keys(NOW, "week") == {"week:2026-W50"}
    assert active_window_keys(NOW, "month") == {"month:2026-12"}


def test_window_keys_reject_an_unknown_horizon() -> None:
    with pytest.raises(QuotaError, match="unknown quota window"):
        window_keys(NOW, ("day",))  # type: ignore[arg-type]


def test_active_window_keys_reject_an_unknown_horizon() -> None:
    with pytest.raises(QuotaError, match="unknown quota window"):
        active_window_keys(NOW, "day")  # type: ignore[arg-type]


def test_the_iso_week_keeps_the_iso_year_at_the_boundary() -> None:
    # 2026 starts on a Thursday, so 2027-01-01 belongs to ISO 2026-W53.
    moment = datetime(2027, 1, 1, 12, tzinfo=UTC)

    assert window_keys(moment)["week"] == "week:2026-W53"


async def test_the_five_hour_boundary_includes_the_oldest_active_hour_and_excludes_five_hours_ago() -> None:
    store = FakeUsageStore()
    ledger = _ledger(store)
    await _seed(ledger, prompt_tokens=10, at=NOW - timedelta(hours=5))
    await _seed(ledger, prompt_tokens=20, at=NOW - timedelta(hours=4))

    usage = await ledger.usage(at=NOW)
    five_hour = next(state for state in usage if state.kind == "5h")

    assert five_hour.prompt_tokens == 20


async def test_record_writes_one_row_per_window_and_keeps_tokens_separate() -> None:
    store = FakeUsageStore()
    ledger = _ledger(store)

    rows = await ledger.record(
        run_id="run-1",
        agent="implementer-agent",
        role="implementer",
        model="primary/model",
        prompt_tokens=120,
        completion_tokens=30,
        at=NOW,
    )

    assert len(rows) == 3
    assert {row.window_key.split(":", 1)[0] for row in rows} == {"5h", "week", "month"}
    assert all(row.prompt_tokens == 120 for row in rows)
    assert all(row.completion_tokens == 30 for row in rows)
    assert len({row.id for row in rows}) == 3
    usage = await ledger.usage(at=NOW)
    assert {(state.kind, state.used_tokens, state.calls) for state in usage} == {
        ("5h", 150, 1),
        ("week", 150, 1),
        ("month", 150, 1),
    }


async def test_usage_sums_roles_for_the_same_model() -> None:
    store = FakeUsageStore()
    ledger = _ledger(store)
    await ledger.record(
        run_id="run-1",
        agent="planner-agent",
        role="planner",
        model="primary/model",
        prompt_tokens=10,
        completion_tokens=5,
        at=NOW,
    )
    await ledger.record(
        run_id="run-1",
        agent="implementer-agent",
        role="implementer",
        model="primary/model",
        prompt_tokens=20,
        completion_tokens=5,
        at=NOW,
    )

    usage = await ledger.usage(at=NOW)
    five_hour = next(state for state in usage if state.kind == "5h")

    assert five_hour.prompt_tokens == 30
    assert five_hour.completion_tokens == 10
    assert five_hour.calls == 2


async def test_usage_excludes_rows_outside_the_rolling_five_hour_window() -> None:
    store = FakeUsageStore()
    ledger = _ledger(store)
    await _seed(ledger, prompt_tokens=40, at=NOW - timedelta(hours=6))

    usage = await ledger.usage(at=NOW)
    five_hour = next(state for state in usage if state.kind == "5h")
    month = next(state for state in usage if state.kind == "month")

    assert five_hour.used_tokens == 0
    assert month.used_tokens == 40


async def test_the_ledger_accepts_the_run_session_clock_protocol() -> None:
    store = FakeUsageStore()
    ledger = QuotaLedger(
        store,  # type: ignore[arg-type]
        models=_models(),
        clock=FixedClock(),
    )

    rows = await ledger.record(
        run_id="run-1",
        agent="implementer-agent",
        role="implementer",
        model="primary/model",
        prompt_tokens=1,
        completion_tokens=0,
    )

    assert rows[0].window_key == "5h:2026-12-10T14"


async def test_missing_usage_metadata_is_marked_estimated() -> None:
    store = FakeUsageStore()
    ledger = _ledger(store)

    await ledger.record(
        run_id="run-1",
        agent="implementer-agent",
        role="implementer",
        model="primary/model",
        prompt_tokens=40,
        completion_tokens=8,
        estimated=True,
        at=NOW,
    )

    usage = await ledger.usage(at=NOW)
    assert all(state.estimated for state in usage)
    assert all(state.estimated_calls == 1 for state in usage)


async def test_snapshot_counts_each_call_once_across_windows() -> None:
    store = FakeUsageStore()
    ledger = _ledger(store)
    await _seed(ledger, prompt_tokens=100, completion_tokens=20)
    await _seed(ledger, prompt_tokens=50, completion_tokens=10)

    snapshot = await ledger.snapshot("run-1", at=NOW)

    assert snapshot.calls == 2
    assert snapshot.prompt_tokens == 150
    assert snapshot.completion_tokens == 30
    assert snapshot.exhausted is False


# ── Selection and downgrade ───────────────────────────────────────────────


async def test_a_five_hour_exhaustion_selects_the_fallback_and_records_it() -> None:
    store = FakeUsageStore()
    ledger = _ledger(store)
    await _seed(ledger, prompt_tokens=60, completion_tokens=50)

    selection = await ledger.select(
        run_id="run-1",
        role="implementer",
        primary="primary/model",
        fallback="fallback/model",
        at=NOW,
    )

    assert selection.model == "fallback/model"
    assert selection.downgraded is True
    assert selection.exhausted is False
    assert selection.exhausted_windows == ("5h:2026-12-10T14",)
    assert len(store.decisions) == 1
    decision = store.decisions[0]
    assert decision.point == "quota_downgrade"
    assert decision.outcome == "primary/model->fallback/model"
    assert decision.model == "fallback/model"
    assert decision.fallback is True


async def test_a_month_ceiling_is_respected_while_the_five_hour_window_is_open() -> None:
    store = FakeUsageStore()
    ledger = _ledger(
        store,
        models=_models(
            primary_limits={"5h": 10_000, "week": 10_000, "month": 100},
        ),
    )
    await _seed(ledger, prompt_tokens=60, completion_tokens=50)

    selection = await ledger.select(
        run_id="run-1",
        role="implementer",
        primary="primary/model",
        fallback="fallback/model",
        at=NOW,
    )

    assert selection.downgraded is True
    assert selection.exhausted_windows == ("month:2026-12",)
    assert "month:2026-12" in (selection.reason or "")


async def test_stop_policy_reports_exhaustion_instead_of_downgrading() -> None:
    store = FakeUsageStore()
    ledger = _ledger(store, on_exhausted="stop")
    await _seed(ledger, prompt_tokens=110)

    selection = await ledger.select(
        run_id="run-1",
        role="implementer",
        primary="primary/model",
        fallback="fallback/model",
        at=NOW,
    )

    assert selection.exhausted is True
    assert selection.downgraded is False
    assert selection.model == "primary/model"
    assert store.decisions == []


async def test_a_downgrade_is_recorded_once_per_selection_change() -> None:
    store = FakeUsageStore()
    ledger = _ledger(store)
    await _seed(ledger, prompt_tokens=110)

    first = await ledger.select(
        run_id="run-1", role="implementer", primary="primary/model", fallback="fallback/model", at=NOW
    )
    second = await ledger.select(
        run_id="run-1", role="implementer", primary="primary/model", fallback="fallback/model", at=NOW
    )

    assert first.downgraded is True
    assert second.downgraded is True
    assert len(store.decisions) == 1


async def test_a_fallback_that_is_also_exhausted_leaves_no_usable_model() -> None:
    store = FakeUsageStore()
    ledger = _ledger(
        store,
        models=_models(
            primary_limits={"5h": 100, "week": 10_000, "month": 10_000},
            fallback_limits={"5h": 100, "week": 10_000, "month": 10_000},
        ),
    )
    await _seed(ledger, prompt_tokens=110)
    await _seed(ledger, model="fallback/model", prompt_tokens=110)

    selection = await ledger.select(
        run_id="run-1",
        role="implementer",
        primary="primary/model",
        fallback="fallback/model",
        at=NOW,
    )

    assert selection.exhausted is True
    assert selection.model == "fallback/model"
    assert len(selection.exhausted_windows) == 2


async def test_snapshot_with_routes_uses_the_fallback_and_does_not_write_a_decision() -> None:
    store = FakeUsageStore()
    ledger = _ledger(store)
    await _seed(ledger, prompt_tokens=110)
    route = QuotaRoute(role="implementer", primary="primary/model", fallback="fallback/model")

    snapshot = await ledger.snapshot("run-1", routes=(route,), at=NOW)

    assert snapshot.calls == 1
    assert snapshot.exhausted is False
    assert store.decisions == []


async def test_snapshot_with_routes_reports_exhaustion_when_the_fallback_is_also_exhausted() -> None:
    store = FakeUsageStore()
    ledger = _ledger(
        store,
        models=_models(
            primary_limits={"5h": 100, "week": 10_000, "month": 10_000},
            fallback_limits={"5h": 100, "week": 10_000, "month": 10_000},
        ),
    )
    await _seed(ledger, prompt_tokens=110)
    await _seed(ledger, model="fallback/model", prompt_tokens=110)
    route = QuotaRoute(role="implementer", primary="primary/model", fallback="fallback/model")

    snapshot = await ledger.snapshot("run-1", routes=(route,), at=NOW)

    assert snapshot.exhausted is True


async def test_for_run_binds_the_routes_for_the_session_budget_port() -> None:
    store = FakeUsageStore()
    ledger = _ledger(store)
    await _seed(ledger, prompt_tokens=10)
    counter = ledger.for_run(
        "run-1",
        routes=(QuotaRoute(role="implementer", primary="primary/model", fallback="fallback/model"),),
    )

    snapshot = await counter.snapshot()

    assert snapshot.calls == 1
    assert snapshot.exhausted is False


async def test_an_unknown_model_is_rejected() -> None:
    store = FakeUsageStore()
    ledger = _ledger(store)

    with pytest.raises(QuotaError, match="not declared"):
        await ledger.select(run_id="run-1", role="implementer", primary="other/model", at=NOW)


# ── The per-task call ceiling ─────────────────────────────────────────────


def test_the_call_counter_exposes_used_and_remaining_and_raises_at_the_ceiling() -> None:
    counter = TaskCallCounter(limit=2)

    counter.check()
    counter.record()
    counter.check()
    counter.record()

    assert counter.used == 2
    assert counter.remaining == 0
    with pytest.raises(CallCeilingReached) as raised:
        counter.check()
    assert raised.value.code == "call_ceiling_reached"
    assert "2/2" in str(raised.value)


def test_the_call_counter_rejects_a_non_positive_limit() -> None:
    with pytest.raises(QuotaError, match="positive"):
        TaskCallCounter(limit=0)


# ── The counting delegate ─────────────────────────────────────────────────


def _counting(
    store: FakeUsageStore,
    *,
    response: AIMessage | None = None,
    counter: TaskCallCounter | None = None,
    ledger: QuotaLedger | None = None,
    fallback_response: AIMessage | None = None,
) -> tuple[CountingChatModel, ScriptedChatModel, ScriptedChatModel | None, TaskCallCounter]:
    delegate = ScriptedChatModel(response or AIMessage(content="done"))
    fallback = ScriptedChatModel(fallback_response) if fallback_response is not None else None
    counter = counter or TaskCallCounter(limit=10)
    model = CountingChatModel(
        delegate=delegate,
        ledger=ledger or _ledger(store),
        run_id="run-1",
        agent="implementer-agent",
        role="implementer",
        primary_model="primary/model",
        counter=counter,
        fallback_delegate=fallback,
        fallback_model="fallback/model" if fallback is not None else None,
    )
    return model, delegate, fallback, counter


async def test_the_counting_delegate_records_usage_and_counts_the_call() -> None:
    store = FakeUsageStore()
    response = AIMessage(
        content="done",
        usage_metadata={"input_tokens": 12, "output_tokens": 5, "total_tokens": 17},
    )
    model, delegate, _, counter = _counting(store, response=response)

    result = await model.ainvoke([HumanMessage(content="hello")])

    assert result is response
    assert delegate.calls
    assert counter.used == 1
    assert model.calls == 1
    assert len(store.rows) == 3
    assert {row.model for row in store.rows} == {"primary/model"}
    assert all(row.prompt_tokens == 12 for row in store.rows)
    assert all(row.completion_tokens == 5 for row in store.rows)
    assert all(row.estimated is False for row in store.rows)


async def test_the_counting_delegate_estimates_when_usage_is_absent() -> None:
    store = FakeUsageStore()
    model, _, _, _ = _counting(store, response=AIMessage(content="a" * 40))

    await model.ainvoke([HumanMessage(content="b" * 40)])

    assert all(row.estimated is True for row in store.rows)
    assert all(row.prompt_tokens == 10 for row in store.rows)
    assert all(row.completion_tokens == 10 for row in store.rows)


async def test_the_counting_delegate_reads_response_metadata_token_usage() -> None:
    store = FakeUsageStore()
    response = AIMessage(
        content="done",
        response_metadata={"token_usage": {"prompt_tokens": 7, "completion_tokens": 3}},
    )
    model, _, _, _ = _counting(store, response=response)

    await model.ainvoke([HumanMessage(content="hello")])

    assert store.rows[0].prompt_tokens == 7
    assert store.rows[0].completion_tokens == 3
    assert store.rows[0].estimated is False


async def test_tool_call_arguments_are_estimated_as_completion_text() -> None:
    message = AIMessage(
        content="",
        tool_calls=[{"name": "edit", "args": {"patch": "x" * 400}, "id": "call_1"}],
        usage_metadata={"input_tokens": 10, "output_tokens": 0, "total_tokens": 10},
    )

    usage = extract_usage(message, [HumanMessage(content="do it")])

    assert usage.prompt_tokens == 10
    assert usage.completion_tokens >= 90
    assert usage.estimated is True


async def test_the_counting_delegate_records_tool_call_tokens_when_usage_omits_them() -> None:
    store = FakeUsageStore()
    response = AIMessage(
        content="",
        tool_calls=[{"name": "edit", "args": {"patch": "x" * 400}, "id": "call_1"}],
        usage_metadata={"input_tokens": 10, "output_tokens": 0, "total_tokens": 10},
    )
    model, _, _, _ = _counting(store, response=response)

    await model.ainvoke([HumanMessage(content="do it")])

    assert store.rows[0].completion_tokens > 0
    assert store.rows[0].estimated is True


def test_anthropic_style_tool_use_blocks_are_not_counted_twice() -> None:
    content = [{"type": "tool_use", "id": "call_1", "name": "edit", "input": {"patch": "x" * 400}}]
    with_blocks = AIMessage(content=content)
    with_both = AIMessage(
        content=content,
        tool_calls=[{"name": "edit", "args": {"patch": "x" * 400}, "id": "call_1"}],
    )

    assert extract_usage(with_both, []).completion_tokens == extract_usage(with_blocks, []).completion_tokens


def test_streamed_tool_call_chunks_are_estimated_as_completion_text() -> None:
    chunk = AIMessageChunk(
        content="",
        tool_call_chunks=[
            {
                "name": "edit",
                "args": '{"patch":"' + "x" * 400 + '"}',
                "id": "call_1",
                "index": 0,
            }
        ],
    )

    usage = extract_usage(chunk, [HumanMessage(content="do it")])

    assert usage.completion_tokens > 0
    assert usage.estimated is True


async def test_a_provider_failure_still_consumes_the_call_ceiling() -> None:
    store = FakeUsageStore()
    counter = TaskCallCounter(limit=2)
    model = CountingChatModel(
        delegate=FailingChatModel(AIMessage(content="unused")),
        ledger=_ledger(store),
        run_id="run-1",
        agent="implementer-agent",
        role="implementer",
        primary_model="primary/model",
        counter=counter,
    )

    with pytest.raises(RuntimeError, match="provider exploded"):
        await model.ainvoke([HumanMessage(content="hello")])

    assert counter.used == 1
    assert store.rows == []


async def test_a_stream_at_the_ceiling_raises_the_call_ceiling_before_quota_selection() -> None:
    store = FakeUsageStore()
    ledger = _ledger(store, on_exhausted="stop")
    await _seed(ledger, prompt_tokens=110)
    counter = TaskCallCounter(limit=1)
    counter.used = 1
    model = CountingChatModel(
        delegate=StreamingChatModel(AIMessage(content="unused")),
        ledger=ledger,
        run_id="run-1",
        agent="implementer-agent",
        role="implementer",
        primary_model="primary/model",
        counter=counter,
    )

    with pytest.raises(CallCeilingReached):
        list(model.stream([HumanMessage(content="hello")]))

    assert store.decisions == []


async def test_a_streamed_usage_chunk_wins_over_the_estimate() -> None:
    store = FakeUsageStore()
    delegate = UsageStreamingChatModel(AIMessage(content="unused"))
    counter = TaskCallCounter(limit=10)
    model = CountingChatModel(
        delegate=delegate,
        ledger=_ledger(store),
        run_id="run-1",
        agent="implementer-agent",
        role="implementer",
        primary_model="primary/model",
        counter=counter,
    )

    async for _ in model.astream([HumanMessage(content="hello")]):
        pass

    assert counter.used == 1
    assert store.rows[0].prompt_tokens == 5
    assert store.rows[0].completion_tokens == 2
    assert store.rows[0].estimated is False


def test_a_sync_stream_records_one_call() -> None:
    store = FakeUsageStore()
    delegate = StreamingChatModel(AIMessage(content="unused"))
    counter = TaskCallCounter(limit=10)
    model = CountingChatModel(
        delegate=delegate,
        ledger=_ledger(store),
        run_id="run-1",
        agent="implementer-agent",
        role="implementer",
        primary_model="primary/model",
        counter=counter,
    )

    chunks = list(model.stream([HumanMessage(content="hello")]))

    assert len(chunks) >= 2
    assert counter.used == 1
    assert len(store.rows) == 3


async def test_the_counting_delegate_raises_the_ceiling_before_the_next_call() -> None:
    store = FakeUsageStore()
    counter = TaskCallCounter(limit=1)
    model, delegate, _, _ = _counting(store, counter=counter)

    await model.ainvoke([HumanMessage(content="first")])
    with pytest.raises(CallCeilingReached):
        await model.ainvoke([HumanMessage(content="second")])

    assert len(delegate.calls) == 1
    assert counter.used == 1


async def test_the_counting_delegate_uses_the_fallback_after_exhaustion() -> None:
    store = FakeUsageStore()
    ledger = _ledger(store)
    await _seed(ledger, prompt_tokens=110)
    model, delegate, fallback, counter = _counting(
        store,
        ledger=ledger,
        response=AIMessage(content="primary"),
        fallback_response=AIMessage(content="fallback"),
    )

    result = await model.ainvoke([HumanMessage(content="hello")])

    assert result.content == "fallback"
    assert delegate.calls == []
    assert fallback is not None and fallback.calls
    assert counter.used == 1
    assert {row.model for row in store.rows[-3:]} == {"fallback/model"}
    assert store.decisions[0].point == "quota_downgrade"


async def test_the_counting_delegate_pauses_when_no_model_has_budget() -> None:
    store = FakeUsageStore()
    ledger = _ledger(store, on_exhausted="stop")
    await _seed(ledger, prompt_tokens=110)
    model, delegate, _, counter = _counting(store, ledger=ledger)

    with pytest.raises(QuotaExhausted) as raised:
        await model.ainvoke([HumanMessage(content="hello")])

    assert raised.value.code == "quota_exhausted"
    assert raised.value.windows == ("5h:2026-12-10T14",)
    assert delegate.calls == []
    assert counter.used == 0
    assert len(store.rows) == 3  # only the seeded usage rows


async def test_the_counting_delegate_pauses_when_the_fallback_is_also_exhausted() -> None:
    store = FakeUsageStore()
    ledger = _ledger(
        store,
        models=_models(
            primary_limits={"5h": 100, "week": 10_000, "month": 10_000},
            fallback_limits={"5h": 100, "week": 10_000, "month": 10_000},
        ),
    )
    await _seed(ledger, prompt_tokens=110)
    await _seed(ledger, model="fallback/model", prompt_tokens=110)
    model, delegate, fallback, counter = _counting(
        store,
        ledger=ledger,
        response=AIMessage(content="primary"),
        fallback_response=AIMessage(content="fallback"),
    )

    with pytest.raises(QuotaExhausted) as raised:
        await model.ainvoke([HumanMessage(content="hello")])

    assert len(raised.value.windows) == 2
    assert delegate.calls == []
    assert fallback is not None and fallback.calls == []
    assert counter.used == 0


async def test_the_counting_delegate_binds_tools_through_the_instrumented_path() -> None:
    store = FakeUsageStore()
    model, delegate, _, counter = _counting(store)

    bound = model.bind_tools([])
    await bound.ainvoke([HumanMessage(content="hello")])

    assert delegate._bound is True
    assert counter.used == 1
    assert len(store.rows) == 3


async def test_the_counting_delegate_binds_structured_output_through_the_instrumented_path() -> None:
    store = FakeUsageStore()
    model, delegate, _, counter = _counting(store)

    structured = model.with_structured_output(dict)
    await structured.ainvoke([HumanMessage(content="hello")])

    assert delegate._structured is True
    assert counter.used == 1


async def test_the_counting_delegate_records_one_call_for_a_stream() -> None:
    store = FakeUsageStore()
    delegate = StreamingChatModel(AIMessage(content="abcd"))
    counter = TaskCallCounter(limit=10)
    model = CountingChatModel(
        delegate=delegate,
        ledger=_ledger(store),
        run_id="run-1",
        agent="implementer-agent",
        role="implementer",
        primary_model="primary/model",
        counter=counter,
    )

    chunks = [chunk async for chunk in model.astream([HumanMessage(content="hello")])]

    assert len(chunks) >= 2
    assert "".join(str(chunk.content) for chunk in chunks) == "abcd"
    assert counter.used == 1
    assert len(store.rows) == 3
    assert store.rows[0].completion_tokens == 1


def test_sync_invoke_records_usage_outside_a_running_loop() -> None:
    store = FakeUsageStore()
    model, _, _, counter = _counting(store)

    result = model.invoke([HumanMessage(content="hello")])

    assert result.content == "done"
    assert counter.used == 1
    assert len(store.rows) == 3


async def test_sync_invoke_inside_a_running_loop_is_refused() -> None:
    store = FakeUsageStore()
    model, _, _, _ = _counting(store)

    with pytest.raises(CountingModelError, match="running event loop"):
        model.invoke([HumanMessage(content="hello")])


def test_estimate_tokens_rounds_a_non_empty_text_up() -> None:
    assert estimate_tokens("") == 0
    assert estimate_tokens("abc") == 1
    assert estimate_tokens("abcd") == 1
    assert estimate_tokens("abcde") == 2


def test_extract_usage_prefers_metadata_and_estimates_only_the_missing_side() -> None:
    response = AIMessage(
        content="a" * 40,
        usage_metadata={"input_tokens": 12, "output_tokens": 0, "total_tokens": 12},
    )

    usage = extract_usage(response, [HumanMessage(content="b" * 40)])

    assert usage.prompt_tokens == 12
    assert usage.completion_tokens == 10
    assert usage.estimated is True


# ── Load-time policy ──────────────────────────────────────────────────────


def _config(*, limits: Mapping[str, int] | None = None) -> CodingConfig:
    return CodingConfig.model_validate(
        {
            "roles": {
                "planner": {"agent": "planner-agent"},
                "implementer": {"agent": "implementer-agent"},
                "verifier": {"agent": "verifier-agent"},
            },
            "quota": {
                "windows": ["5h", "week", "month"],
                "models": {
                    "primary/model": {
                        "role": "complex",
                        "limits": dict(limits or {"5h": 100, "week": 1_000, "month": 10_000}),
                    },
                    "fallback/model": {
                        "role": "bulk",
                        "limits": {"5h": 10_000, "week": 100_000, "month": 1_000_000},
                    },
                },
            },
        }
    )


def _roles(
    *,
    planner: tuple[str, str | None] = ("primary/model", None),
    implementer: tuple[str, str | None] = ("primary/model", "fallback/model"),
    verifier: tuple[str, str | None] = ("primary/model", None),
) -> dict[str, tuple[str, str | None]]:
    return {"planner": planner, "implementer": implementer, "verifier": verifier}


def test_the_policy_resolves_the_three_roles() -> None:
    policy = validate_quota_policy(_config(), _roles())

    assert set(policy.routes) == {"planner", "implementer", "verifier"}
    assert policy.routes["implementer"].primary == "primary/model"
    assert policy.routes["implementer"].fallback == "fallback/model"
    assert policy.windows == ("5h", "week", "month")


def test_the_policy_rejects_a_model_missing_from_the_matrix_and_names_role_and_model() -> None:
    with pytest.raises(QuotaPolicyError) as raised:
        validate_quota_policy(_config(), _roles(implementer=("other/model", None)))

    message = str(raised.value)
    assert "other/model" in message
    assert "implementer" in message


def test_the_policy_rejects_a_fallback_missing_from_the_matrix() -> None:
    with pytest.raises(QuotaPolicyError, match="fallback_model 'other/model'"):
        validate_quota_policy(_config(), _roles(implementer=("primary/model", "other/model")))


def test_the_policy_rejects_a_fallback_that_collapses_onto_the_primary() -> None:
    with pytest.raises(QuotaPolicyError, match="same model"):
        validate_quota_policy(
            _config(),
            _roles(implementer=("primary/model", "primary/model")),
        )


def test_the_policy_rejects_a_non_positive_limit() -> None:
    config = _config().model_copy(
        update={
            "quota": QuotaConfig.model_construct(
                windows=["5h"],
                models={
                    "primary/model": QuotaModelConfig.model_construct(role="complex", limits={"5h": 0}),
                    "fallback/model": QuotaModelConfig.model_construct(role="bulk", limits={"5h": 10}),
                },
                on_exhausted="fallback",
            )
        }
    )

    with pytest.raises(QuotaPolicyError, match="must be positive"):
        validate_quota_policy(config, _roles())


def test_the_policy_warns_when_a_high_frequency_role_uses_a_scarce_tier() -> None:
    config = CodingConfig.model_validate(
        {
            "roles": {
                "planner": {"agent": "planner-agent"},
                "implementer": {"agent": "implementer-agent"},
                "verifier": {"agent": "verifier-agent"},
            },
            "quota": {
                "windows": ["5h"],
                "models": {
                    "review/model": {
                        "role": "review",
                        "limits": {"5h": 100},
                    }
                },
            },
        }
    )

    policy = validate_quota_policy(
        config,
        {
            "planner": ("review/model", None),
            "implementer": ("review/model", None),
            "verifier": ("review/model", None),
        },
    )

    assert len(policy.warnings) == 2
    assert "coding.roles.planner" in policy.warnings[0]
    assert "coding.roles.implementer" in policy.warnings[1]


def test_the_policy_does_not_warn_for_a_bulk_implementer() -> None:
    policy = validate_quota_policy(_config(), _roles())

    assert policy.warnings == ()


def test_the_policy_rejects_a_missing_role() -> None:
    roles = _roles()
    del roles["verifier"]

    with pytest.raises(QuotaPolicyError, match="verifier"):
        validate_quota_policy(_config(), roles)


def test_normalise_model_strips_the_provider_alias() -> None:
    assert normalise_model("OpenAI/GPT-4o") == "gpt-4o"
    assert normalise_model("gpt-4o") == "gpt-4o"
    assert normalise_model("anthropic/claude-3") == "claude-3"
    assert normalise_model("vertex_ai/gemini-2.5") == "gemini-2.5"
    assert normalise_model("together_ai/qwen3.7") == "qwen3.7"


def test_assert_independent_rejects_aliases_of_the_same_model() -> None:
    with pytest.raises(QuotaPolicyError, match="must differ"):
        assert_independent("openai/gpt-4o", "gpt-4o")


def test_assert_independent_accepts_different_models() -> None:
    assert_independent("openai/gpt-4o", "anthropic/claude-3")


def test_the_policy_builds_a_ledger() -> None:
    store = FakeUsageStore()
    policy = validate_quota_policy(_config(), _roles())

    ledger = policy.ledger(store, clock=lambda: NOW)  # type: ignore[arg-type]

    assert isinstance(ledger, QuotaLedger)
    assert ledger.windows == ("5h", "week", "month")
    assert ledger.supports("primary/model")


def test_the_model_selection_is_a_value_object() -> None:
    selection = ModelSelection(
        model="fallback/model",
        primary="primary/model",
        fallback="fallback/model",
        downgraded=True,
        exhausted=False,
    )

    assert selection.downgraded is True
    assert selection.exhausted_windows == ()
