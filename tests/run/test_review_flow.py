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
