"""Registry, deterministic rules, typed model calls and audit tests for coding decisions."""

from __future__ import annotations

import ast
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from orchid_ai import (
    OrchidDecisionAnswer,
    OrchidDecisionError,
    OrchidDecisionPointSpec,
    OrchidDecisionQuestion,
    OrchidDecisionResult,
    OrchidDecisionState,
)
from orchid_ai.decision import StubDecisionModel, get_decision_point

from orchid_coding.decisions import (
    COUNCIL_FALLBACK_MODE,
    COUNCIL_INVOCATION,
    DIFF_RISK,
    DIFF_RISK_FALLBACK_MODE,
    DecisionBinding,
    DecisionCallUsage,
    DecisionRunner,
    council_invocation_question,
    council_invocation_rule,
    council_invocation_state,
    diff_risk_question,
    diff_risk_state,
    normalise_diff_stat,
    register_coding_decision_points,
    risky_council_signal,
)
from orchid_coding.decisions.decision_points import council_invocation_spec, diff_risk_spec
from orchid_coding.store.base import CodingDecision

NOW = "2026-12-16T10:00:00+00:00"


class FakeDecisionStore:
    def __init__(self) -> None:
        self.decisions: list[CodingDecision] = []

    async def record_decision(self, decision: CodingDecision) -> CodingDecision:
        self.decisions.append(decision)
        return decision


class CountingStub(StubDecisionModel):
    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.calls: list[tuple[OrchidDecisionState, tuple[OrchidDecisionQuestion, ...], float | None]] = []

    async def decide(
        self,
        state: OrchidDecisionState,
        questions: Sequence[OrchidDecisionQuestion],
        *,
        timeout: float | None = None,
    ) -> OrchidDecisionResult:
        self.calls.append((state, tuple(questions), timeout))
        return await super().decide(state, questions, timeout=timeout)


class FailIfCalled:
    def __init__(self) -> None:
        self.calls = 0

    async def decide(
        self,
        state: OrchidDecisionState,
        questions: Sequence[OrchidDecisionQuestion],
        *,
        timeout: float | None = None,
    ) -> OrchidDecisionResult:
        del state, questions, timeout
        self.calls += 1
        raise AssertionError("model must not be called for a deterministic short-circuit")


class FixedAnswerModel:
    def __init__(self, *, value: Any, confidence: float = 0.9, kind: str = "choice") -> None:
        self.value = value
        self.confidence = confidence
        self.kind = kind
        self.calls = 0

    async def decide(
        self,
        state: OrchidDecisionState,
        questions: Sequence[OrchidDecisionQuestion],
        *,
        timeout: float | None = None,
    ) -> OrchidDecisionResult:
        del state, timeout
        self.calls += 1
        question = questions[0]
        answer = OrchidDecisionAnswer(
            name=question.name,
            kind=self.kind,  # type: ignore[arg-type]
            value=self.value,
            confidence=self.confidence,
        )
        return OrchidDecisionResult(
            answers={question.name: answer},
            provider="fixed",
            model="fixed-model",
            latency_ms=0.0,
            usage={"prompt_tokens": 3, "completion_tokens": 1},
        )


class ErrorModel:
    def __init__(self, error: BaseException | None = None) -> None:
        self.calls = 0
        self.error = error or OrchidDecisionError(
            "provider unavailable",
            code="provider_unavailable",
            provider="broken",
            retryable=False,
        )

    async def decide(
        self,
        state: OrchidDecisionState,
        questions: Sequence[OrchidDecisionQuestion],
        *,
        timeout: float | None = None,
    ) -> OrchidDecisionResult:
        del state, questions, timeout
        self.calls += 1
        raise self.error


def _runner(
    *,
    models: Mapping[str, Any] | None = None,
    bindings: Mapping[str, Any] | None = None,
    store: FakeDecisionStore | None = None,
    usage: list[DecisionCallUsage] | None = None,
    model_builder: Any | None = None,
    agents_config: Any | None = None,
) -> DecisionRunner:
    usages = usage if usage is not None else []

    def hook(record: DecisionCallUsage) -> None:
        usages.append(record)

    return DecisionRunner(
        store=store,
        run_id="run-1" if store is not None else None,
        task_id="task-1",
        models=models,
        model_builder=model_builder,
        bindings=bindings,
        agents_config=agents_config,
        usage_hook=hook,
        clock=lambda: NOW,
    )


