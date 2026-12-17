"""Orchestrator review flow, request-changes retry and report payload."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage

from orchid_coding.agents import CodingRole, CodingRoles
from orchid_coding.config.schema import LimitsConfig, ReviewConfig
from orchid_coding.edit.ir import EditResult, sha256_text
from orchid_coding.report import ReportBuilder
from orchid_coding.run.orchestrator import CodingOrchestrator
from tests.run.test_orchestrator import (
    FakeClock,
    FakeModelFactory,
    FakePauseManager,
    FakeSandbox,
    FakeStore,
    _context,
    _implementer_json,
    _ok,
    _real_assembler,
    _roles,
    _task,
)
from tests.test_report import FakeStore as ReportStore
from tests.test_report import make_run, make_task

IMPLEMENTER_MODEL = "implementer-model"
REVIEWER_MODEL = "reviewer-model"


class WritingApplier:
    """Apply a scripted edit by replacing the file and reporting both hashes."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def apply(self, edit):
        path = self.root / edit.anchor.file
        before = path.read_text(encoding="utf-8")
        path.write_text(edit.new_text, encoding="utf-8")
        return EditResult(
            ok=True,
            file=edit.anchor.file,
            symbol=edit.anchor.symbol,
            resolved_by="python",
            before_sha=sha256_text(before),
            applied_sha=sha256_text(edit.new_text),
        )


class ApplierFactory:
    def __call__(self, root: Path) -> WritingApplier:
        return WritingApplier(root)


def _reviewed() -> CodingRoles:
    roles = _roles()
    return replace(
        roles,
        reviewer=CodingRole(
            name="reviewer",
            agent="reviewer-agent",
            model=REVIEWER_MODEL,
            prompt="You are the reviewer.",
        ),
    )


def _orchestrator(
    store: FakeStore,
    factory: FakeModelFactory,
    sandbox: FakeSandbox,
    limits: LimitsConfig,
    pause_manager: FakePauseManager | None = None,
):
    return CodingOrchestrator(
        roles=_reviewed(),
        model_factory=factory,
        store=store,
        sandbox=sandbox,
        applier_factory=ApplierFactory(),
        pause_manager=pause_manager,
        limits=limits,
        clock=FakeClock(),
        assembler_factory=_real_assembler,
        review_config=ReviewConfig(mode="always"),
    )


def _review(decision: str, rationale: str) -> str:
    return json.dumps({"decision": decision, "rationale": rationale})


