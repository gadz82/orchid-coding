"""Orchestrator tests: one plan, bounded implement/apply/verify, no hidden calls.

Every external edge is a strict fake: a model call without a scripted response,
an unscripted sandbox command or a store operation the orchestrator was not
expected to make fails the test. The fakes also count calls, so the frugality
assertions observe the exact number of planner, implementer and verifier calls.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import PrivateAttr

from orchid_coding.agents import (
    CodingRole,
    CodingRoles,
    PromptParseError,
    parse_implementer_response,
    parse_planner_response,
)
from orchid_coding.config.schema import (
    DEFAULT_QUOTA_WINDOWS,
    ContextConfig,
    LimitsConfig,
    QuotaModelConfig,
)
from orchid_coding.context.assembler import AssembledPrompt, ContextAssembler, ContextManifest
from orchid_coding.context.budget import ContextBudget
from orchid_coding.edit.ir import EditResult, SymbolEdit
from orchid_coding.quota import QuotaLedger
from orchid_coding.run import (
    CancellationToken,
    CodingTaskSpec,
    NullBudgetCounter,
    RunContext,
    RunTask,
)
from orchid_coding.run.orchestrator import (
    CodingOrchestrator,
    PlanningError,
    TaskContext,
    WorktreeSymbolReader,
)
from orchid_coding.run.pause import (
    CodingApprovalRequest,
    PauseOutcome,
)
from orchid_coding.sandbox.base import (
    OrchidSandbox,
    SandboxCommandNotAllowedError,
)
from orchid_coding.sandbox.result import OrchidSandboxResult
from orchid_coding.store import (
    CodingApproval,
    CodingContextManifest,
    CodingDecision,
    CodingEdit,
    CodingRun,
    CodingUsage,
    OrchidCodingStore,
    UsageWindow,
)
from orchid_coding.symbols import SymbolEntry
from orchid_coding.workspace import OrchidWorkspace

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
RUN_ID = "run-1"
BASE_SHA = "a" * 40
BEFORE_SHA = "b" * 64
AFTER_SHA = "c" * 64
APPROVAL_ID = "approval-1"
PLANNER_MODEL = "planner-model"
IMPLEMENTER_MODEL = "implementer-model"
VERIFIER_MODEL = "verifier-model"


class FakeStore(OrchidCodingStore):
    """The store slice the orchestrator uses, with strict unexpected-call failures."""

    def __init__(self) -> None:
        self.runs: dict[str, CodingRun] = {
            RUN_ID: CodingRun(
                id=RUN_ID,
                goal="Add pagination",
                status="running",
                workspace_path="/fake/worktree",
                created_at=NOW.isoformat(),
                updated_at=NOW.isoformat(),
            )
        }
        self.manifests: list[CodingContextManifest] = []
        self.edits: list[CodingEdit] = []
        self.decisions: list[CodingDecision] = []
        self.usage: list[CodingUsage] = []
        self.approvals: dict[str, CodingApproval] = {}
        self.calls: list[str] = []

    async def open(self) -> None:
        pass

    async def close(self) -> None:
        pass

    async def get_run(self, run_id: str) -> CodingRun | None:
        self.calls.append("get_run")
        return self.runs.get(run_id)

    async def record_context_manifest(self, manifest: CodingContextManifest) -> CodingContextManifest:
        self.calls.append("record_context_manifest")
        assert manifest.id and manifest.run_id
        self.manifests.append(manifest)
        return manifest

    async def list_context_manifests(self, run_id: str) -> list[CodingContextManifest]:
        self.calls.append("list_context_manifests")
        return [manifest for manifest in self.manifests if manifest.run_id == run_id]

    async def record_edit(self, edit: CodingEdit) -> CodingEdit:
        self.calls.append("record_edit")
        self.edits.append(edit)
        return edit

    async def list_edits(self, run_id: str) -> list[CodingEdit]:
        self.calls.append("list_edits")
        return [edit for edit in self.edits if edit.run_id == run_id]

    async def record_decision(self, decision: CodingDecision) -> CodingDecision:
        self.calls.append("record_decision")
        self.decisions.append(decision)
        return decision

    async def list_decisions(self, run_id: str) -> list[CodingDecision]:
        self.calls.append("list_decisions")
        return [decision for decision in self.decisions if decision.run_id == run_id]

    async def record_usage(self, usage: CodingUsage) -> CodingUsage:
        self.calls.append("record_usage")
        self.usage.append(usage)
        return usage

    async def usage_windows(self, *, run_id: str | None = None) -> list[UsageWindow]:
        self.calls.append("usage_windows")
        grouped: dict[tuple[str, str, str], list[CodingUsage]] = {}
        for row in self.usage:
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

    async def create_approval(self, approval: CodingApproval) -> CodingApproval:
        self.calls.append("create_approval")
        self.approvals[approval.id] = approval
        return approval

    async def get_pending_approval(self, run_id: str) -> CodingApproval | None:
        self.calls.append("get_pending_approval")
        pending = [item for item in self.approvals.values() if item.run_id == run_id and item.decided_at is None]
        return pending[-1] if pending else None

    async def list_approvals(self, run_id: str) -> list[CodingApproval]:
        self.calls.append("list_approvals")
        return [item for item in self.approvals.values() if item.run_id == run_id]


_UNUSED_STORE_METHODS = (
    "create_run",
    "update_run",
    "list_runs",
    "create_task",
    "update_task",
    "list_tasks",
    "decide_approval",
    "mark_resume_requested",
    "find_unresumed_approvals",
    "get_symbol_cache",
    "put_symbol_cache",
    "write_heartbeat",
    "latest_heartbeat",
    "bind_job",
    "get_job_binding",
    "create_session",
    "update_session",
    "list_sessions",
    "record_host_tool_invocation",
    "list_host_tool_invocations",
)


def _make_unused(method_name: str):
    async def method(self: FakeStore, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"unexpected store call: {method_name}")

    return method


for _name in _UNUSED_STORE_METHODS:
    setattr(FakeStore, _name, _make_unused(_name))
FakeStore.__abstractmethods__ = frozenset()


class FakeClock:
    def __init__(self, now: datetime = NOW) -> None:
        self._now = now

    def now(self) -> datetime:
        return self._now


class ScriptedChatModel(BaseChatModel):
    """A model with one scripted response per call and a recorded message log."""

    _model_id: str = PrivateAttr()
    _responses: list[Any] = PrivateAttr(default_factory=list)
    _calls: list[list[BaseMessage]] = PrivateAttr(default_factory=list)

    def __init__(self, model_id: str, responses: Sequence[Any]) -> None:
        super().__init__()
        self._model_id = model_id
        self._responses = list(responses)
        self._calls = []

    @property
    def model_id(self) -> str:
        return self._model_id

    @property
    def calls(self) -> list[list[BaseMessage]]:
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
        raise AssertionError(f"sync model call for {self._model_id}; these tests use ainvoke")

    async def _agenerate(
        self,
        messages: Any,
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        self._calls.append(list(messages))
        if not self._responses:
            raise AssertionError(f"unexpected model call for {self._model_id}")
        response = self._responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return ChatResult(generations=[ChatGeneration(message=response)])


class FakeModelFactory:
    """Build one scripted model per model id and keep the observed call log."""

    def __init__(self, scripts: Mapping[str, Sequence[Any]] | None = None) -> None:
        self.scripts = {model: list(responses) for model, responses in (scripts or {}).items()}
        self.models: dict[str, ScriptedChatModel] = {}
        self.created: list[str] = []

    def __call__(self, model_id: str) -> BaseChatModel:
        self.created.append(model_id)
        if model_id not in self.models:
            self.models[model_id] = ScriptedChatModel(model_id, self.scripts.get(model_id, []))
        return self.models[model_id]

    def calls(self, model_id: str) -> list[list[BaseMessage]]:
        model = self.models.get(model_id)
        return list(model.calls) if model is not None else []

    def total_calls(self) -> int:
        return sum(len(model.calls) for model in self.models.values())


class FakeSandbox(OrchidSandbox):
    """A strict scripted sandbox; an unscripted command is a test failure."""

    def __init__(self, results: Sequence[Any] | None = None) -> None:
        self.results = list(results or [])
        self.calls: list[tuple[list[str], float | None]] = []
        self.starts = 0
        self.disposals = 0

    async def start(self) -> None:
        self.starts += 1

    async def execute(self, argv: Sequence[str], *, timeout: float | None = None) -> OrchidSandboxResult:
        self.calls.append((list(argv), timeout))
        if not self.results:
            raise AssertionError("unexpected sandbox command")
        result = self.results.pop(0)
        if isinstance(result, BaseException):
            raise result
        return result

    async def read_text(self, path: str) -> str:
        raise AssertionError("unexpected sandbox read_text")

    async def write_text(self, path: str, content: str) -> None:
        raise AssertionError("unexpected sandbox write_text")

    async def dispose(self) -> None:
        self.disposals += 1


class FakePauseManager:
    """Record the rich approval request and return a deterministic approval."""

    def __init__(self, *, remembered: bool = False, error: BaseException | None = None) -> None:
        self.requests: list[tuple[CodingRun, CodingApprovalRequest]] = []
        self.remembered = remembered
        self.error = error

    async def pause(self, run: CodingRun, request: CodingApprovalRequest) -> PauseOutcome:
        self.requests.append((run, request))
        if self.error is not None:
            raise self.error
        if self.remembered and request.remember_suppressible:
            return PauseOutcome(required=False, remembered=True)
        approval = CodingApproval(
            id=APPROVAL_ID,
            run_id=request.run_id,
            task_id=request.task_id,
            kind=request.kind,
            request={"summary": request.summary},
            created_at=NOW.isoformat(),
        )
        return PauseOutcome(required=True, approval=approval, request=request)


class FakeApplier:
    """Record every proposed edit and return a scripted or successful result."""

    def __init__(self, results: Sequence[Any] | None = None) -> None:
        self.results = list(results or [])
        self.applied: list[SymbolEdit] = []

    def apply(self, edit: SymbolEdit) -> EditResult:
        self.applied.append(edit)
        if self.results:
            result = self.results.pop(0)
            if isinstance(result, BaseException):
                raise result
            return result
        return EditResult(
            ok=True,
            file=edit.anchor.file,
            symbol=edit.anchor.symbol,
            resolved_by="python",
            applied_sha=AFTER_SHA,
            before_sha=BEFORE_SHA,
        )


class FakeApplierFactory:
    def __init__(self, applier: FakeApplier | None = None) -> None:
        self.applier = applier or FakeApplier()
        self.roots: list[Path] = []

    def __call__(self, root: Path) -> FakeApplier:
        self.roots.append(root)
        return self.applier


class FakeAssembler:
    """A minimal assembler with a fixed manifest and a record of its calls."""

    def __init__(self, prompt: AssembledPrompt) -> None:
        self.prompt = prompt
        self.calls: list[Mapping[str, Any]] = []

    def assemble(self, **kwargs: Any) -> AssembledPrompt:
        self.calls.append(kwargs)
        return self.prompt


def _real_assembler(_root: Path) -> ContextAssembler:
    return ContextAssembler(budget=ContextBudget.from_config(ContextConfig(total_tokens=10_000)))


def _roles() -> CodingRoles:
    return CodingRoles(
        planner=CodingRole(
            name="planner",
            agent="planner-agent",
            model=PLANNER_MODEL,
            prompt="You are the planner.",
        ),
        implementer=CodingRole(
            name="implementer",
            agent="implementer-agent",
            model=IMPLEMENTER_MODEL,
            prompt="You are the implementer.",
        ),
        verifier=CodingRole(
            name="verifier",
            agent="verifier-agent",
            model=VERIFIER_MODEL,
            prompt="You are the verifier.",
        ),
    )


def _workspace(root: Path) -> OrchidWorkspace:
    return OrchidWorkspace(
        root=root,
        repository=root,
        base_ref="main",
        base_sha=BASE_SHA,
        branch="orchid-coding/run-1",
        run_id=RUN_ID,
    )


def _context(root: Path) -> RunContext:
    return RunContext(
        run_id=RUN_ID,
        request=CodingTaskSpec(
            goal="Add pagination",
            acceptance=("pytest -q",),
            target_paths=("src/app.py",),
        ),
        workspace=_workspace(root),
        deadline_at=NOW + timedelta(minutes=10),
        cancellation=CancellationToken(),
        cancel_poll_seconds=0.01,
        budget=NullBudgetCounter(),
    )


def _task(
    sequence: int = 1,
    *,
    acceptance: tuple[str, ...] = ("pytest -q",),
    goal: str = "add pagination",
) -> RunTask:
    return RunTask.create(
        task_id=f"{RUN_ID}-task-{sequence:03d}",
        run_id=RUN_ID,
        sequence=sequence,
        goal=goal,
        acceptance=acceptance,
        target_paths=("src/app.py",),
        created_at=NOW,
    ).plan(at=NOW)


def _orchestrator(
    store: FakeStore,
    factory: FakeModelFactory,
    sandbox: FakeSandbox,
    *,
    limits: LimitsConfig | None = None,
    pause_manager: FakePauseManager | None = None,
    ledger: QuotaLedger | None = None,
    applier_factory: FakeApplierFactory | None = None,
    assembler_factory: Any = _real_assembler,
    context_factory: Any = None,
) -> CodingOrchestrator:
    return CodingOrchestrator(
        roles=_roles(),
        model_factory=factory,
        store=store,
        sandbox=sandbox,
        applier_factory=applier_factory or FakeApplierFactory(),
        pause_manager=pause_manager,
        ledger=ledger,
        limits=limits or LimitsConfig(),
        clock=FakeClock(),
        assembler_factory=None if context_factory is not None else assembler_factory,
        context_factory=context_factory,
    )


def _planner_json(*goals: str) -> str:
    return json.dumps(
        {
            "tasks": [
                {
                    "goal": goal,
                    "acceptance": ["pytest -q"],
                    "target_paths": ["src/app.py"],
                    "constraints": [],
                    "depends_on": [],
                }
                for goal in goals
            ]
        }
    )


def _implementer_json(symbol: str = "build", *, new_text: str = "def build():\n    return 1\n") -> str:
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
                    "new_text": new_text,
                    "rationale": "test edit",
                }
            ]
        }
    )


def _ok(stdout: str = "ok") -> OrchidSandboxResult:
    return OrchidSandboxResult(exit_code=0, stdout=stdout, stderr="", duration_ms=1)


def _fail(stderr: str = "boom") -> OrchidSandboxResult:
    return OrchidSandboxResult(exit_code=1, stdout="", stderr=stderr, duration_ms=1)


def _timeout() -> OrchidSandboxResult:
    return OrchidSandboxResult(exit_code=124, stdout="", stderr="timed out", duration_ms=600_000, timed_out=True)


def _message_content(message: BaseMessage) -> str:
    return str(message.content)


# ── Planning ──────────────────────────────────────────────────────────────


async def test_plan_makes_one_call_and_returns_ordered_specs(tmp_path: Path) -> None:
    store = FakeStore()
    factory = FakeModelFactory({PLANNER_MODEL: [AIMessage(content=_planner_json("first", "second"))]})
    orchestrator = _orchestrator(store, factory, FakeSandbox())

    specs = await orchestrator.plan(_context(tmp_path))

    assert [spec.goal for spec in specs] == ["first", "second"]
    assert [spec.acceptance for spec in specs] == [("pytest -q",), ("pytest -q",)]
    assert len(factory.calls(PLANNER_MODEL)) == 1
    assert factory.created == [PLANNER_MODEL]
    assert factory.total_calls() == 1
    assert store.calls == []


async def test_plan_fences_and_prose_are_understood(tmp_path: Path) -> None:
    response = "Here is the plan:\n```json\n" + _planner_json("only") + "\n```\nDone."
    factory = FakeModelFactory({PLANNER_MODEL: [AIMessage(content=response)]})
    orchestrator = _orchestrator(FakeStore(), factory, FakeSandbox())

    specs = await orchestrator.plan(_context(tmp_path))

    assert [spec.goal for spec in specs] == ["only"]


async def test_an_invalid_planner_response_is_a_planning_error(tmp_path: Path) -> None:
    factory = FakeModelFactory({PLANNER_MODEL: [AIMessage(content="not json at all")]})
    orchestrator = _orchestrator(FakeStore(), factory, FakeSandbox())

    with pytest.raises(PlanningError) as caught:
        await orchestrator.plan(_context(tmp_path))

    assert caught.value.code == "planning_failed"
    assert len(factory.calls(PLANNER_MODEL)) == 1


async def test_a_planner_exception_is_a_planning_error(tmp_path: Path) -> None:
    factory = FakeModelFactory({PLANNER_MODEL: [RuntimeError("provider down")]})
    orchestrator = _orchestrator(FakeStore(), factory, FakeSandbox())

    with pytest.raises(PlanningError) as caught:
        await orchestrator.plan(_context(tmp_path))

    assert "provider down" in str(caught.value)


def test_planner_parser_rejects_an_empty_plan() -> None:
    with pytest.raises(PromptParseError) as caught:
        parse_planner_response('{"tasks": []}')

    assert caught.value.code == "empty_plan"


def test_implementer_parser_rejects_an_escaping_anchor() -> None:
    response = json.dumps(
        {
            "edits": [
                {
                    "anchor": {"file": "../escape.py", "symbol": "build", "kind": "function"},
                    "op": "replace",
                    "new_text": "def build():\n    pass\n",
                }
            ]
        }
    )

    with pytest.raises(PromptParseError) as caught:
        parse_implementer_response(response)

    assert caught.value.code == "invalid_anchor"


def test_implementer_parser_rejects_an_empty_edit_list() -> None:
    with pytest.raises(PromptParseError) as caught:
        parse_implementer_response('{"edits": []}')

    assert caught.value.code == "empty_edits"


# ── Execution, context and journal ────────────────────────────────────────


async def test_n_tasks_use_one_plan_and_no_per_task_replanning(tmp_path: Path) -> None:
    store = FakeStore()
    factory = FakeModelFactory(
        {
            PLANNER_MODEL: [AIMessage(content=_planner_json("one", "two", "three"))],
            IMPLEMENTER_MODEL: [
                AIMessage(content=_implementer_json(new_text="def one():\n    return 1\n")),
                AIMessage(content=_implementer_json(new_text="def two():\n    return 2\n")),
                AIMessage(content=_implementer_json(new_text="def three():\n    return 3\n")),
            ],
        }
    )
    sandbox = FakeSandbox([_ok(), _ok(), _ok()])
    orchestrator = _orchestrator(store, factory, sandbox)
    context = _context(tmp_path)

    specs = await orchestrator.plan(context)
    outcomes = []
    task_ids: list[str] = []
    for sequence, spec in enumerate(specs, start=1):
        task = _task(sequence, acceptance=spec.acceptance, goal=spec.goal)
        task_ids.append(task.id)
        outcomes.append(await orchestrator.execute(task, context))

    assert [outcome.status for outcome in outcomes] == ["committed", "committed", "committed"]
    assert len(factory.calls(PLANNER_MODEL)) == 1
    assert len(factory.calls(IMPLEMENTER_MODEL)) == 3
    assert factory.calls(VERIFIER_MODEL) == []
    assert factory.total_calls() == 4
    assert len(sandbox.calls) == 3
    assert sandbox.starts == 1
    assert len(store.manifests) == 3
    assert len(store.edits) == 3
    assert store.decisions == []

    for outcome in outcomes:
        assert outcome.verifier_verdict == "pass"
        assert outcome.payload["attempts"] == 1
        assert outcome.payload["failure_class"] is None
        assert outcome.payload["edits"][0]["anchor"]["file"] == "src/app.py"
        assert outcome.payload["edits"][0]["before_hash"] == BEFORE_SHA
        assert outcome.payload["edits"][0]["after_hash"] == AFTER_SHA
        assert outcome.payload["verifier"][0]["exit_code"] == 0
        assert outcome.payload["verifier"][0]["argv"] == ["pytest", "-q"]
    assert {manifest.task_id for manifest in store.manifests} == set(task_ids)
    assert {manifest.created_at for manifest in store.manifests} == {NOW.isoformat()}
    assert all(manifest.segment_tokens["task"] > 0 for manifest in store.manifests)
    assert all("partial" not in manifest.segment_tokens for manifest in store.manifests)
    assert {edit.author for edit in store.edits} == {"agent"}
    assert all(edit.applied_at == NOW.isoformat() for edit in store.edits)
    assert all(edit.op == "replace" for edit in store.edits)
    assert all(edit.before_hash == BEFORE_SHA and edit.after_hash == AFTER_SHA for edit in store.edits)


async def test_context_manifest_fields_are_selected_not_splatted(tmp_path: Path) -> None:
    included = ({"kind": "symbol", "path": "src/app.py", "qualname": "build", "tokens": 7},)
    dropped = ({"kind": "symbol", "path": "src/other.py", "qualname": "helper", "reason": "budget"},)
    prompt = AssembledPrompt(
        text="assembled context",
        manifest=ContextManifest(
            included=included,
            dropped=dropped,
            segment_tokens={"task": 3, "symbols": 7},
        ),
    )
    assembler = FakeAssembler(prompt)
    store = FakeStore()
    factory = FakeModelFactory({IMPLEMENTER_MODEL: [AIMessage(content=_implementer_json())]})
    orchestrator = _orchestrator(
        store,
        factory,
        FakeSandbox([_ok()]),
        context_factory=lambda _root: TaskContext(assembler=assembler),  # type: ignore[arg-type]
    )

    outcome = await orchestrator.execute(_task(), _context(tmp_path))

    assert outcome.status == "committed"
    manifest = store.manifests[0]
    assert manifest.included == included
    assert manifest.dropped == dropped
    assert manifest.segment_tokens == {"task": 3, "symbols": 7}
    assert not hasattr(manifest, "partial")


async def test_a_failing_verifier_retries_with_the_failure_as_feedback(tmp_path: Path) -> None:
    store = FakeStore()
    factory = FakeModelFactory(
        {
            IMPLEMENTER_MODEL: [
                AIMessage(content=_implementer_json(new_text="def build():\n    return 1\n")),
                AIMessage(content=_implementer_json(new_text="def build():\n    return 2\n")),
            ]
        }
    )
    sandbox = FakeSandbox([_fail("assertion failed: expected 2"), _ok()])
    pause_manager = FakePauseManager()
    orchestrator = _orchestrator(store, factory, sandbox, pause_manager=pause_manager)

    outcome = await orchestrator.execute(_task(), _context(tmp_path))

    assert outcome.status == "committed"
    assert len(factory.calls(IMPLEMENTER_MODEL)) == 2
    assert len(sandbox.calls) == 2
    assert len(store.manifests) == 2
    assert len(store.edits) == 2
    assert [decision.point for decision in store.decisions] == ["verify_retry"]
    decision = store.decisions[0]
    assert decision.provider == "(rule)"
    assert decision.latency_ms == 0
    payload = json.loads(decision.outcome)
    assert payload["failure_class"] == "verifier_failed"
    second_prompt = _message_content(factory.calls(IMPLEMENTER_MODEL)[1][1])
    assert "assertion failed: expected 2" in second_prompt
    assert pause_manager.requests == []
    assert outcome.payload["verifier"][0]["exit_code"] == 0


async def test_an_invalid_edit_feeds_back_to_the_implementer(tmp_path: Path) -> None:
    store = FakeStore()
    factory = FakeModelFactory(
        {
            IMPLEMENTER_MODEL: [
                AIMessage(content="not a JSON edit response"),
                AIMessage(content=_implementer_json()),
            ]
        }
    )
    orchestrator = _orchestrator(store, factory, FakeSandbox([_ok()]))

    outcome = await orchestrator.execute(_task(), _context(tmp_path))

    assert outcome.status == "committed"
    assert len(factory.calls(IMPLEMENTER_MODEL)) == 2
    assert len(store.edits) == 1
    assert [decision.point for decision in store.decisions] == ["verify_retry"]
    assert json.loads(store.decisions[0].outcome)["failure_class"] == "invalid_edit"
    second_prompt = _message_content(factory.calls(IMPLEMENTER_MODEL)[1][1])
    assert "invalid_edit" in second_prompt


async def test_the_same_failure_class_twice_pauses_without_a_third_call(tmp_path: Path) -> None:
    store = FakeStore()
    factory = FakeModelFactory(
        {
            IMPLEMENTER_MODEL: [
                AIMessage(content=_implementer_json(new_text="def build():\n    return 1\n")),
                AIMessage(content=_implementer_json(new_text="def build():\n    return 2\n")),
                AIMessage(content=_implementer_json(new_text="def build():\n    return 3\n")),
            ]
        }
    )
    sandbox = FakeSandbox([_fail("first"), _fail("second"), _ok()])
    pause_manager = FakePauseManager()
    orchestrator = _orchestrator(
        store,
        factory,
        sandbox,
        pause_manager=pause_manager,
        limits=LimitsConfig(max_attempts_per_task=5),
    )

    outcome = await orchestrator.execute(_task(), _context(tmp_path))

    assert outcome.status == "paused"
    assert outcome.approval_id == APPROVAL_ID
    assert outcome.verifier_verdict == "fail"
    assert "repeated" in (outcome.detail or "")
    assert len(factory.calls(IMPLEMENTER_MODEL)) == 2
    assert len(sandbox.calls) == 2
    assert [decision.point for decision in store.decisions] == ["verify_retry", "failure_repeated"]
    run, request = pause_manager.requests[0]
    assert run.id == RUN_ID
    assert request.task_id == _task().id
    assert request.kind == "edit"
    assert request.risk == "high"
    assert request.edits
    assert "failure_repeated" in request.summary
    assert outcome.payload["failure_class"] == "failure_repeated"
    assert len(outcome.payload["edits"]) == 2


async def test_attempts_exhausted_pauses_with_a_rich_approval(tmp_path: Path) -> None:
    store = FakeStore()
    factory = FakeModelFactory(
        {
            IMPLEMENTER_MODEL: [
                AIMessage(content=_implementer_json(new_text="def build():\n    return 1\n")),
                AIMessage(content=_implementer_json(new_text="def build():\n    return 2\n")),
                AIMessage(content=_implementer_json(new_text="def build():\n    return 3\n")),
            ]
        }
    )
    sandbox = FakeSandbox([_fail("wrong"), _timeout(), _ok()])
    pause_manager = FakePauseManager()
    orchestrator = _orchestrator(
        store,
        factory,
        sandbox,
        pause_manager=pause_manager,
        limits=LimitsConfig(max_attempts_per_task=2),
    )

    outcome = await orchestrator.execute(_task(), _context(tmp_path))

    assert outcome.status == "paused"
    assert outcome.approval_id == APPROVAL_ID
    assert outcome.verifier_verdict == "timeout"
    assert "attempt ceiling" in (outcome.detail or "")
    assert len(factory.calls(IMPLEMENTER_MODEL)) == 2
    assert [decision.point for decision in store.decisions] == ["verify_retry", "attempts_exhausted"]
    request = pause_manager.requests[0][1]
    assert request.kind == "edit"
    assert request.edits
    assert outcome.payload["failure_class"] == "attempts_exhausted"
    assert [run["timed_out"] for run in outcome.payload["verifier"]] == [True]


async def test_spec_gap_without_an_acceptance_command_pauses_before_a_call(tmp_path: Path) -> None:
    store = FakeStore()
    factory = FakeModelFactory({})
    sandbox = FakeSandbox()
    pause_manager = FakePauseManager()
    orchestrator = _orchestrator(store, factory, sandbox, pause_manager=pause_manager)

    outcome = await orchestrator.execute(_task(acceptance=()), _context(tmp_path))

    assert outcome.status == "paused"
    assert outcome.approval_id == APPROVAL_ID
    assert "no acceptance command" in (outcome.detail or "")
    assert factory.total_calls() == 0
    assert sandbox.calls == []
    assert sandbox.starts == 0
    assert [decision.point for decision in store.decisions] == ["spec_gap"]
    assert pause_manager.requests[0][1].kind == "command"


async def test_a_disallowed_acceptance_command_is_a_spec_gap_after_one_call(tmp_path: Path) -> None:
    store = FakeStore()
    factory = FakeModelFactory({IMPLEMENTER_MODEL: [AIMessage(content=_implementer_json())]})
    sandbox = FakeSandbox([SandboxCommandNotAllowedError("pytest is not allowlisted")])
    pause_manager = FakePauseManager()
    orchestrator = _orchestrator(store, factory, sandbox, pause_manager=pause_manager)

    outcome = await orchestrator.execute(_task(), _context(tmp_path))

    assert outcome.status == "paused"
    assert "not allowed" in (outcome.detail or "")
    assert len(factory.calls(IMPLEMENTER_MODEL)) == 1
    assert [decision.point for decision in store.decisions] == ["spec_gap"]
    assert pause_manager.requests[0][1].kind == "command"


async def test_the_edit_round_ceiling_pauses_before_any_edit_is_applied(tmp_path: Path) -> None:
    store = FakeStore()
    two_edits = json.dumps(
        {
            "edits": [
                {
                    "anchor": {"file": "src/app.py", "symbol": "one", "kind": "function"},
                    "op": "replace",
                    "new_text": "def one():\n    pass\n",
                },
                {
                    "anchor": {"file": "src/app.py", "symbol": "two", "kind": "function"},
                    "op": "replace",
                    "new_text": "def two():\n    pass\n",
                },
            ]
        }
    )
    factory = FakeModelFactory({IMPLEMENTER_MODEL: [AIMessage(content=two_edits)]})
    applier_factory = FakeApplierFactory()
    pause_manager = FakePauseManager()
    orchestrator = _orchestrator(
        store,
        factory,
        FakeSandbox(),
        pause_manager=pause_manager,
        applier_factory=applier_factory,
        limits=LimitsConfig(max_edit_rounds_per_task=1),
    )

    outcome = await orchestrator.execute(_task(), _context(tmp_path))

    assert outcome.status == "paused"
    assert "edit ceiling" in (outcome.detail or "")
    assert applier_factory.applier.applied == []
    assert store.edits == []
    assert [decision.point for decision in store.decisions] == ["edit_ceiling"]


async def test_the_token_ceiling_pauses_before_the_next_call(tmp_path: Path) -> None:
    store = FakeStore()
    factory = FakeModelFactory(
        {
            IMPLEMENTER_MODEL: [
                AIMessage(content=_implementer_json()),
                AIMessage(content=_implementer_json()),
            ]
        }
    )
    pause_manager = FakePauseManager()
    orchestrator = _orchestrator(
        store,
        factory,
        FakeSandbox([_fail()]),
        pause_manager=pause_manager,
        limits=LimitsConfig(max_tokens_per_task=10),
    )

    outcome = await orchestrator.execute(_task(), _context(tmp_path))

    assert outcome.status == "paused"
    assert "token ceiling" in (outcome.detail or "")
    assert len(factory.calls(IMPLEMENTER_MODEL)) == 1
    assert [decision.point for decision in store.decisions] == ["verify_retry", "token_ceiling"]


async def test_the_call_ceiling_pauses_with_the_counted_model(tmp_path: Path) -> None:
    store = FakeStore()
    factory = FakeModelFactory(
        {
            PLANNER_MODEL: [AIMessage(content=_planner_json("one"))],
            IMPLEMENTER_MODEL: [
                AIMessage(content=_implementer_json()),
                AIMessage(content=_implementer_json()),
            ],
        }
    )
    ledger = QuotaLedger(
        store,
        models={
            PLANNER_MODEL: QuotaModelConfig(role="complex", limits={"month": 1_000_000}),
            IMPLEMENTER_MODEL: QuotaModelConfig(role="bulk", limits={"month": 1_000_000}),
        },
        windows=DEFAULT_QUOTA_WINDOWS,
        clock=FakeClock(),
    )
    pause_manager = FakePauseManager()
    orchestrator = _orchestrator(
        store,
        factory,
        FakeSandbox([_fail()]),
        pause_manager=pause_manager,
        ledger=ledger,
        limits=LimitsConfig(max_llm_calls_per_task=1, max_attempts_per_task=3),
    )
    context = _context(tmp_path)
    specs = await orchestrator.plan(context)

    outcome = await orchestrator.execute(_task(acceptance=specs[0].acceptance), context)

    assert outcome.status == "paused"
    assert "call ceiling" in (outcome.detail or "")
    assert len(factory.calls(PLANNER_MODEL)) == 1
    assert len(factory.calls(IMPLEMENTER_MODEL)) == 1
    assert [decision.point for decision in store.decisions] == ["verify_retry", "call_ceiling"]
    assert {row.role for row in store.usage} == {"planner", "implementer"}
    assert not any(row.model == VERIFIER_MODEL for row in store.usage)


async def test_the_call_ceiling_is_enforced_without_a_ledger(tmp_path: Path) -> None:
    store = FakeStore()
    factory = FakeModelFactory(
        {
            IMPLEMENTER_MODEL: [
                AIMessage(content=_implementer_json()),
                AIMessage(content=_implementer_json()),
            ]
        }
    )
    pause_manager = FakePauseManager()
    orchestrator = _orchestrator(
        store,
        factory,
        FakeSandbox([_fail()]),
        pause_manager=pause_manager,
        limits=LimitsConfig(max_llm_calls_per_task=1, max_attempts_per_task=3),
    )

    outcome = await orchestrator.execute(_task(), _context(tmp_path))

    assert outcome.status == "paused"
    assert "call ceiling" in (outcome.detail or "")
    assert len(factory.calls(IMPLEMENTER_MODEL)) == 1
    assert [decision.point for decision in store.decisions] == ["verify_retry", "call_ceiling"]


async def test_a_pause_manager_failure_still_returns_a_paused_outcome(tmp_path: Path) -> None:
    store = FakeStore()
    factory = FakeModelFactory({IMPLEMENTER_MODEL: [AIMessage(content=_implementer_json())]})
    pause_manager = FakePauseManager(error=RuntimeError("approval store down"))
    orchestrator = _orchestrator(
        store,
        factory,
        FakeSandbox([_fail()]),
        pause_manager=pause_manager,
        limits=LimitsConfig(max_attempts_per_task=1),
    )

    outcome = await orchestrator.execute(_task(), _context(tmp_path))

    assert outcome.status == "paused"
    assert outcome.approval_id is None
    assert "approval store down" in (outcome.detail or "")


async def test_a_remembered_approval_does_not_suppress_an_escalation(tmp_path: Path) -> None:
    store = FakeStore()
    factory = FakeModelFactory({IMPLEMENTER_MODEL: [AIMessage(content=_implementer_json())]})
    pause_manager = FakePauseManager(remembered=True)
    orchestrator = _orchestrator(
        store,
        factory,
        FakeSandbox([_fail()]),
        pause_manager=pause_manager,
        limits=LimitsConfig(max_attempts_per_task=1),
    )

    outcome = await orchestrator.execute(_task(), _context(tmp_path))

    assert outcome.status == "paused"
    assert outcome.approval_id == APPROVAL_ID
    assert "remembered" not in (outcome.detail or "")
    assert pause_manager.requests[0][1].remember_suppressible is False


def test_the_worktree_reader_refuses_a_stale_end_lineno(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("line1\nline2\n", encoding="utf-8")
    symbol = SymbolEntry(
        path="a.py",
        qualname="f",
        kind="function",
        lineno=1,
        end_lineno=10,
        signature="def f()",
        resolved_by="python",
    )

    with pytest.raises(ValueError, match="outside the file"):
        WorktreeSymbolReader(tmp_path).read(symbol)


async def test_dispose_is_idempotent(tmp_path: Path) -> None:
    sandbox = FakeSandbox()
    orchestrator = _orchestrator(FakeStore(), FakeModelFactory({}), sandbox)

    await orchestrator.dispose()
    await orchestrator.dispose()

    assert sandbox.disposals == 1