# ── Registry and point specs ────────────────────────────────────────────


def test_decision_points_register_idempotently_with_expected_contracts() -> None:
    first = register_coding_decision_points()
    second = register_coding_decision_points()

    assert [spec.name for spec in first] == [COUNCIL_INVOCATION, DIFF_RISK]
    assert [spec.name for spec in second] == [COUNCIL_INVOCATION, DIFF_RISK]
    council = get_decision_point(COUNCIL_INVOCATION)
    risk = get_decision_point(DIFF_RISK)
    assert council.scope == "fleet"
    assert council.fallback.mode == COUNCIL_FALLBACK_MODE == "single_implementer"
    assert council.builtin is False
    assert risk.scope == "agent"
    assert risk.fallback.mode == DIFF_RISK_FALLBACK_MODE == "high"
    assert risk.builtin is False
    assert isinstance(council, OrchidDecisionPointSpec)
    assert isinstance(risk, OrchidDecisionPointSpec)


def test_decision_point_option_validators_accept_empty_and_reject_spurious_options() -> None:
    for spec in (council_invocation_spec(), diff_risk_spec()):
        validator = spec.validate_config
        assert validator is not None
        validator({})
        validator({"options": {}})
        validator({"options": None})
        with pytest.raises(ValueError, match="does not accept options"):
            validator({"options": {"threshold": 1}})


def test_typed_questions_match_contracts() -> None:
    council = council_invocation_question()
    risk = diff_risk_question()
    assert council.name == COUNCIL_INVOCATION
    assert council.kind == "boolean"
    assert risk.name == DIFF_RISK
    assert risk.kind == "choice"
    assert risk.options == ("high", "medium", "low")