@pytest.mark.asyncio
async def test_request_changes_reaches_the_next_implementer_attempt(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.py").write_text("def build():\n    return 0\n", encoding="utf-8")

    edit_one = _implementer_json(new_text="def build():\n    return 1\n")
    edit_two = _implementer_json(new_text="def build():\n    return 2\n")
    factory = FakeModelFactory(
        {
            IMPLEMENTER_MODEL: [AIMessage(content=edit_one), AIMessage(content=edit_two)],
            REVIEWER_MODEL: [
                AIMessage(content=_review("request_changes", "cover the empty case")),
                AIMessage(content=_review("approve", "looks good")),
            ],
        }
    )
    store = FakeStore()
    sandbox = FakeSandbox([_ok()])

    outcome = await _orchestrator(store, factory, sandbox, LimitsConfig(max_attempts_per_task=3)).execute(
        _task(),
        _context(root),
    )

    assert outcome.status == "committed"
    reviews = outcome.payload["review"]
    assert [item["decision"] for item in reviews] == ["request_changes", "approve"]
    assert [item["retry_count"] for item in reviews] == [0, 1]
    assert len(factory.calls(IMPLEMENTER_MODEL)) == 2
    assert "cover the empty case" in str(factory.calls(IMPLEMENTER_MODEL)[1][1].content)
    assert store.decisions[-1].point == "review"
    decision = json.loads(store.decisions[-1].outcome)
    assert decision["decision"] == "approve"


@pytest.mark.asyncio
async def test_the_report_names_the_review_decisions(tmp_path: Path) -> None:
    outcome = type(
        "Outcome",
        (),
        {
            "payload": {
                "review": [
                    {
                        "attempt": 1,
                        "model": "reviewer-model",
                        "decision": "approve",
                        "rationale": "ok",
                        "retry_count": 0,
                    }
                ]
            }
        },
    )
    task = make_task(payload={"review": outcome.payload["review"]})
    store = ReportStore(run=make_run(), tasks=(task,))

    report = await ReportBuilder(clock=lambda: datetime(2026, 12, 14, 12, 0, tzinfo=UTC)).build(store, "run-1")

    assert "## Reviews" in report.markdown
    assert "reviewer-model" in report.markdown
    assert "approve" in report.markdown
    assert report.summary["reviews"][0]["decision"] == "approve"


@pytest.mark.asyncio
async def test_a_review_call_ceiling_pauses_with_an_approval_and_audit(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.py").write_text("def build():\n    return 0\n", encoding="utf-8")
    edit = _implementer_json(new_text="def build():\n    return 1\n")
    factory = FakeModelFactory(
        {
            IMPLEMENTER_MODEL: [AIMessage(content=edit), AIMessage(content=edit)],
            REVIEWER_MODEL: [AIMessage(content=_review("request_changes", "needs more"))],
        }
    )
    pause_manager = FakePauseManager()
    orchestrator = _orchestrator(
        FakeStore(),
        factory,
        FakeSandbox([_ok()]),
        LimitsConfig(max_attempts_per_task=3, max_llm_calls_per_task=3),
        pause_manager=pause_manager,
    )

    outcome = await orchestrator.execute(_task(), _context(root))

    assert outcome.status == "paused"
    assert outcome.approval_id
    assert [item["decision"] for item in outcome.payload["review"]] == ["request_changes"]
    assert pause_manager.requests
    assert pause_manager.requests[0][1].kind == "command"


@pytest.mark.asyncio
async def test_review_exhaustion_pauses_and_preserves_the_applied_edits(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.py").write_text("def build():\n    return 0\n", encoding="utf-8")

    edit = _implementer_json(new_text="def build():\n    return 1\n")
    factory = FakeModelFactory(
        {
            IMPLEMENTER_MODEL: [AIMessage(content=edit), AIMessage(content=edit)],
            REVIEWER_MODEL: [
                AIMessage(content=_review("request_changes", "still wrong")),
                AIMessage(content=_review("request_changes", "still wrong")),
            ],
        }
    )
    store = FakeStore()
    orchestrator = _orchestrator(store, factory, FakeSandbox([_ok()]), LimitsConfig(max_attempts_per_task=2))

    outcome = await orchestrator.execute(_task(), _context(root))

    assert outcome.status == "paused"
    assert outcome.payload["review"][-1]["decision"] == "request_changes"
    assert outcome.payload["edits"]


@pytest.mark.asyncio
async def test_review_off_keeps_the_v0_implement_verify_flow(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.py").write_text("def build():\n    return 0\n", encoding="utf-8")

    factory = FakeModelFactory({IMPLEMENTER_MODEL: [AIMessage(content=_implementer_json())]})
    orchestrator = CodingOrchestrator(
        roles=_reviewed(),
        model_factory=factory,
        store=FakeStore(),
        sandbox=FakeSandbox([_ok()]),
        applier_factory=ApplierFactory(),
        limits=LimitsConfig(),
        clock=FakeClock(),
        assembler_factory=_real_assembler,
        review_config=ReviewConfig(mode="off"),
    )

    outcome = await orchestrator.execute(_task(), _context(root))

    assert outcome.status == "committed"
    assert outcome.payload["review"] == []
    assert not factory.calls(REVIEWER_MODEL)


# ── Risk-tiered reviewer pool integration ──────────────────────────────

from types import SimpleNamespace
from typing import Any

from orchid_ai import OrchidDecisionAnswer, OrchidDecisionError, OrchidDecisionResult

from orchid_coding.agents.roles import assert_reviewer_independence
from orchid_coding.config.schema import (
    DEFAULT_QUOTA_WINDOWS,
    QuotaModelConfig,
    TargetConfig,
)
from orchid_coding.council.agents import CouncilRole, CouncilRoles
from orchid_coding.quota import QuotaLedger
from orchid_coding.review import ReviewerPool, ReviewerRoute
from orchid_coding.run.orchestrator import _should_review

LOW_MODEL = "reviewer-low-model"
LOW_FALLBACK_MODEL = "reviewer-low-fallback-model"
MEDIUM_MODEL = "reviewer-medium-model"
MEDIUM_FALLBACK_MODEL = "reviewer-medium-fallback-model"
HIGH_MODEL = "reviewer-high-model"
HIGH_FALLBACK_MODEL = "reviewer-high-fallback-model"


class PoolEventRecorder:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    async def emit(self, run_id: str, event_type: str, payload: Any) -> None:
        self.events.append({"run_id": run_id, "type": event_type, "payload": dict(payload)})


class ChoiceRiskDecisionModel:
    def __init__(
        self,
        *,
        value: str = "medium",
        confidence: float = 0.9,
        error: Exception | None = None,
        provider: str = "risk-provider",
        model: str = "risk-model",
        usage: dict[str, int] | None = None,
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
                    kind="choice",
                    value=self.value,
                    confidence=self.confidence,
                )
            },
            provider=self.provider,
            model=self.model,
            latency_ms=1.0,
            usage=dict(self.usage),
        )


def _pool_roles(role_name: str, agent: str, model: str, *, fallback: str | None = None) -> CodingRole:
    return CodingRole(
        name="reviewer",
        agent=agent,
        model=model,
        fallback_model=fallback,
        prompt=f"Review as {agent}.",
    )


def _pool(*, fallbacks: bool = True, overrides: dict[str, str] | None = None) -> ReviewerPool:
    models = {
        "reviewer_low": LOW_MODEL,
        "reviewer_low_fallback": LOW_FALLBACK_MODEL,
        "reviewer_medium": MEDIUM_MODEL,
        "reviewer_medium_fallback": MEDIUM_FALLBACK_MODEL,
        "reviewer_high": HIGH_MODEL,
        "reviewer_high_fallback": HIGH_FALLBACK_MODEL,
    }
    if overrides:
        models.update(overrides)
    return ReviewerPool(
        low=ReviewerRoute(
            risk="low",
            primary=_pool_roles("reviewer", "reviewer_low", models["reviewer_low"]),
            fallback=(
                _pool_roles("reviewer", "reviewer_low_fallback", models["reviewer_low_fallback"]) if fallbacks else None
            ),
        ),
        medium=ReviewerRoute(
            risk="medium",
            primary=_pool_roles("reviewer", "reviewer_medium", models["reviewer_medium"]),
            fallback=(
                _pool_roles("reviewer", "reviewer_medium_fallback", models["reviewer_medium_fallback"])
                if fallbacks
                else None
            ),
        ),
        high=ReviewerRoute(
            risk="high",
            primary=_pool_roles("reviewer", "reviewer_high", models["reviewer_high"]),
            fallback=(
                _pool_roles("reviewer", "reviewer_high_fallback", models["reviewer_high_fallback"])
                if fallbacks
                else None
            ),
        ),
    )


def _risk_agents_config(point: str = "diff_risk", model: str = "risk_provider") -> Any:
    def resolve(name: str) -> Any:
        if name != point:
            return None
        return SimpleNamespace(
            enabled=True,
            model=model,
            confidence_threshold=0.75,
            timeout_seconds=None,
            options={},
        )

    return SimpleNamespace(decisions=SimpleNamespace(resolve=resolve))


def _pool_orchestrator(
    store: FakeStore,
    factory: FakeModelFactory,
    sandbox: FakeSandbox,
    *,
    pool: ReviewerPool | None = None,
    mode: str = "always",
    risky_min_risk: str = "medium",
    decision_models: dict[str, Any] | None = None,
    agents_config: Any | None = None,
    recorder: PoolEventRecorder | None = None,
    pause_manager: FakePauseManager | None = None,
    ledger: QuotaLedger | None = None,
    limits: LimitsConfig | None = None,
    target_config: TargetConfig | None = None,
    roles: CodingRoles | None = None,
    council_roles: CouncilRoles | None = None,
) -> CodingOrchestrator:
    return CodingOrchestrator(
        roles=roles or _roles(),
        model_factory=factory,
        store=store,
        sandbox=sandbox,
        applier_factory=ApplierFactory(),
        pause_manager=pause_manager,
        ledger=ledger,
        limits=limits or LimitsConfig(),
        clock=FakeClock(),
        target_config=target_config,
        assembler_factory=_real_assembler,
        review_config=ReviewConfig(mode=mode, risky_min_risk=risky_min_risk),
        recorder=recorder if recorder is not None else PoolEventRecorder(),
        decision_models=decision_models,
        decision_agents_config=agents_config,
        reviewer_pool=pool or _pool(),
        council_roles=council_roles,
    )


def _review_json(decision: str = "approve", rationale: str = "ok") -> str:
    return json.dumps({"decision": decision, "rationale": rationale})


@pytest.mark.asyncio
async def test_pool_always_routes_by_diff_risk_and_audits_fields(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.py").write_text("def build():\n    return 0\n", encoding="utf-8")
    factory = FakeModelFactory(
        {
            IMPLEMENTER_MODEL: [AIMessage(content=_implementer_json(new_text="def build():\n    return 1\n"))],
            MEDIUM_MODEL: [AIMessage(content=_review_json("approve", "medium ok"))],
        }
    )
    risk_model = ChoiceRiskDecisionModel(value="medium", confidence=0.9)
    store = FakeStore()
    recorder = PoolEventRecorder()
    orchestrator = _pool_orchestrator(
        store,
        factory,
        FakeSandbox([_ok()]),
        decision_models={"risk_provider": risk_model},
        agents_config=_risk_agents_config(),
        recorder=recorder,
    )
    outcome = await orchestrator.execute(_task(), _context(root))
    assert outcome.status == "committed"
    review = outcome.payload["review"][0]
    assert review["risk"] == "medium"
    assert review["reviewer_agent"] == "reviewer_medium"
    assert review["model"] == MEDIUM_MODEL
    assert review["fallback"] is False
    assert review["risk_source"] == "model"
    assert review["decision"] == "approve"
    assert len(risk_model.calls) == 1
    assert len(factory.calls(MEDIUM_MODEL)) == 1
    assert factory.calls(LOW_MODEL) == []
    assert factory.calls(HIGH_MODEL) == []
    decision_points = [decision.point for decision in store.decisions]
    assert "diff_risk" in decision_points
    assert decision_points[-1] == "review"
    risk_row = next(decision for decision in store.decisions if decision.point == "diff_risk")
    assert risk_row.provider == "risk-provider"
    assert json.loads(risk_row.outcome)["value"] == "medium"
    event_types = [event["type"] for event in recorder.events]
    assert "diff_risk.decided" in event_types
    from orchid_coding.run.events import sanitize_event_payload

    risk_event = next(event for event in recorder.events if event["type"] == "diff_risk.decided")
    sanitized_risk = sanitize_event_payload(risk_event["payload"])
    assert risk_event["payload"]["risk"] == "medium"
    assert sanitized_risk["risk_source"] == "model"
    review_event = [event for event in recorder.events if event["type"] == "review.outcome"][-1]
    assert review_event["payload"]["risk"] == "medium"
    assert review_event["payload"]["decision"] == "approve"


@pytest.mark.asyncio
async def test_pool_deterministic_out_of_scope_is_high_without_decision_model_call(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.py").write_text("def build():\n    return 0\n", encoding="utf-8")
    factory = FakeModelFactory(
        {
            IMPLEMENTER_MODEL: [AIMessage(content=_implementer_json(new_text="def build():\n    return 1\n"))],
            HIGH_MODEL: [AIMessage(content=_review_json("approve", "high approved"))],
        }
    )
    risk_model = ChoiceRiskDecisionModel(value="low")
    recorder = PoolEventRecorder()
    orchestrator = _pool_orchestrator(
        FakeStore(),
        factory,
        FakeSandbox([_ok()]),
        decision_models={"risk_provider": risk_model},
        agents_config=_risk_agents_config(),
        recorder=recorder,
        target_config=TargetConfig(include=["src/other.py"], allow_delete=False),
    )
    outcome = await orchestrator.execute(_task(), _context(root))
    assert outcome.status == "committed"
    assert risk_model.calls == []
    review = outcome.payload["review"][0]
    assert review["risk"] == "high"
    assert review["risk_source"] == "rule"
    assert review["reviewer_agent"] == "reviewer_high"
    assert len(factory.calls(HIGH_MODEL)) == 1
    risk_event = next(event for event in recorder.events if event["type"] == "diff_risk.decided")
    assert risk_event["payload"]["rule"] == "out_of_scope"
    assert risk_event["payload"]["fallback"] is False


@pytest.mark.asyncio
async def test_pool_unbound_or_failed_risk_falls_back_high_without_retry(tmp_path: Path) -> None:
    for bound, risk_model in (
        (False, ChoiceRiskDecisionModel(value="low")),
        (True, ChoiceRiskDecisionModel(value="low", confidence=0.4)),
        (
            True,
            ChoiceRiskDecisionModel(
                error=OrchidDecisionError("down", code="provider_unavailable", provider="risk-provider")
            ),
        ),
    ):
        root = tmp_path / f"repo-{bound}-{risk_model.error is not None}-{risk_model.confidence}"
        (root / "src").mkdir(parents=True)
        (root / "src" / "app.py").write_text("def build():\n    return 0\n", encoding="utf-8")
        factory = FakeModelFactory(
            {
                IMPLEMENTER_MODEL: [AIMessage(content=_implementer_json(new_text="def build():\n    return 1\n"))],
                HIGH_MODEL: [AIMessage(content=_review_json("approve", "fallback high"))],
            }
        )
        orchestrator = _pool_orchestrator(
            FakeStore(),
            factory,
            FakeSandbox([_ok()]),
            decision_models={"risk_provider": risk_model},
            agents_config=_risk_agents_config() if bound else None,
        )
        outcome = await orchestrator.execute(_task(), _context(root))
        assert outcome.status == "committed"
        review = outcome.payload["review"][0]
        assert review["risk"] == "high"
        assert review["risk_source"] == "fallback"
        assert review["reviewer_agent"] == "reviewer_high"
        assert len(factory.calls(HIGH_MODEL)) == 1
        if bound:
            assert len(risk_model.calls) == 1


@pytest.mark.asyncio
async def test_pool_risky_threshold_skips_review_without_reviewer_calls(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.py").write_text("def build():\n    return 0\n", encoding="utf-8")
    factory = FakeModelFactory(
        {
            IMPLEMENTER_MODEL: [AIMessage(content=_implementer_json(new_text="def build():\n    return 1\n"))],
            LOW_MODEL: [AIMessage(content=_review_json("approve", "low"))],
        }
    )
    risk_model = ChoiceRiskDecisionModel(value="low", confidence=0.95)
    store = FakeStore()
    recorder = PoolEventRecorder()
    orchestrator = _pool_orchestrator(
        store,
        factory,
        FakeSandbox([_ok()]),
        mode="risky",
        risky_min_risk="medium",
        decision_models={"risk_provider": risk_model},
        agents_config=_risk_agents_config(),
        recorder=recorder,
    )
    outcome = await orchestrator.execute(_task(), _context(root))
    assert outcome.status == "committed"
    assert outcome.payload["review"] == []
    assert factory.calls(LOW_MODEL) == []
    assert len(risk_model.calls) == 1
    assert [decision.point for decision in store.decisions].count("diff_risk") == 1
    assert "review" not in [decision.point for decision in store.decisions]
    assert any(event["type"] == "diff_risk.decided" for event in recorder.events)
    assert not any(event["type"] == "review.outcome" for event in recorder.events)


@pytest.mark.asyncio
async def test_pool_risky_high_risk_always_triggers_at_max_threshold(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.py").write_text("def build():\n    return 0\n", encoding="utf-8")
    factory = FakeModelFactory(
        {
            IMPLEMENTER_MODEL: [AIMessage(content=_implementer_json(new_text="def build():\n    return 1\n"))],
            HIGH_MODEL: [AIMessage(content=_review_json("approve", "high"))],
        }
    )
    risk_model = ChoiceRiskDecisionModel(value="high", confidence=0.95)
    orchestrator = _pool_orchestrator(
        FakeStore(),
        factory,
        FakeSandbox([_ok()]),
        mode="risky",
        risky_min_risk="high",
        decision_models={"risk_provider": risk_model},
        agents_config=_risk_agents_config(),
    )
    outcome = await orchestrator.execute(_task(), _context(root))
    assert outcome.status == "committed"
    assert outcome.payload["review"][0]["risk"] == "high"
    assert len(factory.calls(HIGH_MODEL)) == 1


@pytest.mark.asyncio
async def test_pool_sample_unselected_makes_zero_diff_risk_and_reviewer_calls(tmp_path: Path) -> None:

    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.py").write_text("def build():\n    return 0\n", encoding="utf-8")
    factory = FakeModelFactory(
        {
            IMPLEMENTER_MODEL: [AIMessage(content=_implementer_json(new_text="def build():\n    return 1\n"))],
        }
    )
    risk_model = ChoiceRiskDecisionModel(value="medium")
    import hashlib
    from dataclasses import replace

    task_template = _task()
    run_id = next(
        f"sample-run-{i}"
        for i in range(100)
        if hashlib.sha256(f"sample-run-{i}:{task_template.id}".encode()).digest()[0] % 4 != 0
    )
    task = replace(task_template, run_id=run_id)
    base_context = _context(root)
    context = replace(base_context, run_id=run_id)
    risk_model = ChoiceRiskDecisionModel(value="medium")
    store = FakeStore()
    orchestrator = _pool_orchestrator(
        store,
        factory,
        FakeSandbox([_ok()]),
        mode="sample",
        decision_models={"risk_provider": risk_model},
        agents_config=_risk_agents_config(),
    )
    assert not _should_review("sample", task, (), run_id)
    outcome = await orchestrator.execute(task, context)
    assert outcome.status == "committed"
    assert outcome.payload["review"] == []
    assert risk_model.calls == []
    assert store.decisions == []


@pytest.mark.asyncio
async def test_pool_review_off_makes_zero_diff_risk_and_reviewer_calls(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.py").write_text("def build():\n    return 0\n", encoding="utf-8")
    factory = FakeModelFactory(
        {
            IMPLEMENTER_MODEL: [AIMessage(content=_implementer_json(new_text="def build():\n    return 1\n"))],
            MEDIUM_MODEL: [AIMessage(content=_review_json("approve", "ok"))],
        }
    )
    risk_model = ChoiceRiskDecisionModel(value="medium")
    store = FakeStore()
    orchestrator = _pool_orchestrator(
        store,
        factory,
        FakeSandbox([_ok()]),
        mode="off",
        decision_models={"risk_provider": risk_model},
        agents_config=_risk_agents_config(),
    )
    outcome = await orchestrator.execute(_task(), _context(root))
    assert outcome.status == "committed"
    assert outcome.payload["review"] == []
    assert risk_model.calls == []
    assert factory.calls(MEDIUM_MODEL) == []
    assert "diff_risk" not in [decision.point for decision in store.decisions]


@pytest.mark.asyncio
async def test_pool_primary_quota_exhaustion_uses_independent_tier_fallback_and_audits(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.py").write_text("def build():\n    return 0\n", encoding="utf-8")
    factory = FakeModelFactory(
        {
            IMPLEMENTER_MODEL: [AIMessage(content=_implementer_json(new_text="def build():\n    return 1\n"))],
            HIGH_FALLBACK_MODEL: [AIMessage(content=_review_json("approve", "fallback reviewed"))],
        }
    )
    store = FakeStore()
    models = {
        model: QuotaModelConfig(role="review", limits={"month": 1})
        for model in (
            IMPLEMENTER_MODEL,
            LOW_MODEL,
            LOW_FALLBACK_MODEL,
            MEDIUM_MODEL,
            MEDIUM_FALLBACK_MODEL,
            HIGH_MODEL,
            HIGH_FALLBACK_MODEL,
        )
    }
    ledger = QuotaLedger(store, models=models, windows=DEFAULT_QUOTA_WINDOWS, clock=FakeClock())
    await ledger.record(
        run_id="other-run",
        agent="reviewer_high",
        role="reviewer",
        model=HIGH_MODEL,
        prompt_tokens=1,
        completion_tokens=1,
    )
    recorder = PoolEventRecorder()
    orchestrator = _pool_orchestrator(
        store,
        factory,
        FakeSandbox([_ok()]),
        recorder=recorder,
        ledger=ledger,
    )
    outcome = await orchestrator.execute(_task(), _context(root))
    assert outcome.status == "committed"
    review = outcome.payload["review"][0]
    assert review["risk"] == "high"
    assert review["fallback"] is True
    assert review["reviewer_agent"] == "reviewer_high_fallback"
    assert review["model"] == HIGH_FALLBACK_MODEL
    assert review["decision"] == "approve"
    assert factory.calls(HIGH_MODEL) == []
    assert len(factory.calls(HIGH_FALLBACK_MODEL)) == 1
    usage = await store.usage_windows(run_id="run-1")
    assert any(window.model == HIGH_FALLBACK_MODEL and window.role == "reviewer" for window in usage)


@pytest.mark.asyncio
async def test_pool_exhaustion_without_fallback_pauses_safely(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.py").write_text("def build():\n    return 0\n", encoding="utf-8")
    factory = FakeModelFactory(
        {
            IMPLEMENTER_MODEL: [AIMessage(content=_implementer_json(new_text="def build():\n    return 1\n"))],
        }
    )
    store = FakeStore()
    pool = _pool(fallbacks=False)
    models = {
        model: QuotaModelConfig(role="review", limits={"month": 1})
        for model in (IMPLEMENTER_MODEL, LOW_MODEL, MEDIUM_MODEL, HIGH_MODEL)
    }
    ledger = QuotaLedger(store, models=models, windows=DEFAULT_QUOTA_WINDOWS, clock=FakeClock())
    await ledger.record(
        run_id="other-run",
        agent="reviewer_high",
        role="reviewer",
        model=HIGH_MODEL,
        prompt_tokens=1,
        completion_tokens=1,
    )
    pause_manager = FakePauseManager()
    orchestrator = _pool_orchestrator(
        store,
        factory,
        FakeSandbox([_ok()]),
        pool=pool,
        pause_manager=pause_manager,
        ledger=ledger,
    )
    outcome = await orchestrator.execute(_task(), _context(root))
    assert outcome.status == "paused"
    assert outcome.payload["edits"]
    assert pause_manager.requests
    assert "quota_exhausted" in [decision.point for decision in store.decisions]
    assert factory.calls(HIGH_MODEL) == []


@pytest.mark.asyncio
async def test_pool_runtime_independence_violation_fails_closed_without_model_call(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.py").write_text("def build():\n    return 0\n", encoding="utf-8")
    factory = FakeModelFactory(
        {
            IMPLEMENTER_MODEL: [AIMessage(content=_implementer_json(new_text="def build():\n    return 1\n"))],
            HIGH_MODEL: [AIMessage(content=_review_json("approve", "should not run"))],
        }
    )
    pool = _pool(fallbacks=False, overrides={"reviewer_high": IMPLEMENTER_MODEL})
    store = FakeStore()
    pause_manager = FakePauseManager()
    orchestrator = _pool_orchestrator(
        store,
        factory,
        FakeSandbox([_ok()]),
        pool=pool,
        pause_manager=pause_manager,
    )
    outcome = await orchestrator.execute(_task(), _context(root))
    assert outcome.status == "paused"
    assert outcome.payload["edits"]
    assert pause_manager.requests
    assert "reviewer_not_independent" in [decision.point for decision in store.decisions]
    assert len(factory.calls(IMPLEMENTER_MODEL)) == 1
    assert factory.calls(HIGH_MODEL) == []


@pytest.mark.asyncio
async def test_pool_fallback_independence_violation_after_quota_downgrade_pauses(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.py").write_text("def build():\n    return 0\n", encoding="utf-8")
    factory = FakeModelFactory(
        {
            IMPLEMENTER_MODEL: [AIMessage(content=_implementer_json(new_text="def build():\n    return 1\n"))],
        }
    )
    pool = _pool(overrides={"reviewer_high_fallback": IMPLEMENTER_MODEL})
    store = FakeStore()
    models = {
        model: QuotaModelConfig(role="review", limits={"month": 1})
        for model in (
            IMPLEMENTER_MODEL,
            LOW_MODEL,
            LOW_FALLBACK_MODEL,
            MEDIUM_MODEL,
            MEDIUM_FALLBACK_MODEL,
            HIGH_MODEL,
            HIGH_FALLBACK_MODEL,
        )
    }
    ledger = QuotaLedger(store, models=models, windows=DEFAULT_QUOTA_WINDOWS, clock=FakeClock())
    await ledger.record(
        run_id="other-run",
        agent="reviewer_high",
        role="reviewer",
        model=HIGH_MODEL,
        prompt_tokens=1,
        completion_tokens=1,
    )
    pause_manager = FakePauseManager()
    orchestrator = _pool_orchestrator(
        store,
        factory,
        FakeSandbox([_ok()]),
        pool=pool,
        pause_manager=pause_manager,
        ledger=ledger,
    )
    outcome = await orchestrator.execute(_task(), _context(root))
    assert outcome.status == "paused"
    assert "reviewer_not_independent" in [decision.point for decision in store.decisions]
    # implementer model was used once for the implementer edit, never as reviewer fallback
    assert len(factory.calls(IMPLEMENTER_MODEL)) == 1


@pytest.mark.asyncio
async def test_pool_runtime_role_fallback_model_collision_pauses_without_call(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.py").write_text("def build():\n    return 0\n", encoding="utf-8")
    factory = FakeModelFactory(
        {
            IMPLEMENTER_MODEL: [AIMessage(content=_implementer_json(new_text="def build():\n    return 1\n"))],
        }
    )
    colliding_primary = _pool_roles("reviewer", "reviewer_high", HIGH_MODEL, fallback=IMPLEMENTER_MODEL)
    pool = ReviewerPool(
        low=ReviewerRoute(risk="low", primary=_pool_roles("reviewer", "reviewer_low", LOW_MODEL)),
        medium=ReviewerRoute(risk="medium", primary=_pool_roles("reviewer", "reviewer_medium", MEDIUM_MODEL)),
        high=ReviewerRoute(risk="high", primary=colliding_primary),
    )
    store = FakeStore()
    pause_manager = FakePauseManager()
    orchestrator = _pool_orchestrator(
        store,
        factory,
        FakeSandbox([_ok()]),
        pool=pool,
        pause_manager=pause_manager,
    )
    outcome = await orchestrator.execute(_task(), _context(root))
    assert outcome.status == "paused"
    assert "reviewer_not_independent" in [decision.point for decision in store.decisions]
    assert factory.calls(HIGH_MODEL) == []


@pytest.mark.asyncio
async def test_diff_risk_decision_call_counts_against_task_call_ceiling_and_quota(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.py").write_text("def build():\n    return 0\n", encoding="utf-8")
    factory = FakeModelFactory(
        {
            IMPLEMENTER_MODEL: [AIMessage(content=_implementer_json(new_text="def build():\n    return 1\n"))],
            MEDIUM_MODEL: [AIMessage(content=_review_json("approve", "ok"))],
        }
    )
    risk_model = ChoiceRiskDecisionModel(
        value="medium",
        provider="risk-provider",
        model="risk-model",
        usage={"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6},
    )
    store = FakeStore()
    models = {
        model: QuotaModelConfig(role="review", limits={"month": 1_000})
        for model in (IMPLEMENTER_MODEL, MEDIUM_MODEL, "risk-model")
    }
    ledger = QuotaLedger(store, models=models, windows=DEFAULT_QUOTA_WINDOWS, clock=FakeClock())
    orchestrator = _pool_orchestrator(
        store,
        factory,
        FakeSandbox([_ok()]),
        limits=LimitsConfig(max_llm_calls_per_task=2),
        ledger=ledger,
        decision_models={"risk_provider": risk_model},
        agents_config=_risk_agents_config(),
    )
    outcome = await orchestrator.execute(_task(), _context(root))
    assert outcome.status == "paused"
    assert "call ceiling" in (outcome.detail or "")
    assert len(risk_model.calls) == 1
    assert factory.calls(MEDIUM_MODEL) == []
    usage = await store.usage_windows(run_id="run-1")
    assert any(row.model == "risk-model" and row.role == "diff_risk" for row in usage)
    assert "call_ceiling" in [decision.point for decision in store.decisions]


@pytest.mark.asyncio
async def test_facade_wires_reviewer_pool_and_diff_risk_decision_models(tmp_path: Path) -> None:
    import yaml

    from orchid_coding.facade import OrchidCodingAgent
    from orchid_coding.store.sqlite import OrchidSQLiteCodingStore

    repo = tmp_path / "repo"
    repo.mkdir()
    document = {
        "agents": {
            "planner": {"description": "p", "prompt": "plan", "llm": {"model": "planner-model"}},
            "implementer": {"description": "i", "prompt": "impl", "llm": {"model": "implementer-model"}},
            "verifier": {"description": "v", "prompt": "verify", "llm": {"model": "verifier-model"}},
            "reviewer_low": {"description": "l", "prompt": "low", "llm": {"model": "reviewer-low-model"}},
            "reviewer_medium": {"description": "m", "prompt": "medium", "llm": {"model": "reviewer-medium-model"}},
            "reviewer_high": {"description": "h", "prompt": "high", "llm": {"model": "reviewer-high-model"}},
        },
        "decision_models": {
            "risk_stub": {"protocol": "stub", "stub": {"answers": {"diff_risk": {"choice": "medium"}}}}
        },
        "decisions": {"points": {"diff_risk": {"model": "risk_stub"}}},
        "coding": {
            "roles": {
                "planner": {"agent": "planner"},
                "implementer": {"agent": "implementer"},
                "verifier": {"agent": "verifier"},
            },
            "quota": {
                "models": {
                    model: {"role": "review", "limits": {"month": 1}}
                    for model in (
                        "planner-model",
                        "implementer-model",
                        "verifier-model",
                        "reviewer-low-model",
                        "reviewer-medium-model",
                        "reviewer-high-model",
                    )
                }
            },
            "review": {
                "mode": "risky",
                "risky_min_risk": "medium",
                "pool": {
                    "low": {"primary": "reviewer_low"},
                    "medium": {"primary": "reviewer_medium"},
                    "high": {"primary": "reviewer_high"},
                },
            },
        },
    }
    config_path = tmp_path / "agents.yaml"
    config_path.write_text(yaml.safe_dump(document), encoding="utf-8")
    store = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    agent = OrchidCodingAgent.from_config_path(config_path, repository=repo, store=store)
    await agent.__aenter__()
    try:
        assert agent._reviewer_pool is not None
        assert [route.risk for route in agent._reviewer_pool.routes()] == ["low", "medium", "high"]
        assert "risk_stub" in agent._decision_models
        assert agent._quota_policy is not None
        assert [route.primary for route in agent._quota_policy.routes.values()] == [
            "planner-model",
            "implementer-model",
            "verifier-model",
            "reviewer-low-model",
            "reviewer-medium-model",
            "reviewer-high-model",
        ]
        assert agent._ledger is not None
        from orchid_coding.store.base import CodingRun

        budget_run = "budget-run"
        await agent._store.create_run(
            CodingRun(
                id=budget_run,
                goal="budget check",
                status="running",
                workspace_path=str(repo),
                created_at="2026-12-17T00:00:00+00:00",
                updated_at="2026-12-17T00:00:00+00:00",
            )
        )
        budget = agent._budget_for(budget_run)
        assert (await budget.snapshot()).exhausted is False
        await agent._ledger.record(
            run_id=budget_run,
            agent="reviewer_medium",
            role="reviewer",
            model="reviewer-medium-model",
            prompt_tokens=1,
            completion_tokens=1,
        )
        assert (await budget.snapshot()).exhausted is True
        orchestrator = agent._build_orchestrator(FakeSandbox())
        assert orchestrator._reviewer_pool is agent._reviewer_pool
        assert orchestrator._decision_models == agent._decision_models
        assert orchestrator._decision_agents_config is not None
    finally:
        await agent.__aexit__(None, None, None)


def _reviewed_config_roles_with_reviewer() -> CodingRoles:
    return _reviewed()


def test_single_reviewer_independence_includes_council_at_orchestrator_construction_guard() -> None:
    # The single reviewer without a pool keeps the legacy shape; only the load/runtime
    # guard rejects council model collisions.
    roles = _reviewed()
    implementer = roles.implementer
    reviewer = roles.reviewer
    assert reviewer is not None
    council = CouncilRoles(
        proposers=(
            CouncilRole(name="proposer_0", agent="council_a", model="c-a", prompt="p"),
            CouncilRole(name="proposer_1", agent="council_b", model="c-b", prompt="p"),
        ),
        judge=CouncilRole(name="judge", agent="council_judge", model="c-j", prompt="j"),
    )
    assert_reviewer_independence(reviewer, implementer, council_roles=council)


@pytest.mark.asyncio
async def test_diff_risk_token_spend_pauses_before_reviewer_call(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.py").write_text("def build():\n    return 0\n", encoding="utf-8")
    implementer_message = AIMessage(
        content=_implementer_json(new_text="def build():\n    return 1\n"),
        usage_metadata={"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
    )
    factory = FakeModelFactory(
        {
            IMPLEMENTER_MODEL: [implementer_message],
            MEDIUM_MODEL: [AIMessage(content=_review_json("approve", "should not be called"))],
        }
    )
    risk_model = ChoiceRiskDecisionModel(
        value="medium",
        usage={"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20},
    )
    store = FakeStore()
    orchestrator = _pool_orchestrator(
        store,
        factory,
        FakeSandbox([_ok()]),
        limits=LimitsConfig(max_tokens_per_task=10),
        decision_models={"risk_provider": risk_model},
        agents_config=_risk_agents_config(),
        pause_manager=FakePauseManager(),
    )
    outcome = await orchestrator.execute(_task(), _context(root))
    assert outcome.status == "paused"
    assert "token ceiling" in (outcome.detail or "")
    assert len(risk_model.calls) == 1
    assert factory.calls(MEDIUM_MODEL) == []
    assert outcome.payload["edits"]
    assert "token_ceiling" in [decision.point for decision in store.decisions]


@pytest.mark.asyncio
async def test_pool_primary_construction_failure_falls_back_to_independent_fallback(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.py").write_text("def build():\n    return 0\n", encoding="utf-8")

    class PrimaryUnavailableFactory:
        def __init__(self) -> None:
            self.inner = FakeModelFactory(
                {
                    IMPLEMENTER_MODEL: [AIMessage(content=_implementer_json(new_text="def build():\n    return 1\n"))],
                    HIGH_FALLBACK_MODEL: [AIMessage(content=_review_json("approve", "fallback ok"))],
                }
            )
            self.created: list[str] = []

        def __call__(self, model_id: str) -> Any:
            self.created.append(model_id)
            if model_id == HIGH_MODEL:
                raise RuntimeError("primary reviewer unavailable")
            return self.inner(model_id)

        def calls(self, model_id: str) -> list[Any]:
            return self.inner.calls(model_id)

    factory = PrimaryUnavailableFactory()
    store = FakeStore()
    orchestrator = _pool_orchestrator(
        store,
        factory,  # type: ignore[arg-type]
        FakeSandbox([_ok()]),
    )
    outcome = await orchestrator.execute(_task(), _context(root))
    assert outcome.status == "committed"
    review = outcome.payload["review"][0]
    assert review["reviewer_agent"] == "reviewer_high_fallback"
    assert review["fallback"] is True
    assert review["decision"] == "approve"
    assert len(factory.calls(HIGH_FALLBACK_MODEL)) == 1
    assert factory.calls(HIGH_MODEL) == []


@pytest.mark.asyncio
async def test_pool_disabled_mapping_diff_risk_binding_makes_zero_model_calls_and_no_precheck_pause(
    tmp_path: Path,
) -> None:
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.py").write_text("def build():\n    return 0\n", encoding="utf-8")
    factory = FakeModelFactory(
        {
            IMPLEMENTER_MODEL: [AIMessage(content=_implementer_json(new_text="def build():\n    return 1\n"))],
        }
    )
    risk_model = ChoiceRiskDecisionModel(value="low")

    def resolve(name: str) -> Any:
        if name != "diff_risk":
            return None
        return {"enabled": False, "model": "risk_provider"}

    store = FakeStore()
    orchestrator = _pool_orchestrator(
        store,
        factory,
        FakeSandbox([_ok()]),
        limits=LimitsConfig(max_llm_calls_per_task=1),
        decision_models={"risk_provider": risk_model},
        agents_config=SimpleNamespace(decisions=SimpleNamespace(resolve=resolve)),
        pause_manager=FakePauseManager(),
    )
    outcome = await orchestrator.execute(_task(), _context(root))
    assert outcome.status == "paused"
    assert "call ceiling" in (outcome.detail or "")
    assert risk_model.calls == []
    assert "diff_risk" in [decision.point for decision in store.decisions]
    assert factory.calls(HIGH_MODEL) == []
