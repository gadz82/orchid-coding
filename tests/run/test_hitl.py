"""HITL pause, rich decisions, remember and resume."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio

from orchid_coding.edit.ir import SymbolAnchor, SymbolEdit
from orchid_coding.run.pause import (
    ApprovalConflictError,
    ApprovalInvalidError,
    ApprovalNotFoundError,
    ApprovalPendingError,
    ApprovalResumeError,
    CodingApprovalDecision,
    CodingApprovalRequest,
    PauseManager,
)
from orchid_coding.run.session import (
    CodingRunResult,
    OrchidCodingRun,
    PauseRequested,
    TaskOutcome,
    WorkspaceSnapshot,
)
from orchid_coding.run.task import CodingTaskSpec
from orchid_coding.store import CodingApproval, CodingRun, OrchidSQLiteCodingStore
from orchid_coding.workspace.workspace import OrchidWorkspace

NOW = datetime(2026, 12, 11, 9, 0, tzinfo=UTC)
BASE_SHA = "a" * 64
HEAD_SHA = "b" * 64
DIFF = "diff --git a/src/app.py b/src/app.py\n"


class FakeClock:
    def now(self) -> datetime:
        return NOW


class FakeResumer:
    """Records resume calls and returns a completed run result."""

    def __init__(self) -> None:
        self.calls: list[str | None] = []

    async def resume(self, *, feedback: str | None = None) -> CodingRunResult:
        self.calls.append(feedback)
        return CodingRunResult(
            run_id="run-1",
            status="completed",
            branch="feat/run-1",
            base_sha=BASE_SHA,
            head_sha=HEAD_SHA,
            tasks=(),
        )


class ResumerBox:
    """A late-bound resumer factory; the session needs the manager and vice versa."""

    def __init__(self) -> None:
        self.session: Any = None
        self.ids: list[str] = []

    def __call__(self, run_id: str) -> Any:
        self.ids.append(run_id)
        return self.session


class FakeWorkspace:
    def __init__(self) -> None:
        self.loaded: list[str] = []
        self.disposed: list[OrchidWorkspace] = []

    def create(self, run_id: str) -> OrchidWorkspace:
        return self._handle(run_id)

    def load(self, run: CodingRun) -> OrchidWorkspace:
        self.loaded.append(run.id)
        return self._handle(run.id, run)

    def snapshot(self, workspace: OrchidWorkspace) -> WorkspaceSnapshot:
        return WorkspaceSnapshot(diff=DIFF, head_sha=HEAD_SHA)

    def dispose(self, workspace: OrchidWorkspace) -> None:
        self.disposed.append(workspace)

    @staticmethod
    def _handle(run_id: str, run: CodingRun | None = None) -> OrchidWorkspace:
        return OrchidWorkspace(
            root=Path(f"/fake/worktrees/{run_id}"),
            repository=Path("/fake/repository"),
            base_ref=(run.base_ref if run and run.base_ref else "main"),
            base_sha=(run.base_sha if run and run.base_sha else BASE_SHA),
            branch=(run.branch if run and run.branch else f"feat/{run_id}"),
            run_id=run_id,
        )


class FakeExecutor:
    def __init__(self) -> None:
        self.calls: list[tuple[str, int, int, str | None]] = []
        self.contexts: list[Any] = []
        self.disposed = 0

    async def execute(self, task: Any, context: Any) -> TaskOutcome:
        self.calls.append((task.id, task.sequence, task.current_attempt_number or 0, context.feedback))
        self.contexts.append(context)
        return TaskOutcome.committed(verifier_verdict="pass")

    async def dispose(self) -> None:
        self.disposed += 1


class PausingExecutor(FakeExecutor):
    """Pauses once on the configured sequence through the PauseManager."""

    def __init__(self, store: OrchidSQLiteCodingStore, manager: PauseManager) -> None:
        super().__init__()
        self._store = store
        self._manager = manager
        self.paused = False

    async def execute(self, task: Any, context: Any) -> TaskOutcome:
        if task.sequence == 2 and not self.paused:
            self.paused = True
            self.calls.append((task.id, task.sequence, task.current_attempt_number or 0, context.feedback))
            run = await self._store.get_run(task.run_id)
            assert run is not None
            outcome = await self._manager.pause(
                run,
                CodingApprovalRequest(
                    run_id=run.id,
                    task_id=task.id,
                    kind="command",
                    summary="Approve the verification command",
                    diff=DIFF,
                    risk="medium",
                ),
            )
            assert outcome.approval is not None
            raise PauseRequested("approval required", approval_id=outcome.approval.id)
        return await super().execute(task, context)


class FakeEditResolver:
    def __init__(self, corrected: tuple[SymbolEdit, ...]) -> None:
        self.corrected = corrected
        self.calls: list[tuple[CodingApprovalRequest, CodingApprovalDecision]] = []

    def rederive(
        self,
        request: CodingApprovalRequest,
        decision: CodingApprovalDecision,
    ) -> tuple[SymbolEdit, ...]:
        self.calls.append((request, decision))
        return self.corrected


class SingleEditResolver:
    """A resolver that violates the sequence contract."""

    def rederive(
        self,
        request: CodingApprovalRequest,
        decision: CodingApprovalDecision,
    ) -> SymbolEdit:
        return _edit()


@pytest_asyncio.fixture
async def store(tmp_path: Path) -> Any:
    coding_store = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    await coding_store.open()
    yield coding_store
    await coding_store.close()


def _anchor() -> SymbolAnchor:
    return SymbolAnchor(
        file="src/app.py",
        symbol="paginate",
        kind="function",
        occurrence=1,
        content_hash="c" * 64,
    )


def _edit(text: str = "def paginate():\n    return []\n") -> SymbolEdit:
    return SymbolEdit(anchor=_anchor(), op="replace", new_text=text, rationale="add pagination")


def _request(
    *,
    run_id: str = "run-1",
    task_id: str = "task-1",
    kind: str = "edit",
    edits: tuple[SymbolEdit, ...] | None = None,
    remember_suppressible: bool = True,
    path: str | None = None,
) -> CodingApprovalRequest:
    return CodingApprovalRequest(
        run_id=run_id,
        task_id=task_id,
        kind=kind,  # type: ignore[arg-type]
        summary="Change the pagination helper",
        diff=DIFF,
        edits=(_edit(),) if edits is None and kind == "edit" else tuple(edits or ()),
        risk="medium",
        remember_suppressible=remember_suppressible,
        path=path,
    )


async def _seed_run(
    store: OrchidSQLiteCodingStore,
    *,
    run_id: str = "run-1",
    status: str = "running",
) -> CodingRun:
    return await store.create_run(
        CodingRun(
            id=run_id,
            goal="Add pagination",
            status=status,
            workspace_path=f"/fake/worktrees/{run_id}",
            created_at=NOW.isoformat(),
            updated_at=NOW.isoformat(),
            base_ref="main",
            base_sha=BASE_SHA,
            branch=f"feat/{run_id}",
            started_at=NOW.isoformat(),
        )
    )


# ── Request persistence and the rich shape ────────────────────────────────


async def test_pause_persists_the_request_before_it_returns(store: OrchidSQLiteCodingStore) -> None:
    run = await _seed_run(store)
    manager = PauseManager(store, clock=FakeClock())

    outcome = await manager.pause(run, _request())

    assert outcome.required is True
    assert outcome.approval is not None
    pending = await store.get_pending_approval(run.id)
    assert pending is not None
    assert pending.id == outcome.approval.id
    assert pending.request["summary"] == "Change the pagination helper"
    assert pending.request["risk"] == "medium"
    assert pending.request["diff"] == DIFF
    signal = outcome.signal()
    assert signal.code == "pause_required"
    assert signal.approval_id == pending.id


async def test_pending_returns_the_rich_request_with_edits(store: OrchidSQLiteCodingStore) -> None:
    run = await _seed_run(store)
    manager = PauseManager(store, clock=FakeClock())

    await manager.pause(run, _request())
    pending = await manager.pending(run.id)

    assert pending is not None
    assert pending.kind == "edit"
    assert pending.risk == "medium"
    assert pending.edits == (_edit(),)
    assert pending.task_id == "task-1"


async def test_pending_is_none_without_a_request(store: OrchidSQLiteCodingStore) -> None:
    run = await _seed_run(store)
    manager = PauseManager(store, clock=FakeClock())

    assert await manager.pending(run.id) is None


async def test_pause_returns_the_existing_pending_request_instead_of_duplicating(
    store: OrchidSQLiteCodingStore,
) -> None:
    run = await _seed_run(store)
    manager = PauseManager(store, clock=FakeClock())

    first = await manager.pause(run, _request(kind="command"))
    second = await manager.pause(run, _request(kind="command"))

    assert first.approval is not None
    assert second.approval is not None
    assert second.approval.id == first.approval.id
    assert len(await store.list_approvals(run.id)) == 1


async def test_pause_refuses_a_different_pending_kind(store: OrchidSQLiteCodingStore) -> None:
    run = await _seed_run(store)
    manager = PauseManager(store, clock=FakeClock())
    await manager.pause(run, _request(kind="edit"))

    with pytest.raises(ApprovalConflictError, match="another approval is pending"):
        await manager.pause(run, _request(kind="command"))


async def test_pause_refuses_a_terminal_run(store: OrchidSQLiteCodingStore) -> None:
    run = await _seed_run(store, status="completed")
    manager = PauseManager(store, clock=FakeClock())

    with pytest.raises(ApprovalInvalidError, match="only an active run"):
        await manager.pause(run, _request(kind="command"))


async def test_agents_md_write_must_be_high_risk(store: OrchidSQLiteCodingStore) -> None:
    run = await _seed_run(store)
    manager = PauseManager(store, clock=FakeClock())

    def bound(**changes):
        base = _request(kind="agents_md_write", path="AGENTS.md")
        base = replace(
            base,
            risk="high",
            before_sha256="a" * 64,
            after_sha256="b" * 64,
            context_content="managed guidance",
        )
        return replace(base, **changes)

    with pytest.raises(ApprovalInvalidError, match="high-risk"):
        await manager.pause(run, bound(risk="medium"))

    with pytest.raises(ApprovalInvalidError, match="agents_md_write needs"):
        await manager.pause(run, replace(bound(before_sha256=None, after_sha256=None), path="AGENTS.md"))

    with pytest.raises(ApprovalInvalidError, match="context content"):
        await manager.pause(run, bound(context_content=None))

    outcome = await manager.pause(run, bound())
    assert outcome.required is True


# ── Decisions: idempotence, conflict, feedback and edits ─────────────────


async def test_approve_is_idempotent_and_resumes_once(store: OrchidSQLiteCodingStore) -> None:
    run = await _seed_run(store)
    resumer = FakeResumer()
    manager = PauseManager(store, clock=FakeClock(), resumer_factory=lambda run_id: resumer)
    outcome = await manager.pause(run, _request(kind="command"))
    assert outcome.approval is not None

    first = await manager.decide(run.id, outcome.approval.id, CodingApprovalDecision(decision="approve"))
    second = await manager.decide(run.id, outcome.approval.id, CodingApprovalDecision(decision="approve"))

    assert first.status == "decided"
    assert first.resumed is True
    assert first.run_result is not None
    assert first.run_result.status == "completed"
    assert second.status == "already_decided"
    assert second.resumed is False
    assert resumer.calls == [None]


async def test_the_idempotent_decision_reports_the_stored_decision(
    store: OrchidSQLiteCodingStore,
) -> None:
    run = await _seed_run(store)
    manager = PauseManager(store, clock=FakeClock())
    outcome = await manager.pause(run, _request(kind="command"))
    assert outcome.approval is not None
    await manager.decide(
        run.id,
        outcome.approval.id,
        CodingApprovalDecision(decision="reject", feedback="first", remember=True),
    )

    second = await manager.decide(
        run.id,
        outcome.approval.id,
        CodingApprovalDecision(decision="reject", feedback="second", remember=False),
    )

    assert second.status == "already_decided"
    assert second.decision.feedback == "first"
    assert second.decision.remember is True
    approvals = await store.list_approvals(run.id)
    assert approvals[0].feedback == "first"
    assert approvals[0].remember is True


async def test_reject_with_remember_does_not_suppress_the_next_request(
    store: OrchidSQLiteCodingStore,
) -> None:
    run = await _seed_run(store)
    manager = PauseManager(store, clock=FakeClock())
    first = await manager.pause(run, _request(kind="command"))
    assert first.approval is not None
    await manager.decide(
        run.id,
        first.approval.id,
        CodingApprovalDecision(decision="reject", remember=True),
    )

    second = await manager.pause(run, _request(kind="command"))

    assert second.required is True
    assert len(await store.list_approvals(run.id)) == 2


async def test_a_different_second_decision_conflicts(store: OrchidSQLiteCodingStore) -> None:
    run = await _seed_run(store)
    manager = PauseManager(store, clock=FakeClock())
    outcome = await manager.pause(run, _request(kind="command"))
    assert outcome.approval is not None
    await manager.decide(run.id, outcome.approval.id, CodingApprovalDecision(decision="approve"))

    with pytest.raises(ApprovalConflictError, match="already decided"):
        await manager.decide(run.id, outcome.approval.id, CodingApprovalDecision(decision="reject"))


async def test_reject_feedback_reaches_the_resume_call(store: OrchidSQLiteCodingStore) -> None:
    run = await _seed_run(store)
    resumer = FakeResumer()
    manager = PauseManager(store, clock=FakeClock(), resumer_factory=lambda run_id: resumer)
    outcome = await manager.pause(run, _request(kind="command"))
    assert outcome.approval is not None

    decision = await manager.decide(
        run.id,
        outcome.approval.id,
        CodingApprovalDecision(decision="reject", feedback="use the existing helper"),
    )

    assert decision.status == "decided"
    assert decision.resumed is True
    assert resumer.calls == ["use the existing helper"]
    approvals = await store.list_approvals(run.id)
    assert approvals[0].feedback == "use the existing helper"


async def test_an_edit_decision_rederives_and_journals_human_edits(
    store: OrchidSQLiteCodingStore,
) -> None:
    run = await _seed_run(store)
    corrected = _edit("def paginate():\n    return [1]\n")
    resolver = FakeEditResolver((corrected,))
    manager = PauseManager(store, clock=FakeClock(), resolver=resolver)
    outcome = await manager.pause(run, _request(kind="edit"))
    assert outcome.approval is not None

    decision = await manager.decide(
        run.id,
        outcome.approval.id,
        CodingApprovalDecision(decision="edit", edits=(corrected,)),
    )

    assert decision.status == "decided"
    assert decision.edits == (corrected,)
    assert len(resolver.calls) == 1
    called_request, called_decision = resolver.calls[0]
    assert called_request.summary == "Change the pagination helper"
    assert called_decision.decision == "edit"
    approvals = await store.list_approvals(run.id)
    assert approvals[0].decision == "edit"
    assert approvals[0].edits[0]["author"] == "human"
    assert approvals[0].edits[0]["new_text"] == corrected.new_text


async def test_an_edit_resolver_returning_a_single_edit_is_invalid(
    store: OrchidSQLiteCodingStore,
) -> None:
    run = await _seed_run(store)
    manager = PauseManager(store, clock=FakeClock(), resolver=SingleEditResolver())
    outcome = await manager.pause(run, _request(kind="edit"))
    assert outcome.approval is not None

    with pytest.raises(ApprovalInvalidError, match="single edit"):
        await manager.decide(
            run.id,
            outcome.approval.id,
            CodingApprovalDecision(decision="edit", edits=(_edit(),)),
        )


async def test_an_edit_decision_without_edits_is_rejected(store: OrchidSQLiteCodingStore) -> None:
    run = await _seed_run(store)
    manager = PauseManager(store, clock=FakeClock())
    outcome = await manager.pause(run, _request(kind="edit"))
    assert outcome.approval is not None

    with pytest.raises(ApprovalInvalidError, match="at least one corrected edit"):
        await manager.decide(run.id, outcome.approval.id, CodingApprovalDecision(decision="edit"))


async def test_a_non_edit_decision_cannot_carry_edits(store: OrchidSQLiteCodingStore) -> None:
    run = await _seed_run(store)
    manager = PauseManager(store, clock=FakeClock())
    outcome = await manager.pause(run, _request(kind="command"))
    assert outcome.approval is not None

    with pytest.raises(ApprovalInvalidError, match="only an edit decision"):
        await manager.decide(
            run.id,
            outcome.approval.id,
            CodingApprovalDecision(decision="approve", edits=(_edit(),)),
        )


async def test_a_different_task_of_the_same_kind_conflicts(
    store: OrchidSQLiteCodingStore,
) -> None:
    run = await _seed_run(store)
    manager = PauseManager(store, clock=FakeClock())
    await manager.pause(run, _request(kind="command", task_id="task-1"))

    with pytest.raises(ApprovalConflictError, match="another approval is pending"):
        await manager.pause(run, _request(kind="command", task_id="task-2"))


async def test_a_decision_for_another_run_is_not_found(
    store: OrchidSQLiteCodingStore,
) -> None:
    run = await _seed_run(store)
    manager = PauseManager(store, clock=FakeClock())
    outcome = await manager.pause(run, _request(kind="command"))
    assert outcome.approval is not None

    with pytest.raises(ApprovalNotFoundError):
        await manager.decide("other-run", outcome.approval.id, CodingApprovalDecision(decision="approve"))


async def test_an_unknown_approval_is_not_found(store: OrchidSQLiteCodingStore) -> None:
    run = await _seed_run(store)
    manager = PauseManager(store, clock=FakeClock())

    with pytest.raises(ApprovalNotFoundError):
        await manager.decide(run.id, "missing", CodingApprovalDecision(decision="approve"))


async def test_remember_suppresses_a_later_same_kind_request(store: OrchidSQLiteCodingStore) -> None:
    run = await _seed_run(store)
    manager = PauseManager(store, clock=FakeClock())
    first = await manager.pause(run, _request(kind="command"))
    assert first.approval is not None
    await manager.decide(
        run.id,
        first.approval.id,
        CodingApprovalDecision(decision="approve", remember=True),
    )

    second = await manager.pause(run, _request(kind="command"))

    assert second.required is False
    assert second.remembered is True
    assert len(await store.list_approvals(run.id)) == 1


async def test_a_non_suppressible_request_still_pauses(
    store: OrchidSQLiteCodingStore,
) -> None:
    run = await _seed_run(store)
    manager = PauseManager(store, clock=FakeClock())
    first = await manager.pause(run, _request(kind="command"))
    assert first.approval is not None
    await manager.decide(
        run.id,
        first.approval.id,
        CodingApprovalDecision(decision="approve", remember=True),
    )

    second = await manager.pause(run, _request(kind="command", remember_suppressible=False))

    assert second.required is True
    assert second.approval is not None
    assert len(await store.list_approvals(run.id)) == 2


# ── Resume guards ─────────────────────────────────────────────────────────


async def test_resume_refuses_a_pending_approval(store: OrchidSQLiteCodingStore) -> None:
    run = await _seed_run(store)
    manager = PauseManager(store, clock=FakeClock())
    await manager.pause(run, _request(kind="command"))

    with pytest.raises(ApprovalPendingError):
        await manager.resume(run.id)


async def test_resume_refuses_an_aborted_approval(store: OrchidSQLiteCodingStore) -> None:
    run = await _seed_run(store)
    manager = PauseManager(store, clock=FakeClock())
    outcome = await manager.pause(run, _request(kind="command"))
    assert outcome.approval is not None
    await store.decide_approval(outcome.approval.id, "aborted", at=NOW.isoformat())

    with pytest.raises(ApprovalConflictError, match="invalidated"):
        await manager.resume(run.id)


async def test_resume_without_a_resumer_is_typed(store: OrchidSQLiteCodingStore) -> None:
    run = await _seed_run(store)
    manager = PauseManager(store, clock=FakeClock())
    outcome = await manager.pause(run, _request(kind="command"))
    assert outcome.approval is not None
    await manager.decide(run.id, outcome.approval.id, CodingApprovalDecision(decision="approve"))

    with pytest.raises(ApprovalResumeError, match="no run session"):
        await manager.resume(run.id)


# ── End-to-end with the real run session ─────────────────────────────────


def _task_spec(goal: str) -> CodingTaskSpec:
    return CodingTaskSpec(
        goal=goal,
        acceptance=("pytest tests/test_users.py",),
        target_paths=("src/app.py",),
        constraints=("no new dependency",),
    )


def _session(
    store: OrchidSQLiteCodingStore,
    workspace: FakeWorkspace,
    executor: FakeExecutor,
) -> OrchidCodingRun:
    return OrchidCodingRun(
        run_id="run-1",
        spec=_task_spec("Add pagination"),
        store=store,
        workspace=workspace,
        executor=executor,
        clock=FakeClock(),
    )


async def test_approve_resumes_from_the_first_uncommitted_task(
    store: OrchidSQLiteCodingStore,
) -> None:
    box = ResumerBox()
    manager = PauseManager(store, clock=FakeClock(), resumer_factory=box)
    executor = PausingExecutor(store, manager)
    workspace = FakeWorkspace()
    session = _session(store, workspace, executor)
    box.session = session

    first = await session.start(tasks=[_task_spec("Inspect"), _task_spec("Implement")])
    assert first.status == "paused"
    assert [call[1] for call in executor.calls] == [1, 2]
    approval = await store.get_pending_approval("run-1")
    assert approval is not None
    # A resume in a new process re-attaches to the recorded worktree.
    box.session = _session(store, workspace, executor)

    decision = await manager.decide("run-1", approval.id, CodingApprovalDecision(decision="approve"))

    assert decision.resumed is True
    assert decision.run_result is not None
    assert decision.run_result.status == "completed"
    assert [call[1] for call in executor.calls] == [1, 2, 2]
    assert executor.calls[2][2] == 2
    assert executor.calls[2][3] is None
    assert workspace.loaded == ["run-1"]


async def test_reject_feedback_reaches_the_next_attempt(store: OrchidSQLiteCodingStore) -> None:
    box = ResumerBox()
    manager = PauseManager(store, clock=FakeClock(), resumer_factory=box)
    executor = PausingExecutor(store, manager)
    workspace = FakeWorkspace()
    session = _session(store, workspace, executor)
    box.session = session

    first = await session.start(tasks=[_task_spec("Inspect"), _task_spec("Implement")])
    assert first.status == "paused"
    approval = await store.get_pending_approval("run-1")
    assert approval is not None
    # A resume in a new process re-attaches to the recorded worktree.
    box.session = _session(store, workspace, executor)

    decision = await manager.decide(
        "run-1",
        approval.id,
        CodingApprovalDecision(decision="reject", feedback="use the existing helper"),
    )

    assert decision.resumed is True
    assert decision.run_result is not None
    assert decision.run_result.status == "completed"
    assert [call[1] for call in executor.calls] == [1, 2, 2]
    assert executor.calls[2][3] == "use the existing helper"


async def test_reading_a_malformed_agents_md_approval_is_refused(store: OrchidSQLiteCodingStore) -> None:
    run = await _seed_run(store)
    manager = PauseManager(store, clock=FakeClock())
    await store.create_approval(
        CodingApproval(
            id="bad-approval",
            run_id=run.id,
            task_id="task-1",
            kind="agents_md_write",
            request={
                "kind": "agents_md_write",
                "summary": "write",
                "risk": "high",
                "path": "AGENTS.md",
                "before_sha256": "a" * 64,
                "after_sha256": "b" * 64,
                "context_content": "",
            },
            created_at="2026-12-11T09:00:00+00:00",
        )
    )

    with pytest.raises(ApprovalInvalidError, match="context content"):
        await manager.pending(run.id)