def test_decisions_package_imports_no_internal_or_vendor_modules() -> None:
    package = Path(__file__).resolve().parents[2] / "src" / "orchid_coding" / "decisions"
    offenders: list[str] = []
    for path in sorted(package.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                modules = [node.module]
            else:
                continue
            for module in modules:
                if module.startswith("orchid_ai.core") or module.split(".")[0] in {
                    "openai",
                    "anthropic",
                    "langchain",
                    "orchid_api",
                    "orchid_cli",
                }:
                    offenders.append(f"{path.name}: {module}")
    assert offenders == []
    # Importing the package must not eagerly build a model or import a live SDK.
    from orchid_coding import decisions

    assert decisions.DecisionRunner is not None


# ── Council invocation ─────────────────────────────────────────────────


def test_risky_council_signal_and_states_are_bounded() -> None:
    assert risky_council_signal((), ("src/auth/login.py",)) is True
    assert risky_council_signal(("security review",), ()) is True
    assert risky_council_signal((), tuple(f"src/mod_{i}.py" for i in range(8))) is True
    assert risky_council_signal(("update docs",), ("README.md",)) is None
    assert council_invocation_rule(enabled=False, invocation="always") == (False, "disabled")
    assert council_invocation_rule(enabled=True, invocation="always") == (True, "always")
    assert council_invocation_rule(enabled=True, invocation="risky", target_paths=("src/auth/x.py",)) == (True, "risky")
    assert council_invocation_rule(enabled=True, invocation="risky", target_paths=("README.md",)) is None
    assert council_invocation_rule(enabled=True, invocation="decision") is None
    paths = [f"src/file_{i}.py" for i in range(80)]
    state = council_invocation_state(
        goal="g" * 2000,
        invocation="decision",
        task_constraints=tuple(f"c{i}" for i in range(20)),
        target_paths=paths,
    )
    assert len(state.text) == 1000
    payload = state.payload
    assert len(payload["target_paths"]) == 50
    assert payload["target_path_count"] == 80
    assert len(payload["task_constraints"]) == 10
    assert len(payload["target_paths"][0]) <= 200


@pytest.mark.asyncio
async def test_council_disabled_always_and_risky_short_circuit_without_calls() -> None:
    store = FakeDecisionStore()
    usages: list[DecisionCallUsage] = []
    model = FailIfCalled()
    runner = _runner(
        models={"council_stub": model},
        bindings={COUNCIL_INVOCATION: DecisionBinding(model="council_stub")},
        store=store,
        usage=usages,
    )

    disabled = await runner.decide_council_invocation(enabled=False, invocation="always")
    always = await runner.decide_council_invocation(
        enabled=True,
        invocation="always",
        target_paths=("src/app.py",),
    )
    risky = await runner.decide_council_invocation(
        enabled=True,
        invocation="risky",
        target_paths=("src/auth/session.py",),
    )
    unbound_risky = await _runner(bindings={}).decide_council_invocation(
        enabled=True,
        invocation="risky",
        target_paths=("README.md",),
    )
    unbound_decision = await _runner(bindings={}).decide_council_invocation(
        enabled=True,
        invocation="decision",
        target_paths=("README.md",),
    )

    assert disabled.value is False and disabled.rule == "disabled" and not disabled.fallback
    assert always.value is True and always.rule == "always" and not always.fallback
    assert risky.value is True and risky.rule == "risky" and not risky.fallback
    assert unbound_risky.value is False and unbound_risky.fallback is True
    assert unbound_decision.value is False and unbound_decision.rule == "unbound"
    assert model.calls == 0
    assert usages == []
    assert len(store.decisions) == 3
    for row in store.decisions:
        assert row.point == "council_invocation"
        assert row.provider == "(rule)"
        assert row.model is None
        assert row.latency_ms == 0
        assert row.created_at == NOW
        assert row.task_id == "task-1"
        assert row.run_id == "run-1"
        payload = json.loads(row.outcome)
        assert set(payload) == {"value", "source", "rule", "reason", "usage"}


@pytest.mark.asyncio
async def test_council_model_answer_is_audited_counted_and_not_called_again() -> None:
    store = FakeDecisionStore()
    usages: list[DecisionCallUsage] = []
    model = CountingStub(answers={COUNCIL_INVOCATION: {"value": True}})
    runner = _runner(
        models={"council_stub": model},
        bindings={COUNCIL_INVOCATION: DecisionBinding(model="council_stub")},
        store=store,
        usage=usages,
    )

    outcome = await runner.decide_council_invocation(
        enabled=True,
        invocation="decision",
        goal="Add OAuth login",
        target_paths=("src/auth/login.py",),
    )

    assert outcome.value is True
    assert outcome.source == "model"
    assert outcome.fallback is False
    assert outcome.provider == "stub"
    assert outcome.model == "stub"
    assert outcome.confidence == pytest.approx(0.9)
    assert outcome.usage == {}
    assert len(model.calls) == 1
    assert model.calls[0][0].payload["target_paths"] == ["src/auth/login.py"]
    assert model.calls[0][1][0].name == COUNCIL_INVOCATION
    assert len(usages) == 1 and usages[0].point == COUNCIL_INVOCATION
    row = store.decisions[-1]
    assert row.provider == "stub"
    assert row.model == "stub"
    assert row.confidence == pytest.approx(0.9)
    assert row.fallback is False
    assert isinstance(row.latency_ms, int)
    assert json.loads(row.outcome)["value"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "expected_reason"),
    [
        (CountingStub(mode="low_confidence"), "low_confidence"),
        (CountingStub(answers={COUNCIL_INVOCATION: {"refusal": "not sure"}}), "refusal"),
        (CountingStub(mode="fail"), "provider_unavailable"),
        (ErrorModel(), "provider_unavailable"),
        (FixedAnswerModel(value="yes", kind="choice"), "invalid_answer"),
    ],
)
async def test_council_fallbacks_on_low_confidence_refusal_failure_and_invalid(
    model: Any, expected_reason: str
) -> None:
    store = FakeDecisionStore()
    usages: list[DecisionCallUsage] = []
    runner = _runner(
        models={"council_stub": model},
        bindings={COUNCIL_INVOCATION: DecisionBinding(model="council_stub")},
        store=store,
        usage=usages,
    )
    outcome = await runner.decide_council_invocation(enabled=True, invocation="decision")
    assert outcome.value is False
    assert outcome.fallback is True
    assert outcome.reason == expected_reason
    assert store.decisions[-1].fallback is True
    # Every attempted model call, including failures/low-confidence/refusal, is counted
    # once for call-ceiling accounting; deterministic short-circuits never call the hook.
    assert len(usages) == 1


