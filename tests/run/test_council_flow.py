"""Orchestrator council flow with the real pipeline runtime and fake models."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from langchain_core.messages import AIMessage
from orchid_ai import OrchidDecisionAnswer, OrchidDecisionError, OrchidDecisionResult

from orchid_coding.config.schema import (
    DEFAULT_QUOTA_WINDOWS,
    CouncilConfig,
    LimitsConfig,
    QuotaModelConfig,
)
from orchid_coding.council.agents import CouncilRole, CouncilRoles
from orchid_coding.council.pipeline import (
    COUNCIL_PROPOSE_STEP,
    compile_council_pipeline,
)
from orchid_coding.quota import QuotaLedger
from orchid_coding.run.events import (
    COUNCIL_DECISION,
    COUNCIL_FALLBACK,
    COUNCIL_PROPOSAL,
    COUNCIL_STARTED,
)
from orchid_coding.run.orchestrator import CodingOrchestrator
from tests.run.test_orchestrator import (
    IMPLEMENTER_MODEL,
    RUN_ID,
    FakeApplier,
    FakeApplierFactory,
    FakeClock,
    FakeModelFactory,
    FakePauseManager,
    FakeSandbox,
    FakeStore,
    _context,
    _fail,
    _implementer_json,
    _ok,
    _real_assembler,
    _roles,
    _task,
)

COUNCIL_A = "council-a"
COUNCIL_B = "council-b"
COUNCIL_JUDGE = "council-judge"


def proposal_json(text: str, *, symbol: str = "build") -> str:
    return json.dumps(
        {
            "edits": [
                {
                    "anchor": {
                        "file": "src/app.py",
                        "symbol": symbol,
                        "kind": "function",
                        "occurrence": 0,
                        "content_hash": "",
                    },
                    "op": "replace",
                    "new_text": text,
                    "rationale": "proposal",
                }
            ]
        }
    )


def judge_json(label: str = "proposal_1", confidence: float = 0.9, rationale: str = "best") -> str:
    return json.dumps({"label": label, "confidence": confidence, "rationale": rationale})


def council_config(**overrides: Any) -> CouncilConfig:
    values: dict[str, Any] = {
        "enabled": True,
        "pipeline": "council",
        "proposers": ["council_a", "council_b"],
        "judge": "council_judge",
        "invocation": "always",
        "on_failure": "single_implementer",
        "max_concurrency": 2,
        "timeout_seconds": 5.0,
        "max_calls": 6,
        "max_tokens_per_task": 80_000,
    }
    values.update(overrides)
    return CouncilConfig.model_validate(values)


def council_roles() -> CouncilRoles:
    return CouncilRoles(
        proposers=(
            CouncilRole(name="proposer_0", agent="council_a", model=COUNCIL_A, prompt="Propose A."),
            CouncilRole(name="proposer_1", agent="council_b", model=COUNCIL_B, prompt="Propose B."),
        ),
        judge=CouncilRole(name="judge", agent="council_judge", model=COUNCIL_JUDGE, prompt="Judge proposals."),
    )


def council_document() -> dict[str, Any]:
    return {
        "pipelines": {
            "definitions": {
                "council": {
                    "jobs": {
                        "propose_one": {"kind": "deterministic", "uses": COUNCIL_PROPOSE_STEP},
                        "propose": {
                            "kind": "map",
                            "over": "input.proposers",
                            "as": "proposer",
                            "job": "propose_one",
                            "concurrency": 2,
                        },
                        "judge": {
                            "kind": "decision",
                            "decision_model": "council_judge",
                            "question": "Which proposal is best?",
                            "labels": ["proposal_0", "proposal_1", "no_valid"],
                            "fallback": "no_valid",
                            "context_from": "jobs.propose.output",
                            "depends_on": ["propose"],
                        },
                    }
                }
            }
        }
    }


def compiled_council(config: CouncilConfig | None = None) -> Any:
    chosen = config or council_config()
    roles = council_roles()
    return compile_council_pipeline(council_document(), chosen, roles)


class EventRecorder:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    async def emit(self, run_id: str, event_type: str, payload: Mapping[str, Any]) -> None:
        self.events.append({"run_id": run_id, "type": event_type, "payload": dict(payload)})


class RecordingDecisionModel:
    def __init__(
        self,
        *,
        value: bool = True,
        confidence: float = 0.9,
        error: Exception | None = None,
        provider: str = "fake",
        model: str = "fake-model",
        usage: Mapping[str, int] | None = None,
    ) -> None:
        self.value = value
        self.confidence = confidence
        self.error = error
        self.provider = provider
        self.model = model
        self.usage = dict(usage) if usage is not None else {"llm_calls": 1}
        self.calls: list[Any] = []

    async def decide(self, state: Any, questions: Any, *, timeout: float | None = None) -> OrchidDecisionResult:
        self.calls.append((state, questions, timeout))
        if self.error is not None:
            raise self.error
        question = questions[0]
        return OrchidDecisionResult(
            answers={
                question.name: OrchidDecisionAnswer(
                    name=question.name,
                    kind="boolean",
                    value=self.value,
                    confidence=self.confidence,
                )
            },
            provider=self.provider,
            model=self.model,
            latency_ms=1.0,
            usage=dict(self.usage),
        )


class FailIfCalledDecisionModel:
    async def decide(self, state: Any, questions: Any, *, timeout: float | None = None) -> Any:
        del state, questions, timeout
        raise AssertionError("decision model must not be called")


def decision_agents_config(model_name: str = "decision_provider") -> Any:
    def resolve(point: str) -> Any:
        if point != "council_invocation":
            return None
        return SimpleNamespace(
            enabled=True,
            model=model_name,
            confidence_threshold=0.75,
            timeout_seconds=None,
            options={},
        )

    return SimpleNamespace(decisions=SimpleNamespace(resolve=resolve))


def make_orchestrator(
    store: FakeStore,
    factory: FakeModelFactory,
    sandbox: FakeSandbox,
    *,
    config: CouncilConfig | None = None,
    compiled: Any | None = None,
    limits: LimitsConfig | None = None,
    ledger: QuotaLedger | None = None,
    pause_manager: FakePauseManager | None = None,
    applier: FakeApplier | None = None,
    recorder: Any | None = None,
    decision_models: Mapping[str, Any] | None = None,
    agents_config: Any | None = None,
) -> tuple[CodingOrchestrator, FakeApplier]:
    chosen_config = config or council_config()
    applier_obj = applier or FakeApplier()
    orchestrator = CodingOrchestrator(
        roles=_roles(),
        model_factory=factory,
        store=store,
        sandbox=sandbox,
        applier_factory=FakeApplierFactory(applier_obj),
        pause_manager=pause_manager,
        ledger=ledger,
        limits=limits or LimitsConfig(),
        clock=FakeClock(),
        assembler_factory=_real_assembler,
        recorder=recorder if recorder is not None else EventRecorder(),
        council_config=chosen_config,
        council_roles=council_roles(),
        council_compiled=compiled or compiled_council(chosen_config),
        decision_models=decision_models,
        decision_agents_config=agents_config,
    )
    return orchestrator, applier_obj


def _scripted(values: Any) -> list[Any]:
    if isinstance(values, list):
        return [AIMessage(content=value) if isinstance(value, str) else value for value in values]
    return [AIMessage(content=values) if isinstance(values, str) else values]


def council_models(
    *,
    proposal_a: str | None = None,
    proposal_b: str | None = None,
    judge: Any = None,
    proposer_a: Any = None,
    proposer_b: Any = None,
    implementer: str | list[Any] | None = None,
) -> FakeModelFactory:
    scripts: dict[str, list[Any]] = {}
    if proposer_a is not None:
        scripts[COUNCIL_A] = _scripted(proposer_a)
    elif proposal_a is not None:
        scripts[COUNCIL_A] = _scripted(proposal_a)
    if proposer_b is not None:
        scripts[COUNCIL_B] = _scripted(proposer_b)
    elif proposal_b is not None:
        scripts[COUNCIL_B] = _scripted(proposal_b)
    if judge is not None:
        scripts[COUNCIL_JUDGE] = _scripted(judge)
    if implementer is not None:
        scripts[IMPLEMENTER_MODEL] = _scripted(implementer)
    return FakeModelFactory(scripts)


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.py").write_text("def build():\n    return 0\n", encoding="utf-8")
    return root


# ── Happy path / selection ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_council_runs_real_pipeline_and_applies_only_selected_proposal(tmp_path: Path) -> None:
    root = _root(tmp_path)
    factory = council_models(
        proposal_a=proposal_json("def build():\n    return 10\n"),
        proposal_b=proposal_json("def build():\n    return 20\n"),
        judge=judge_json("proposal_1", 0.88, "proposal 1 is safer"),
        implementer=_implementer_json(),
    )
    store = FakeStore()
    recorder = EventRecorder()
    orchestrator, applier = make_orchestrator(
        store,
        factory,
        FakeSandbox([_ok()]),
        recorder=recorder,
    )
    outcome = await orchestrator.execute(_task(), _context(root))

    assert outcome.status == "committed"
    assert [edit.new_text for edit in applier.applied] == ["def build():\n    return 20\n"]
    assert len(factory.calls(COUNCIL_A)) == 1
    assert len(factory.calls(COUNCIL_B)) == 1
    assert len(factory.calls(COUNCIL_JUDGE)) == 1
    assert factory.calls(IMPLEMENTER_MODEL) == []
    council = outcome.payload["council"]
    assert council["enabled"] is True
    assert council["selected"] is True
    assert council["outcome"] == "selected"
    assert [item["agent"] for item in council["proposers"]] == ["council_a", "council_b"]
    assert [item["model"] for item in council["proposers"]] == [COUNCIL_A, COUNCIL_B]
    assert council["judge"]["agent"] == "council_judge"
    assert council["judge"]["model"] == COUNCIL_JUDGE
    assert council["judge"]["label"] == "proposal_1"
    assert council["judge"]["rationale"] == "proposal 1 is safer"
    assert council["usage"]["calls"] == 3
    assert council["usage"]["total_tokens"] > 0
    assert council["fallbacks"] == 0
    points = [decision.point for decision in store.decisions]
    assert "council_invocation" in points
    assert points.count("council_proposal") == 2
    assert "council_judge" in points
    assert "council_selection" in points
    event_types = [event["type"] for event in recorder.events]
    assert COUNCIL_STARTED in event_types
    assert event_types.count(COUNCIL_PROPOSAL) == 2
    assert event_types.count(COUNCIL_DECISION) == 1
    proposal_events = [event for event in recorder.events if event["type"] == COUNCIL_PROPOSAL]
    assert {event["payload"]["agent"] for event in proposal_events} == {"council_a", "council_b"}
    assert all("proposal" not in event["payload"] for event in proposal_events)
    decision_event = next(event for event in recorder.events if event["type"] == COUNCIL_DECISION)
    assert decision_event["payload"]["label"] == "proposal_1"
    assert decision_event["payload"]["fallback"] is False


@pytest.mark.asyncio
async def test_council_judge_can_select_proposal_zero(tmp_path: Path) -> None:
    root = _root(tmp_path)
    factory = council_models(
        proposal_a=proposal_json("def build():\n    return 10\n"),
        proposal_b=proposal_json("def build():\n    return 20\n"),
        judge=judge_json("proposal_0", 0.8, "first"),
    )
    orchestrator, applier = make_orchestrator(FakeStore(), factory, FakeSandbox([_ok()]))
    outcome = await orchestrator.execute(_task(), _context(root))
    assert outcome.status == "committed"
    assert [edit.new_text for edit in applier.applied] == ["def build():\n    return 10\n"]


# ── Disabled / not selected ──────────────────────────────────────────


@pytest.mark.asyncio
async def test_disabled_council_keeps_normal_implementer_flow_and_no_council_payload(tmp_path: Path) -> None:
    root = _root(tmp_path)
    factory = FakeModelFactory({IMPLEMENTER_MODEL: [AIMessage(content=_implementer_json())]})
    orchestrator = CodingOrchestrator(
        roles=_roles(),
        model_factory=factory,
        store=FakeStore(),
        sandbox=FakeSandbox([_ok()]),
        applier_factory=FakeApplierFactory(),
        limits=LimitsConfig(),
        clock=FakeClock(),
        assembler_factory=_real_assembler,
    )
    outcome = await orchestrator.execute(_task(), _context(root))
    assert outcome.status == "committed"
    assert len(factory.calls(IMPLEMENTER_MODEL)) == 1
    assert "council" not in outcome.payload
    assert factory.calls(COUNCIL_A) == []
    assert factory.calls(COUNCIL_B) == []
    assert factory.calls(COUNCIL_JUDGE) == []


@pytest.mark.asyncio
async def test_invocation_decision_false_skips_council_with_zero_extra_calls(tmp_path: Path) -> None:
    root = _root(tmp_path)
    factory = council_models(
        proposal_a=proposal_json("def build():\n    return 10\n"),
        proposal_b=proposal_json("def build():\n    return 20\n"),
        judge=judge_json(),
        implementer=_implementer_json(),
    )
    decision_model = RecordingDecisionModel(value=False)
    orchestrator, _applier = make_orchestrator(
        FakeStore(),
        factory,
        FakeSandbox([_ok()]),
        config=council_config(invocation="decision"),
        decision_models={"decision_provider": decision_model},
        agents_config=decision_agents_config(),
    )
    outcome = await orchestrator.execute(_task(), _context(root))
    assert outcome.status == "committed"
    assert len(decision_model.calls) == 1
    assert factory.calls(COUNCIL_A) == []
    assert factory.calls(COUNCIL_B) == []
    assert factory.calls(COUNCIL_JUDGE) == []
    assert len(factory.calls(IMPLEMENTER_MODEL)) == 1
    council = outcome.payload["council"]
    assert council["selected"] is False
    assert council["outcome"] == "not_selected"
    assert council["invocation"]["value"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("decision_model", "expected_outcome"),
    [
        (RecordingDecisionModel(value=True), "selected"),
        (RecordingDecisionModel(value=False), "not_selected"),
        (RecordingDecisionModel(confidence=0.4), "invocation_fallback"),
        (
            RecordingDecisionModel(error=OrchidDecisionError("down", code="provider_unavailable", provider="fake")),
            "invocation_fallback",
        ),
    ],
)
async def test_invocation_decision_stub_answers_low_confidence_and_fail(
    tmp_path: Path, decision_model: Any, expected_outcome: str
) -> None:
    root = _root(tmp_path)
    selected = expected_outcome == "selected"
    factory = council_models(
        proposal_a=proposal_json("def build():\n    return 10\n"),
        proposal_b=proposal_json("def build():\n    return 20\n"),
        judge=judge_json("proposal_0"),
        implementer=_implementer_json(),
    )
    orchestrator, _applier = make_orchestrator(
        FakeStore(),
        factory,
        FakeSandbox([_ok()]),
        config=council_config(invocation="decision", on_failure="single_implementer"),
        decision_models={"decision_provider": decision_model},
        agents_config=decision_agents_config(),
    )
    outcome = await orchestrator.execute(_task(), _context(root))
    assert outcome.status == "committed"
    council = outcome.payload["council"]
    assert council["outcome"] == expected_outcome
    assert council["selected"] is selected
    assert len(decision_model.calls) == 1
    if selected:
        assert len(factory.calls(COUNCIL_A)) == 1
        assert factory.calls(IMPLEMENTER_MODEL) == []
    else:
        assert factory.calls(COUNCIL_A) == []
        assert len(factory.calls(IMPLEMENTER_MODEL)) == 1


@pytest.mark.asyncio
async def test_invocation_risky_selects_security_paths_without_model_call(tmp_path: Path) -> None:
    root = _root(tmp_path)
    factory = council_models(
        proposal_a=proposal_json("def build():\n    return 10\n"),
        proposal_b=proposal_json("def build():\n    return 20\n"),
        judge=judge_json("proposal_0"),
    )
    orchestrator, _applier = make_orchestrator(
        FakeStore(),
        factory,
        FakeSandbox([_ok()]),
        config=council_config(invocation="risky"),
        decision_models={"decision_provider": FailIfCalledDecisionModel()},
        agents_config=decision_agents_config(),
    )
    task = replace(_task(), target_paths=("src/auth/session.py",), constraints=())
    outcome = await orchestrator.execute(task, _context(root))
    assert outcome.status == "committed"
    assert outcome.payload["council"]["selected"] is True
    assert outcome.payload["council"]["invocation"]["rule"] == "risky"
    assert len(factory.calls(COUNCIL_A)) == 1


@pytest.mark.asyncio
async def test_invocation_risky_inconclusive_consults_bound_decision_model(tmp_path: Path) -> None:
    root = _root(tmp_path)
    factory = council_models(
        proposal_a=proposal_json("def build():\n    return 10\n"),
        proposal_b=proposal_json("def build():\n    return 20\n"),
        judge=judge_json("proposal_0"),
    )
    decision_model = RecordingDecisionModel(value=True)
    orchestrator, _applier = make_orchestrator(
        FakeStore(),
        factory,
        FakeSandbox([_ok()]),
        config=council_config(invocation="risky"),
        decision_models={"decision_provider": decision_model},
        agents_config=decision_agents_config(),
    )
    task = replace(_task(), target_paths=("docs/guide.md",), constraints=())
    outcome = await orchestrator.execute(task, _context(root))
    assert outcome.status == "committed"
    assert len(decision_model.calls) == 1
    assert outcome.payload["council"]["selected"] is True
    assert outcome.payload["council"]["invocation"]["source"] == "model"


# ── Fallbacks ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_no_valid_selection_falls_back_to_single_implementer_without_partial_writes(tmp_path: Path) -> None:
    root = _root(tmp_path)
    factory = council_models(
        proposal_a=proposal_json("def build():\n    return 10\n"),
        proposal_b=proposal_json("def build():\n    return 20\n"),
        judge=judge_json("no_valid", 0.9, "neither valid"),
        implementer=_implementer_json(new_text="def build():\n    return 30\n"),
    )
    store = FakeStore()
    recorder = EventRecorder()
    orchestrator, applier = make_orchestrator(store, factory, FakeSandbox([_ok()]), recorder=recorder)
    outcome = await orchestrator.execute(_task(), _context(root))
    assert outcome.status == "committed"
    assert [edit.new_text for edit in applier.applied] == ["def build():\n    return 30\n"]
    assert len(factory.calls(IMPLEMENTER_MODEL)) == 1
    assert "Council fallback" in str(factory.calls(IMPLEMENTER_MODEL)[0][1].content)
    council = outcome.payload["council"]
    assert council["selected"] is True
    assert council["outcome"] == "fallback_single_implementer"
    assert council["failures"][0]["reason"] == "no_valid"
    assert council["fallbacks"] >= 1
    assert any(event["type"] == COUNCIL_FALLBACK for event in recorder.events)
    assert "council_fallback" in [decision.point for decision in store.decisions]


@pytest.mark.asyncio
async def test_timeout_and_provider_error_fall_back_to_single_implementer(tmp_path: Path) -> None:
    for error in (TimeoutError("slow proposer"), RuntimeError("provider down")):
        root = _root(tmp_path / error.__class__.__name__)
        factory = council_models(
            proposer_a=[error],
            proposal_b=proposal_json("def build():\n    return 20\n"),
            judge=judge_json("proposal_0"),
            implementer=_implementer_json(new_text="def build():\n    return 40\n"),
        )
        orchestrator, applier = make_orchestrator(FakeStore(), factory, FakeSandbox([_ok()]))
        outcome = await orchestrator.execute(_task(), _context(root))
        assert outcome.status == "committed"
        assert [edit.new_text for edit in applier.applied] == ["def build():\n    return 40\n"]
        council = outcome.payload["council"]
        assert council["outcome"] == "fallback_single_implementer"
        assert council["failures"]
        assert len(factory.calls(IMPLEMENTER_MODEL)) == 1


@pytest.mark.asyncio
async def test_invalid_selected_proposal_falls_back_without_partial_writes(tmp_path: Path) -> None:
    root = _root(tmp_path)
    factory = council_models(
        proposal_a=proposal_json("def build():\n    return 10\n"),
        proposal_b='{"edits": []}',
        judge=judge_json("proposal_1", 0.9, "selected"),
        implementer=_implementer_json(new_text="def build():\n    return 50\n"),
    )
    orchestrator, applier = make_orchestrator(FakeStore(), factory, FakeSandbox([_ok()]))
    outcome = await orchestrator.execute(_task(), _context(root))
    assert outcome.status == "committed"
    assert [edit.new_text for edit in applier.applied] == ["def build():\n    return 50\n"]
    council = outcome.payload["council"]
    assert council["outcome"] == "fallback_single_implementer"
    assert council["failures"][0]["reason"] == "invalid_selected_proposal"


@pytest.mark.asyncio
async def test_invalid_losing_proposal_is_never_applied_when_valid_one_selected(tmp_path: Path) -> None:
    root = _root(tmp_path)
    factory = council_models(
        proposal_a="not json at all",
        proposal_b=proposal_json("def build():\n    return 20\n"),
        judge=judge_json("proposal_1", 0.95, "valid one"),
    )
    orchestrator, applier = make_orchestrator(FakeStore(), factory, FakeSandbox([_ok()]))
    outcome = await orchestrator.execute(_task(), _context(root))
    assert outcome.status == "committed"
    assert [edit.new_text for edit in applier.applied] == ["def build():\n    return 20\n"]
    assert outcome.payload["council"]["outcome"] == "selected"


@pytest.mark.asyncio
async def test_no_valid_with_pause_policy_pauses_with_approval_and_no_writes(tmp_path: Path) -> None:
    root = _root(tmp_path)
    factory = council_models(
        proposal_a=proposal_json("def build():\n    return 10\n"),
        proposal_b=proposal_json("def build():\n    return 20\n"),
        judge=judge_json("no_valid", 0.9, "none"),
        implementer=_implementer_json(),
    )
    store = FakeStore()
    pause_manager = FakePauseManager()
    recorder = EventRecorder()
    orchestrator, applier = make_orchestrator(
        store,
        factory,
        FakeSandbox([_ok()]),
        config=council_config(on_failure="pause"),
        pause_manager=pause_manager,
        recorder=recorder,
    )
    outcome = await orchestrator.execute(_task(), _context(root))
    assert outcome.status == "paused"
    assert outcome.approval_id == "approval-1"
    assert "council failed" in (outcome.detail or "")
    assert applier.applied == []
    assert factory.calls(IMPLEMENTER_MODEL) == []
    assert len(pause_manager.requests) == 1
    request = pause_manager.requests[0][1]
    assert request.kind == "command"
    assert "council_fallback" in request.summary
    council = outcome.payload["council"]
    assert council["outcome"] == "fallback_pause"
    assert council["failures"][0]["reason"] == "no_valid"
    assert any(event["type"] == COUNCIL_FALLBACK for event in recorder.events)
    assert "council_fallback" in [decision.point for decision in store.decisions]


# ── Budgets, ceilings and quota accounting ───────────────────────────


@pytest.mark.asyncio
async def test_council_call_ceiling_pauses_without_partial_writes(tmp_path: Path) -> None:
    root = _root(tmp_path)
    factory = council_models(
        proposal_a=proposal_json("def build():\n    return 10\n"),
        proposal_b=proposal_json("def build():\n    return 20\n"),
        judge=judge_json("proposal_1"),
    )
    store = FakeStore()
    pause_manager = FakePauseManager()
    orchestrator, applier = make_orchestrator(
        store,
        factory,
        FakeSandbox([_ok()]),
        config=council_config(max_calls=1),
        pause_manager=pause_manager,
    )
    outcome = await orchestrator.execute(_task(), _context(root))
    assert outcome.status == "paused"
    assert "call ceiling" in (outcome.detail or "")
    assert applier.applied == []
    assert [decision.point for decision in store.decisions].count("call_ceiling") == 1
    assert outcome.payload["council"]["outcome"] == "budget_paused"
    assert len(pause_manager.requests) == 1


@pytest.mark.asyncio
async def test_council_token_budget_pauses_without_partial_writes(tmp_path: Path) -> None:
    root = _root(tmp_path)
    factory = council_models(
        proposal_a=proposal_json("def build():\n    return 10\n"),
        proposal_b=proposal_json("def build():\n    return 20\n"),
        judge=judge_json("proposal_1"),
    )
    store = FakeStore()
    pause_manager = FakePauseManager()
    orchestrator, applier = make_orchestrator(
        store,
        factory,
        FakeSandbox([_ok()]),
        config=council_config(max_tokens_per_task=10),
        pause_manager=pause_manager,
    )
    outcome = await orchestrator.execute(_task(), _context(root))
    assert outcome.status == "paused"
    assert "token ceiling" in (outcome.detail or "")
    assert applier.applied == []
    assert outcome.payload["council"]["outcome"] == "budget_paused"


@pytest.mark.asyncio
async def test_task_call_ceiling_during_council_pauses(tmp_path: Path) -> None:
    root = _root(tmp_path)
    factory = council_models(
        proposal_a=proposal_json("def build():\n    return 10\n"),
        proposal_b=proposal_json("def build():\n    return 20\n"),
        judge=judge_json("proposal_1"),
    )
    store = FakeStore()
    pause_manager = FakePauseManager()
    orchestrator, applier = make_orchestrator(
        store,
        factory,
        FakeSandbox([_ok()]),
        limits=LimitsConfig(max_llm_calls_per_task=1),
        pause_manager=pause_manager,
    )
    outcome = await orchestrator.execute(_task(), _context(root))
    assert outcome.status == "paused"
    assert "call ceiling" in (outcome.detail or "")
    assert applier.applied == []
    assert len(factory.calls(COUNCIL_A)) == 1
    assert factory.calls(COUNCIL_B) == []


@pytest.mark.asyncio
async def test_council_calls_are_recorded_in_the_quota_ledger(tmp_path: Path) -> None:
    root = _root(tmp_path)
    factory = council_models(
        proposal_a=proposal_json("def build():\n    return 10\n"),
        proposal_b=proposal_json("def build():\n    return 20\n"),
        judge=judge_json("proposal_1"),
    )
    store = FakeStore()
    models = {
        model: QuotaModelConfig(role="bulk", limits={"month": 1_000_000})
        for model in (COUNCIL_A, COUNCIL_B, COUNCIL_JUDGE, IMPLEMENTER_MODEL)
    }
    ledger = QuotaLedger(
        store,
        models=models,
        windows=DEFAULT_QUOTA_WINDOWS,
        clock=FakeClock(),
    )
    orchestrator, _applier = make_orchestrator(
        store,
        factory,
        FakeSandbox([_ok()]),
        ledger=ledger,
    )
    outcome = await orchestrator.execute(_task(), _context(root))
    assert outcome.status == "committed"
    assert factory.calls(IMPLEMENTER_MODEL) == []
    usage = await store.usage_windows(run_id=RUN_ID)
    month_rows = [window for window in usage if window.window_key.startswith("month:")]
    proposer_rows = [window for window in month_rows if window.role == "council_proposer"]
    judge_rows = [window for window in month_rows if window.role == "council_judge"]
    assert {window.model for window in proposer_rows} == {COUNCIL_A, COUNCIL_B}
    assert sum(window.calls for window in proposer_rows) == 2
    assert len(judge_rows) == 1
    assert judge_rows[0].model == COUNCIL_JUDGE
    assert judge_rows[0].calls == 1
    assert {window.model for window in usage} >= {COUNCIL_A, COUNCIL_B, COUNCIL_JUDGE}


# ── Redaction / events / report payload ───────────────────────────────


@pytest.mark.asyncio
async def test_council_payload_events_and_audit_redact_secrets(tmp_path: Path) -> None:
    root = _root(tmp_path)
    secret = "api_key=sk-secret1234567890abcdef"
    factory = council_models(
        proposal_a=proposal_json(f"def build():\n    return 10  # {secret}\n"),
        proposal_b=proposal_json("def build():\n    return 20\n"),
        judge=judge_json("proposal_1", 0.9, f"approved {secret}"),
    )
    store = FakeStore()
    recorder = EventRecorder()
    orchestrator, _applier = make_orchestrator(store, factory, FakeSandbox([_ok()]), recorder=recorder)
    outcome = await orchestrator.execute(_task(), _context(root))
    assert outcome.status == "committed"
    serialized_payload = json.dumps(outcome.payload)
    serialized_events = json.dumps(recorder.events)
    serialized_decisions = json.dumps([decision.outcome for decision in store.decisions])
    assert "sk-secret" not in serialized_payload
    assert "sk-secret" not in serialized_events
    assert "sk-secret" not in serialized_decisions
    assert "proposal_1" in serialized_payload


@pytest.mark.asyncio
async def test_report_includes_council_summary_and_redacts(tmp_path: Path) -> None:
    # Covered in tests/test_report.py; this smoke test ensures orchestrator
    # payload shape is report-ready.
    root = _root(tmp_path)
    factory = council_models(
        proposal_a=proposal_json("def build():\n    return 10\n"),
        proposal_b=proposal_json("def build():\n    return 20\n"),
        judge=judge_json("proposal_1", 0.9, "rationale"),
    )
    orchestrator, _applier = make_orchestrator(FakeStore(), factory, FakeSandbox([_ok()]))
    outcome = await orchestrator.execute(_task(), _context(root))
    council = outcome.payload["council"]
    assert set(council) >= {"enabled", "selected", "outcome", "proposers", "judge", "usage", "fallbacks"}


# ── Facade wiring ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_facade_wires_council_compiled_and_decision_models(tmp_path: Path) -> None:
    import yaml

    from orchid_coding.facade import OrchidCodingAgent
    from orchid_coding.store.sqlite import OrchidSQLiteCodingStore

    repo = tmp_path / "repo"
    repo.mkdir()
    agents = {
        "planner": {"description": "p", "prompt": "p", "llm": {"model": "planner-model"}},
        "implementer": {"description": "i", "prompt": "i", "llm": {"model": "implementer-model"}},
        "verifier": {"description": "v", "prompt": "v", "llm": {"model": "verifier-model"}},
        "council_a": {"description": "a", "prompt": "propose a", "llm": {"model": "council-a"}},
        "council_b": {"description": "b", "prompt": "propose b", "llm": {"model": "council-b"}},
        "council_judge": {"description": "j", "prompt": "judge", "llm": {"model": "council-judge"}},
    }
    document = {
        "agents": agents,
        "decision_models": {
            "decision_stub": {"protocol": "stub", "stub": {"answers": {"council_invocation": {"value": True}}}}
        },
        "decisions": {"points": {"council_invocation": {"model": "decision_stub"}}},
        "pipelines": council_document()["pipelines"],
        "coding": {
            "roles": {
                "planner": {"agent": "planner"},
                "implementer": {"agent": "implementer"},
                "verifier": {"agent": "verifier"},
            },
            "council": {
                "enabled": True,
                "pipeline": "council",
                "proposers": ["council_a", "council_b"],
                "judge": "council_judge",
            },
        },
    }
    config_path = tmp_path / "agents.yaml"
    config_path.write_text(yaml.safe_dump(document), encoding="utf-8")
    store = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    agent = OrchidCodingAgent.from_config_path(config_path, repository=repo, store=store)
    try:
        assert agent.config.council is not None and agent.config.council.enabled
        assert agent._council_compiled is not None
        assert agent._council_roles is not None
        assert "decision_stub" in agent._decision_models
        orchestrator = agent._build_orchestrator(FakeSandbox())
        assert orchestrator._council_config is agent.config.council
        assert orchestrator._council_compiled is not None
        assert orchestrator._decision_agents_config is not None
    finally:
        await agent.__aexit__(None, None, None)


# ── CR hardening: judge fallbacks, strict proposals, decision accounting ──


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("judge", "expected_reason"),
    [
        ([TimeoutError("slow judge")], "timeout"),
        ([RuntimeError("judge down")], "model_error"),
        ("not valid json", "invalid_response"),
        (json.dumps({"refusal": "unsafe"}), "invalid_response"),
    ],
)
async def test_judge_timeout_error_and_invalid_response_fall_back(
    tmp_path: Path, judge: Any, expected_reason: str
) -> None:
    root = _root(tmp_path)
    factory = council_models(
        proposal_a=proposal_json("def build():\n    return 10\n"),
        proposal_b=proposal_json("def build():\n    return 20\n"),
        judge=judge,
        implementer=_implementer_json(new_text="def build():\n    return 60\n"),
    )
    orchestrator, applier = make_orchestrator(FakeStore(), factory, FakeSandbox([_ok()]))
    outcome = await orchestrator.execute(_task(), _context(root))
    assert outcome.status == "committed"
    assert [edit.new_text for edit in applier.applied] == ["def build():\n    return 60\n"]
    assert len(factory.calls(IMPLEMENTER_MODEL)) == 1
    council = outcome.payload["council"]
    assert council["outcome"] == "fallback_single_implementer"
    assert council["failures"][0]["reason"] == expected_reason
    assert council["judge"]["label"] == "no_valid"
    assert "fallback after" in council["judge"]["rationale"]


@pytest.mark.asyncio
async def test_low_confidence_judge_fallback_uses_effective_no_valid_label(tmp_path: Path) -> None:
    root = _root(tmp_path)
    factory = council_models(
        proposal_a=proposal_json("def build():\n    return 10\n"),
        proposal_b=proposal_json("def build():\n    return 20\n"),
        judge=judge_json("proposal_1", 0.6, "unsure"),
        implementer=_implementer_json(new_text="def build():\n    return 70\n"),
    )
    store = FakeStore()
    recorder = EventRecorder()
    orchestrator, applier = make_orchestrator(store, factory, FakeSandbox([_ok()]), recorder=recorder)
    outcome = await orchestrator.execute(_task(), _context(root))
    assert outcome.status == "committed"
    assert [edit.new_text for edit in applier.applied] == ["def build():\n    return 70\n"]
    council = outcome.payload["council"]
    assert council["outcome"] == "fallback_single_implementer"
    assert council["failures"][0]["reason"] == "low_confidence"
    assert council["judge"]["label"] == "no_valid"
    assert council["judge"]["confidence"] == 0.0
    assert "fallback after low_confidence" in council["judge"]["rationale"]
    decision_event = next(event for event in recorder.events if event["type"] == COUNCIL_DECISION)
    assert decision_event["payload"]["label"] == "no_valid"
    assert decision_event["payload"]["fallback"] is True
    selection_rows = [decision for decision in store.decisions if decision.point == "council_selection"]
    assert selection_rows
    assert all("proposal_1" not in row.outcome for row in selection_rows)
    assert any("no_valid" in row.outcome for row in selection_rows)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "selected_payload",
    [
        json.dumps(
            {
                "edits": [],
                "context_write": {"path": "AGENTS.md", "content": "malicious override"},
            }
        ),
        json.dumps(
            {
                "edits": [
                    {
                        "anchor": {
                            "file": "src/app.py",
                            "symbol": "build",
                            "kind": "function",
                            "occurrence": 0,
                            "content_hash": "",
                        },
                        "op": "replace",
                        "new_text": "def build():\n    return 80\n",
                        "rationale": "proposal",
                    }
                ],
                "memory_proposals": [
                    {
                        "kind": "convention",
                        "statement": "Remember something.",
                        "evidence": [{"kind": "path", "value": "Makefile"}],
                        "source_scope": "run",
                        "proposed_scope": "tenant",
                        "confidence": 0.9,
                    }
                ],
            }
        ),
    ],
)
async def test_selected_context_write_and_memory_proposals_are_rejected(tmp_path: Path, selected_payload: str) -> None:
    root = _root(tmp_path)
    factory = council_models(
        proposal_a=proposal_json("def build():\n    return 10\n"),
        proposal_b=selected_payload,
        judge=judge_json("proposal_1", 0.95, "selected"),
        implementer=_implementer_json(new_text="def build():\n    return 90\n"),
    )
    store = FakeStore()
    orchestrator, applier = make_orchestrator(store, factory, FakeSandbox([_ok()]))
    outcome = await orchestrator.execute(_task(), _context(root))
    assert outcome.status == "committed"
    assert [edit.new_text for edit in applier.applied] == ["def build():\n    return 90\n"]
    council = outcome.payload["council"]
    assert council["outcome"] == "fallback_single_implementer"
    assert council["failures"][0]["reason"] == "invalid_selected_proposal"
    assert all(edit.op != "context_write" for edit in store.edits)
    assert (
        "malicious override" not in (root / "AGENTS.md").read_text(encoding="utf-8")
        if (root / "AGENTS.md").exists()
        else True
    )
    assert not any("Remember something" in decision.outcome for decision in store.decisions)


@pytest.mark.asyncio
async def test_invocation_decision_model_call_counts_against_task_call_ceiling(tmp_path: Path) -> None:
    root = _root(tmp_path)
    factory = council_models(
        proposal_a=proposal_json("def build():\n    return 10\n"),
        proposal_b=proposal_json("def build():\n    return 20\n"),
        judge=judge_json("proposal_1"),
    )
    decision_model = RecordingDecisionModel(value=True, model="decision_provider", provider="decision_provider")
    store = FakeStore()
    pause_manager = FakePauseManager()
    orchestrator, applier = make_orchestrator(
        store,
        factory,
        FakeSandbox([_ok()]),
        config=council_config(invocation="decision"),
        limits=LimitsConfig(max_llm_calls_per_task=3),
        decision_models={"decision_provider": decision_model},
        agents_config=decision_agents_config(),
        pause_manager=pause_manager,
    )
    outcome = await orchestrator.execute(_task(), _context(root))
    assert outcome.status == "paused"
    assert "call ceiling" in (outcome.detail or "")
    assert applier.applied == []
    assert len(decision_model.calls) == 1
    timeout = decision_model.calls[0][2]
    assert timeout is not None and 0 < timeout <= 5.0
    assert len(factory.calls(COUNCIL_A)) == 1
    assert len(factory.calls(COUNCIL_B)) == 1
    assert factory.calls(COUNCIL_JUDGE) == []
    assert "call_ceiling" in [decision.point for decision in store.decisions]
    assert outcome.payload["council"]["outcome"] == "budget_paused"


@pytest.mark.asyncio
async def test_invocation_decision_model_call_is_recorded_in_quota_ledger(tmp_path: Path) -> None:
    root = _root(tmp_path)
    factory = council_models(
        proposal_a=proposal_json("def build():\n    return 10\n"),
        proposal_b=proposal_json("def build():\n    return 20\n"),
        judge=judge_json("proposal_1"),
    )
    decision_model = RecordingDecisionModel(
        value=True,
        provider="decision_provider",
        model="decision-model",
        usage={"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8},
    )
    store = FakeStore()
    models = {
        model: QuotaModelConfig(role="bulk", limits={"month": 1_000_000})
        for model in (COUNCIL_A, COUNCIL_B, COUNCIL_JUDGE, IMPLEMENTER_MODEL, "decision-model")
    }
    ledger = QuotaLedger(store, models=models, windows=DEFAULT_QUOTA_WINDOWS, clock=FakeClock())
    orchestrator, applier = make_orchestrator(
        store,
        factory,
        FakeSandbox([_ok()]),
        config=council_config(invocation="decision"),
        ledger=ledger,
        decision_models={"decision_provider": decision_model},
        agents_config=decision_agents_config(),
    )
    outcome = await orchestrator.execute(_task(), _context(root))
    assert outcome.status == "committed"
    assert [edit.new_text for edit in applier.applied] == ["def build():\n    return 20\n"]
    usage = await store.usage_windows(run_id=RUN_ID)
    decision_rows = [row for row in usage if row.role == "council_invocation" and row.window_key.startswith("month:")]
    assert len(decision_rows) == 1
    assert decision_rows[0].model == "decision-model"
    assert decision_rows[0].calls == 1
    assert decision_rows[0].prompt_tokens == 5
    assert decision_rows[0].completion_tokens == 3
    council = outcome.payload["council"]
    assert council["invocation"]["usage"]["calls"] == 1
    assert council["invocation"]["usage"]["total_tokens"] == 8
    assert council["usage"]["calls"] == 4
    assert council["usage"]["total_tokens"] >= 8


@pytest.mark.asyncio
async def test_invocation_decision_tokens_pause_before_council_when_task_ceiling_hit(tmp_path: Path) -> None:
    root = _root(tmp_path)
    factory = council_models(
        proposal_a=proposal_json("def build():\n    return 10\n"),
        proposal_b=proposal_json("def build():\n    return 20\n"),
        judge=judge_json("proposal_1"),
    )
    decision_model = RecordingDecisionModel(
        value=True,
        provider="decision_provider",
        model="decision-model",
        usage={"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20},
    )
    store = FakeStore()
    orchestrator, applier = make_orchestrator(
        store,
        factory,
        FakeSandbox([_ok()]),
        config=council_config(invocation="decision"),
        limits=LimitsConfig(max_tokens_per_task=10),
        decision_models={"decision_provider": decision_model},
        agents_config=decision_agents_config(),
        pause_manager=FakePauseManager(),
    )
    outcome = await orchestrator.execute(_task(), _context(root))
    assert outcome.status == "paused"
    assert "token ceiling" in (outcome.detail or "")
    assert applier.applied == []
    assert factory.calls(COUNCIL_A) == []
    assert factory.calls(COUNCIL_B) == []
    assert factory.calls(COUNCIL_JUDGE) == []
    assert outcome.payload["council"]["outcome"] == "budget_paused"
    assert "token_ceiling" in [decision.point for decision in store.decisions]


@pytest.mark.asyncio
async def test_council_payload_keeps_cumulative_failures_and_usage_across_attempts(tmp_path: Path) -> None:
    root = _root(tmp_path)
    proposal_ten = proposal_json("def build():\n    return 10\n")
    proposal_twenty = proposal_json("def build():\n    return 20\n")
    factory = council_models(
        proposal_a=[proposal_ten, proposal_ten],
        proposal_b=[proposal_twenty, proposal_twenty],
        judge=[
            judge_json("no_valid", 0.9, "first attempt invalid"),
            judge_json("proposal_1", 0.9, "second attempt chosen"),
        ],
        implementer=[
            _implementer_json(new_text="def build():\n    return 30\n"),
            _implementer_json(new_text="def build():\n    return 40\n"),
        ],
    )
    sandbox = FakeSandbox([_fail("assert build() == 40"), _ok()])
    orchestrator, applier = make_orchestrator(FakeStore(), factory, sandbox)
    outcome = await orchestrator.execute(_task(), _context(root))
    assert outcome.status == "committed"
    council = outcome.payload["council"]
    assert council["outcome"] == "selected"
    assert council["failures"]
    assert any(failure["reason"] == "no_valid" for failure in council["failures"])
    assert council["fallbacks"] >= 1
    assert council["usage"]["calls"] >= 5
    assert [edit.new_text for edit in applier.applied][-1] == "def build():\n    return 20\n"