@pytest.mark.asyncio
async def test_council_risky_consults_bound_model_only_when_inconclusive() -> None:
    store = FakeDecisionStore()
    model = CountingStub(answers={COUNCIL_INVOCATION: {"value": True}})
    runner = _runner(
        models={"council_stub": model},
        bindings={COUNCIL_INVOCATION: DecisionBinding(model="council_stub")},
        store=store,
    )
    risky_inconclusive = await runner.decide_council_invocation(
        enabled=True,
        invocation="risky",
        target_paths=("docs/guide.md",),
    )
    assert risky_inconclusive.value is True
    assert risky_inconclusive.source == "model"
    assert len(model.calls) == 1
    decisive = await runner.decide_council_invocation(
        enabled=True,
        invocation="risky",
        target_paths=("src/auth/token.py",),
    )
    assert decisive.value is True and decisive.rule == "risky"
    assert len(model.calls) == 1


@pytest.mark.asyncio
async def test_model_builder_is_lazy_and_binding_can_come_from_agents_config() -> None:
    built: list[str] = []

    def builder(name: str) -> Any:
        built.append(name)
        return CountingStub(answers={COUNCIL_INVOCATION: {"value": True}, DIFF_RISK: {"choice": "medium"}})

    agents_config = SimpleNamespace(
        decisions=SimpleNamespace(
            resolve=lambda point: (
                SimpleNamespace(
                    enabled=True,
                    model="lazy_provider",
                    confidence_threshold=0.75,
                    timeout_seconds=2.0,
                    options={},
                )
                if point in {COUNCIL_INVOCATION, DIFF_RISK}
                else None
            )
        )
    )
    store = FakeDecisionStore()
    runner = _runner(store=store, model_builder=builder, agents_config=agents_config)
    assert built == []
    council = await runner.decide_council_invocation(enabled=True, invocation="decision")
    assert council.value is True
    risk = await runner.decide_diff_risk(diff_stat={"files": 1}, touched_paths=("src/app.py",))
    assert risk.value == "medium"
    assert built == ["lazy_provider", "lazy_provider"]
    # A config that resolves None makes zero builder/model calls and records fallback.
    empty = _runner(
        store=FakeDecisionStore(),
        model_builder=builder,
        agents_config=SimpleNamespace(decisions=SimpleNamespace(resolve=lambda point: None)),
    )
    outcome = await empty.decide_council_invocation(enabled=True, invocation="decision")
    assert outcome.value is False and outcome.rule == "unbound"
    assert built == ["lazy_provider", "lazy_provider"]


# ── Diff risk ──────────────────────────────────────────────────────────


def test_diff_risk_state_is_bounded_and_normalises_counts() -> None:
    counts = normalise_diff_stat({"files": 3, "added": 10, "removed": 2, "deleted": 1})
    assert counts == {"files": 3, "lines_added": 10, "lines_removed": 2, "deleted": 1}
    assert normalise_diff_stat({"deletions": 2})["deleted"] == 2
    assert normalise_diff_stat(None) == {
        "files": 0,
        "lines_added": 0,
        "lines_removed": 0,
        "deleted": 0,
    }
    paths = ["a" * 500] + [f"src/f{i}.py" for i in range(80)]
    state = diff_risk_state(
        diff_stat={"files": 10**9, "lines_added": True},
        touched_paths=paths,
        include=["src/**"] * 30,
        exclude=[],
        allow_delete=False,
        approval_kind="edit",
        deletion_count=2,
        out_of_scope=False,
    )
    payload = state.payload
    assert len(payload["touched_paths"]) == 50
    assert payload["touched_count"] == 81
    assert all(len(path) <= 200 for path in payload["touched_paths"])
    assert payload["touched_paths"][0] == "a" * 200
    assert payload["diff_stat"]["files"] == 1_000_000
    assert payload["diff_stat"]["lines_added"] == 0
    assert len(payload["scope"]["include"]) == 20
    assert payload["scope"]["result"] == "in_scope"
    assert payload["deletion_count"] == 2


@pytest.mark.asyncio
async def test_diff_risk_short_circuits_never_call_bound_model() -> None:
    store = FakeDecisionStore()
    usages: list[DecisionCallUsage] = []
    model = FailIfCalled()
    runner = _runner(
        models={"risk": model},
        bindings={DIFF_RISK: DecisionBinding(model="risk")},
        store=store,
        usage=usages,
    )
    cases = [
        (
            "out_of_scope",
            "high",
            runner.decide_diff_risk(
                touched_paths=("README.md",),
                include=("src/**",),
                diff_stat={"files": 1},
            ),
        ),
        (
            "out_of_scope",
            "high",
            runner.decide_diff_risk(
                touched_paths=("src/secret/key.py",),
                exclude=("**/secret/**",),
                diff_stat={"files": 1},
            ),
        ),
        (
            "deletion_disallowed",
            "high",
            runner.decide_diff_risk(
                touched_paths=("src/a.py",),
                diff_stat={"files": 1, "deleted": 1},
                allow_delete=False,
            ),
        ),
        (
            "high_risk_approval",
            "high",
            runner.decide_diff_risk(
                touched_paths=("AGENTS.md",),
                diff_stat={"files": 1},
                approval_kind="agents_md_write",
            ),
        ),
        (
            "high_risk_approval",
            "high",
            runner.decide_diff_risk(
                touched_paths=("src/a.py",),
                diff_stat={"files": 1},
                approval_risk="high",
            ),
        ),
        (
            "empty_diff",
            "low",
            runner.decide_diff_risk(diff_stat={}),
        ),
    ]
    for expected_rule, expected_value, pending in cases:
        outcome = await pending
        assert outcome.rule == expected_rule
        assert outcome.value == expected_value
        assert outcome.provider == "(rule)"
        assert outcome.fallback is False
        assert outcome.latency_ms == 0
    assert model.calls == 0
    assert usages == []
    assert len(store.decisions) == len(cases)


@pytest.mark.asyncio
@pytest.mark.parametrize("choice", ["high", "medium", "low"])
async def test_diff_risk_model_answer_is_audited_and_counted(choice: str) -> None:
    store = FakeDecisionStore()
    usages: list[DecisionCallUsage] = []
    model = CountingStub(answers={DIFF_RISK: {"choice": choice}})
    runner = _runner(
        models={"risk_stub": model},
        bindings={DIFF_RISK: DecisionBinding(model="risk_stub")},
        store=store,
        usage=usages,
    )
    outcome = await runner.decide_diff_risk(
        diff_stat={"files": 2, "lines_added": 20, "lines_removed": 4},
        touched_paths=("src/app.py", "tests/test_app.py"),
        include=("src/**", "tests/**"),
        allow_delete=False,
        approval_kind="edit",
    )
    assert outcome.value == choice
    assert outcome.source == "model"
    assert outcome.fallback is False
    assert len(model.calls) == 1
    state = model.calls[0][0]
    assert state.payload["scope"]["result"] == "in_scope"
    assert state.payload["diff_stat"]["files"] == 2
    assert state.payload["approval_kind"] == "edit"
    assert model.calls[0][1][0].options == ("high", "medium", "low")
    assert len(usages) == 1 and usages[0].point == DIFF_RISK
    row = store.decisions[-1]
    assert row.point == DIFF_RISK
    assert row.provider == "stub"
    assert row.model == "stub"
    assert row.confidence == pytest.approx(0.9)
    assert row.fallback is False
    assert json.loads(row.outcome)["value"] == choice


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "expected_reason"),
    [
        (CountingStub(mode="low_confidence"), "low_confidence"),
        (CountingStub(mode="fail"), "provider_unavailable"),
        (CountingStub(answers={DIFF_RISK: {"choice": "high", "confidence": 0.2}}), "low_confidence"),
        (CountingStub(answers={DIFF_RISK: {"refusal": "uncertain"}}), "refusal"),
        (FixedAnswerModel(value="unknown-risk", kind="choice"), "invalid_answer"),
        (ErrorModel(TimeoutError("timed out")), "timeouterror"),
    ],
)
async def test_diff_risk_fallbacks_to_high_conservatively(model: Any, expected_reason: str) -> None:
    usages: list[DecisionCallUsage] = []
    store = FakeDecisionStore()
    runner = _runner(
        models={"risk_stub": model},
        bindings={DIFF_RISK: DecisionBinding(model="risk_stub")},
        store=store,
        usage=usages,
    )
    outcome = await runner.decide_diff_risk(
        diff_stat={"files": 1, "lines_added": 5},
        touched_paths=("src/app.py",),
    )
    assert outcome.value == "high"
    assert outcome.fallback is True
    assert outcome.reason == expected_reason
    row = store.decisions[-1]
    assert row.fallback is True
    assert json.loads(row.outcome)["value"] == "high"
    assert len(usages) == 1


@pytest.mark.asyncio
async def test_diff_risk_unbound_and_unavailable_model_fall_back_to_high_without_calls() -> None:
    store = FakeDecisionStore()
    usages: list[DecisionCallUsage] = []
    unbound = await _runner(store=store, usage=usages).decide_diff_risk(
        diff_stat={"files": 1},
        touched_paths=("src/app.py",),
    )
    unavailable = await _runner(
        store=store,
        usage=usages,
        bindings={DIFF_RISK: DecisionBinding(model="missing")},
    ).decide_diff_risk(diff_stat={"files": 1}, touched_paths=("src/app.py",))
    disabled = await _runner(
        store=store,
        bindings={DIFF_RISK: {"enabled": False, "model": "risk_stub"}},
    ).decide_diff_risk(diff_stat={"files": 1}, touched_paths=("src/app.py",))
    for outcome in (unbound, unavailable, disabled):
        assert outcome.value == "high"
        assert outcome.fallback is True
        assert outcome.provider == "(rule)"
        assert outcome.latency_ms == 0
    assert usages == []
    assert len(store.decisions) == 3


@pytest.mark.asyncio
async def test_diff_risk_allow_delete_consults_model_instead_of_deletion_rule() -> None:
    store = FakeDecisionStore()
    model = CountingStub(answers={DIFF_RISK: {"choice": "medium"}})
    runner = _runner(
        models={"risk_stub": model},
        bindings={DIFF_RISK: DecisionBinding(model="risk_stub")},
        store=store,
    )
    outcome = await runner.decide_diff_risk(
        touched_paths=("src/old.py",),
        diff_stat={"files": 1, "deleted": 1},
        allow_delete=True,
        deletion_count=1,
    )
    assert outcome.value == "medium"
    assert outcome.source == "model"
    assert len(model.calls) == 1


@pytest.mark.asyncio
async def test_validation_and_clock_and_store_requirements() -> None:
    with pytest.raises(ValueError, match="run_id"):
        DecisionRunner(store=FakeDecisionStore())
    runner = _runner()
    with pytest.raises(ValueError, match="invocation"):
        await runner.decide_council_invocation(enabled=True, invocation="sometimes")
    with pytest.raises(ValueError, match="touched_paths"):
        await runner.decide_diff_risk(touched_paths="src/app.py")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="diff_stat"):
        await runner.decide_diff_risk(diff_stat=["not", "mapping"])  # type: ignore[arg-type]
    for invalid_deletion in (-1, 2.5, "1", True):
        with pytest.raises(ValueError, match="deletion_count"):
            await runner.decide_diff_risk(deletion_count=invalid_deletion)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="target_paths"):
        await runner.decide_council_invocation(enabled=True, invocation="risky", target_paths="README.md")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="task_constraints"):
        await runner.decide_council_invocation(
            enabled=True,
            invocation="decision",
            task_constraints="security",  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError, match="include"):
        await runner.decide_diff_risk(touched_paths=("src/a.py",), include="src/**")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="exclude"):
        await runner.decide_diff_risk(touched_paths=("src/a.py",), exclude="**/x/**")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="target_paths"):
        risky_council_signal(target_paths="README.md")  # type: ignore[arg-type]


class BigUsageModel:
    async def decide(
        self,
        state: OrchidDecisionState,
        questions: Sequence[OrchidDecisionQuestion],
        *,
        timeout: float | None = None,
    ) -> OrchidDecisionResult:
        del state, timeout
        question = questions[0]
        usage = {f"metric_{i:03d}": i + 1 for i in range(300)}
        return OrchidDecisionResult(
            answers={
                question.name: OrchidDecisionAnswer(
                    name=question.name,
                    kind="choice",
                    value="low",
                    confidence=0.95,
                )
            },
            provider="big",
            model="big-model",
            latency_ms=1.0,
            usage=usage,
        )


@pytest.mark.asyncio
async def test_oversized_usage_still_produces_bounded_valid_json_outcome() -> None:
    store = FakeDecisionStore()
    runner = _runner(
        models={"risk": BigUsageModel()},
        bindings={DIFF_RISK: DecisionBinding(model="risk")},
        store=store,
    )
    outcome = await runner.decide_diff_risk(
        diff_stat={"files": 1, "lines_added": 3},
        touched_paths=("src/app.py",),
    )
    assert outcome.value == "low"
    row = store.decisions[-1]
    assert len(row.outcome) <= 1500
    parsed = json.loads(row.outcome)
    assert parsed["value"] == "low"
    assert parsed["usage"]
    assert len(parsed["usage"]) <= 8
    assert all(isinstance(value, int) for value in parsed["usage"].values())


@pytest.mark.asyncio
async def test_model_error_rows_retain_provider_model_latency_and_fallback_flag() -> None:
    store = FakeDecisionStore()
    runner = _runner(
        models={"council_stub": CountingStub(mode="fail"), "risk_stub": CountingStub(mode="fail")},
        bindings={
            COUNCIL_INVOCATION: DecisionBinding(model="council_stub"),
            DIFF_RISK: DecisionBinding(model="risk_stub"),
        },
        store=store,
    )
    council = await runner.decide_council_invocation(enabled=True, invocation="decision")
    risk = await runner.decide_diff_risk(diff_stat={"files": 1}, touched_paths=("src/app.py",))
    assert council.fallback is True and risk.fallback is True
    council_row, risk_row = store.decisions[-2:]
    assert council_row.point == COUNCIL_INVOCATION
    assert council_row.provider == "stub"
    assert council_row.model == "council_stub"
    assert isinstance(council_row.latency_ms, int) and council_row.latency_ms >= 0
    assert council_row.fallback is True
    assert risk_row.point == DIFF_RISK
    assert risk_row.provider == "stub"
    assert risk_row.model == "risk_stub"
    assert isinstance(risk_row.latency_ms, int) and risk_row.latency_ms >= 0
    assert risk_row.fallback is True


@pytest.mark.asyncio
async def test_audit_outcome_is_compact_and_has_no_state_or_secret_leak() -> None:
    store = FakeDecisionStore()
    runner = _runner(
        models={"risk_stub": CountingStub(answers={DIFF_RISK: {"choice": "low"}})},
        bindings={DIFF_RISK: DecisionBinding(model="risk_stub")},
        store=store,
    )
    secret = "TOKEN=super-secret-value"
    await runner.decide_diff_risk(
        diff_stat={"files": 1, "lines_added": 1},
        touched_paths=("src/app.py",),
        approval_kind=secret,
    )
    row = store.decisions[-1]
    assert len(row.outcome) <= 1500
    assert secret not in row.outcome
    assert "super-secret" not in row.outcome
    payload = json.loads(row.outcome)
    assert set(payload) == {"value", "source", "rule", "reason", "usage"}
