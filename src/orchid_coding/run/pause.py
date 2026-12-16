"""Human-in-the-loop pause, rich decisions and resume.

The coding run owns its pause; this is not ``Orchid.resume``. The pause manager
writes the approval request *before* the caller raises the :class:`PauseRequested`
signal, so a process crash between the two leaves a readable request instead of a
vanished pause. The run session owns the run status and writes ``paused`` when it
catches the signal; the manager never writes the run row.

A decision is a compare-and-set on ``decided_at IS NULL``. The same decision
twice is idempotent; a different second decision is a typed conflict. ``remember``
is stored with the decision and suppresses a later request of the same kind for
the rest of the run. A rejected decision's feedback is passed to the resumed
session, which gives it to the next attempt; an edit decision's corrected edits
are re-derived through the injected resolver and journalled with
``author="human"``.

``edit`` is delegated to an :class:`EditResolver` because re-deriving a
correction needs the worktree and the applier; P-014 wires the real resolver.
The manager itself depends only on the store ABC and a run-resumer protocol.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from typing import Any, Literal, Protocol

from ..edit.ir import SymbolAnchor, SymbolEdit
from ..store.base import CodingApproval, CodingRun, OrchidCodingStore
from .events import (
    APPROVAL_DECIDED,
    APPROVAL_PENDING,
    DEFAULT_EVENT_RETENTION,
    RunEventRecorder,
    approval_event_payload,
)
from .session import Clock, CodingRunResult, PauseRequested, SystemClock

__all__ = [
    "ApprovalConflictError",
    "ApprovalError",
    "ApprovalInvalidError",
    "ApprovalNotFoundError",
    "ApprovalPendingError",
    "ApprovalResumeError",
    "CodingApprovalDecision",
    "CodingApprovalRequest",
    "DecisionOutcome",
    "EditResolver",
    "IdentityEditResolver",
    "PauseManager",
    "PauseOutcome",
    "RunResumer",
]

ApprovalKind = Literal["edit", "command", "agents_md_write", "network", "commit"]
ApprovalRisk = Literal["low", "medium", "high"]
ApprovalDecision = Literal["approve", "reject", "edit"]
_KINDS: frozenset[str] = frozenset({"edit", "command", "agents_md_write", "network", "commit"})
_RISKS: frozenset[str] = frozenset({"low", "medium", "high"})
_DECISIONS: frozenset[str] = frozenset({"approve", "reject", "edit"})
_RESUMABLE_DECISIONS: frozenset[str] = frozenset({"approve", "reject", "edit"})
_REMEMBERABLE_DECISIONS: frozenset[str] = frozenset({"approve", "edit"})
_ANCHOR_FIELDS: frozenset[str] = frozenset(
    {"file", "symbol", "kind", "occurrence", "content_hash", "line_start", "line_end"}
)


class ApprovalError(RuntimeError):
    """Base error for an approval contract violation."""

    code = "approval_invalid"


class ApprovalInvalidError(ApprovalError):
    """The request or decision is malformed."""

    code = "approval_invalid"


class ApprovalConflictError(ApprovalError):
    """A later decision disagrees with the recorded one."""

    code = "approval_conflict"


class ApprovalNotFoundError(ApprovalError):
    """The approval does not exist for this run."""

    code = "approval_not_found"


class ApprovalPendingError(ApprovalError):
    """The run cannot resume while an approval is still undecided."""

    code = "approval_pending"


class ApprovalResumeError(ApprovalError):
    """No run session is available to resume the run."""

    code = "approval_resume_unavailable"


@dataclass(frozen=True, slots=True)
class CodingApprovalRequest:
    """What the operator is asked to approve, with enough context to decide."""

    run_id: str
    task_id: str
    kind: ApprovalKind
    summary: str
    diff: str = ""
    edits: tuple[SymbolEdit, ...] = ()
    risk: ApprovalRisk = "high"
    remember_suppressible: bool = True
    path: str | None = None
    before_sha256: str | None = None
    after_sha256: str | None = None
    context_content: str | None = None


@dataclass(frozen=True, slots=True)
class CodingApprovalDecision:
    """The operator's answer; ``edits`` is only meaningful for ``edit``."""

    decision: ApprovalDecision
    feedback: str = ""
    edits: tuple[SymbolEdit, ...] = ()
    remember: bool = False


@dataclass(frozen=True, slots=True)
class PauseOutcome:
    """The result of asking for a pause.

    ``required=False`` means a remembered decision already covers this class;
    the orchestrator continues without raising a pause signal.
    """

    required: bool
    approval: CodingApproval | None = None
    request: CodingApprovalRequest | None = None
    remembered: bool = False

    def signal(self) -> PauseRequested:
        """Return the typed signal the orchestrator raises to pause the session."""

        if not self.required or self.approval is None:
            raise ApprovalInvalidError("no pause signal is required")
        return PauseRequested(
            f"approval required: {self.approval.kind}",
            approval_id=self.approval.id,
        )


@dataclass(frozen=True, slots=True)
class DecisionOutcome:
    """The persisted decision and, when configured, the resumed run result."""

    status: Literal["decided", "already_decided"]
    approval: CodingApproval
    decision: CodingApprovalDecision
    edits: tuple[SymbolEdit, ...] = ()
    run_result: CodingRunResult | None = None

    @property
    def resumed(self) -> bool:
        return self.run_result is not None


class EditResolver(Protocol):
    """Re-derive a human correction into applier-ready edits.

    P-014 supplies an implementation that reads the worktree and the applier;
    the fake in tests records the request and returns corrected edits.
    """

    def rederive(
        self,
        request: CodingApprovalRequest,
        decision: CodingApprovalDecision,
    ) -> Sequence[SymbolEdit]: ...


class IdentityEditResolver:
    """The default resolver for callers that already provide corrected edits."""

    def rederive(
        self,
        request: CodingApprovalRequest,
        decision: CodingApprovalDecision,
    ) -> Sequence[SymbolEdit]:
        if not decision.edits:
            raise ApprovalInvalidError("an edit decision needs at least one corrected edit")
        return decision.edits


class RunResumer(Protocol):
    """The slice of :class:`OrchidCodingRun` the manager needs."""

    async def resume(self, *, feedback: str | None = None) -> CodingRunResult: ...


ResumerFactory = Callable[[str], RunResumer]


# ORCHID-MEM: 01a26996-002b-7507-98f8-30a07ba33c1b — HITL boundary: persist a rich request, decide once, remember and resume.
class PauseManager:
    """Persist approval requests and decisions around one coding store."""

    def __init__(
        self,
        store: OrchidCodingStore,
        *,
        clock: Clock | None = None,
        resumer_factory: ResumerFactory | None = None,
        resolver: EditResolver | None = None,
        recorder: Any | None = None,
        event_recorder: Any | None = None,
        event_retention_limit: int = DEFAULT_EVENT_RETENTION,
    ) -> None:
        self._store = store
        self._clock = clock or SystemClock()
        self._resumer_factory = resumer_factory
        self._resolver = resolver or IdentityEditResolver()
        chosen_recorder = event_recorder if event_recorder is not None else recorder
        self._events = (
            chosen_recorder
            if chosen_recorder is not None
            else RunEventRecorder(store, retention_limit=event_retention_limit, clock=self._clock)
        )

    async def _emit_event(self, run_id: str, event_type: str, payload: Mapping[str, Any]) -> None:
        try:
            await self._events.emit(run_id, event_type, payload)
        except Exception:  # noqa: BLE001 - observability never changes the approval outcome
            return

    def _now(self) -> datetime:
        return self._clock.now().astimezone(UTC)

    def _iso(self, at: datetime) -> str:
        return at.astimezone(UTC).isoformat()

    async def pause(self, run: CodingRun, request: CodingApprovalRequest) -> PauseOutcome:
        """Persist a rich request, or report that a remembered decision covers it."""

        self._validate_request(run, request)
        existing = await self._store.get_pending_approval(run.id)
        if existing is not None:
            if existing.kind == request.kind and (existing.task_id or "") == request.task_id:
                return PauseOutcome(
                    required=True,
                    approval=existing,
                    request=_request_from_approval(existing),
                )
            raise ApprovalConflictError(
                f"another approval is pending for run {run.id}: {existing.kind} (task {existing.task_id or 'unknown'})"
            )
        approvals = await self._store.list_approvals(run.id)
        if request.remember_suppressible and any(
            approval.remember and approval.kind == request.kind and approval.decision in _REMEMBERABLE_DECISIONS
            for approval in approvals
        ):
            return PauseOutcome(required=False, remembered=True)
        approval = CodingApproval(
            id=uuid.uuid4().hex,
            run_id=run.id,
            task_id=request.task_id,
            kind=request.kind,
            request={
                "kind": request.kind,
                "task_id": request.task_id,
                "summary": request.summary,
                "diff": request.diff,
                "edits": [_edit_to_mapping(edit) for edit in request.edits],
                "risk": request.risk,
                "path": request.path,
                "before_sha256": request.before_sha256,
                "after_sha256": request.after_sha256,
                "context_content": request.context_content,
            },
            created_at=self._iso(self._now()),
        )
        created = await self._store.create_approval(approval)
        await self._emit_event(
            run.id,
            APPROVAL_PENDING,
            approval_event_payload(
                created.id,
                created.kind,
                task_id=created.task_id,
                summary=request.summary,
                risk=request.risk,
            ),
        )
        return PauseOutcome(required=True, approval=created, request=request)

    async def pending(self, run_id: str) -> CodingApprovalRequest | None:
        """Read the pending request, if any, in its rich form."""

        approval = await self._store.get_pending_approval(run_id)
        if approval is None:
            return None
        return _request_from_approval(approval)

    async def decide(
        self,
        run_id: str,
        approval_id: str,
        decision: CodingApprovalDecision,
    ) -> DecisionOutcome:
        """Record a decision with CAS and resume when a resumer is configured."""

        self._validate_decision(decision)
        approval = await self._find(run_id, approval_id)
        if approval is None:
            raise ApprovalNotFoundError(f"approval {approval_id!r} was not found for run {run_id!r}")
        if approval.decided_at is not None:
            return self._idempotent_or_conflict(approval, decision)
        corrected = self._corrected_edits(approval, decision)
        stored_edits = tuple(_edit_to_mapping(edit, author="human") for edit in corrected)
        outcome = await self._store.decide_approval(
            approval_id,
            decision.decision,
            at=self._iso(self._now()),
            feedback=decision.feedback or None,
            edits=stored_edits,
            remember=decision.remember,
        )
        if outcome == "not_found":
            raise ApprovalNotFoundError(f"approval {approval_id!r} was not found for run {run_id!r}")
        if outcome == "conflict":
            raise ApprovalConflictError(f"approval {approval_id!r} was already decided differently")
        decided = await self._find(run_id, approval_id)
        if decided is None:
            raise ApprovalNotFoundError(f"approval {approval_id!r} disappeared after the CAS")
        if outcome == "already_decided":
            return self._idempotent_or_conflict(decided, decision)
        request_risk = decided.request.get("risk") if isinstance(decided.request, Mapping) else None
        await self._emit_event(
            run_id,
            APPROVAL_DECIDED,
            approval_event_payload(
                decided.id,
                decided.kind,
                task_id=decided.task_id,
                risk=request_risk if isinstance(request_risk, str) else None,
                decision=decided.decision or decision.decision,
                remember=decided.remember,
            ),
        )
        result = DecisionOutcome(
            status="decided",
            approval=decided,
            decision=replace(decision, edits=corrected),
            edits=corrected,
        )
        if self._resumer_factory is not None and decided.decision in _RESUMABLE_DECISIONS:
            run_result = await self.resume(run_id)
            result = replace(result, run_result=run_result)
        return result

    async def resume(self, run_id: str, *, feedback: str | None = None) -> CodingRunResult:
        """Resume the run from the first uncommitted task after a decision."""

        approvals = await self._store.list_approvals(run_id)
        if any(approval.decided_at is None for approval in approvals):
            raise ApprovalPendingError(f"run {run_id!r} still has an undecided approval")
        if not approvals:
            raise ApprovalNotFoundError(f"run {run_id!r} has no approval to resume from")
        latest = approvals[-1]
        if latest.decision == "aborted":
            raise ApprovalConflictError(f"approval {latest.id!r} was invalidated by an abort")
        if latest.decision not in _RESUMABLE_DECISIONS:
            raise ApprovalConflictError(f"approval {latest.id!r} has decision {latest.decision!r}; it is not resumable")
        if self._resumer_factory is None:
            raise ApprovalResumeError("no run session is available to resume this run")
        effective_feedback = feedback if feedback is not None else latest.feedback
        return await self._resumer_factory(run_id).resume(feedback=effective_feedback or None)

    async def _find(self, run_id: str, approval_id: str) -> CodingApproval | None:
        for approval in await self._store.list_approvals(run_id):
            if approval.id == approval_id:
                return approval
        return None

    def _idempotent_or_conflict(
        self,
        approval: CodingApproval,
        decision: CodingApprovalDecision,
    ) -> DecisionOutcome:
        if approval.decision != decision.decision:
            raise ApprovalConflictError(
                f"approval {approval.id!r} was already decided {approval.decision!r}, not {decision.decision!r}"
            )
        corrected = tuple(_edit_from_mapping(edit) for edit in approval.edits)
        stored = CodingApprovalDecision(
            decision=approval.decision,  # type: ignore[arg-type]
            feedback=approval.feedback or "",
            edits=corrected,
            remember=approval.remember,
        )
        return DecisionOutcome(
            status="already_decided",
            approval=approval,
            decision=stored,
            edits=corrected,
        )

    def _corrected_edits(
        self,
        approval: CodingApproval,
        decision: CodingApprovalDecision,
    ) -> tuple[SymbolEdit, ...]:
        if decision.decision != "edit":
            return ()
        request = _request_from_approval(approval)
        resolved = self._resolver.rederive(request, decision)
        if resolved is None:
            raise ApprovalInvalidError("the edit resolver returned no edits")
        if isinstance(resolved, SymbolEdit):
            raise ApprovalInvalidError("the edit resolver must return a sequence of SymbolEdit, not a single edit")
        try:
            corrected = tuple(resolved)
        except TypeError as exc:
            raise ApprovalInvalidError(
                f"the edit resolver returned {type(resolved).__name__}, expected a sequence"
            ) from exc
        if not corrected:
            raise ApprovalInvalidError("an edit decision needs at least one corrected edit")
        for edit in corrected:
            if not isinstance(edit, SymbolEdit):
                raise ApprovalInvalidError(f"the edit resolver returned {type(edit).__name__}, expected SymbolEdit")
        return corrected

    def _validate_request(self, run: CodingRun, request: CodingApprovalRequest) -> None:
        if run.status not in {"running", "planning", "paused"}:
            raise ApprovalInvalidError(f"run {run.id!r} is {run.status!r}; only an active run can pause for approval")
        if not request.run_id or request.run_id != run.id:
            raise ApprovalInvalidError("the approval request must name the run it belongs to")
        if not request.task_id or not request.task_id.strip():
            raise ApprovalInvalidError("the approval request needs a task id")
        if request.kind not in _KINDS:
            raise ApprovalInvalidError(f"unknown approval kind {request.kind!r}; accepted: {', '.join(sorted(_KINDS))}")
        if request.risk not in _RISKS:
            raise ApprovalInvalidError(f"unknown approval risk {request.risk!r}; accepted: {', '.join(sorted(_RISKS))}")
        if request.kind == "agents_md_write" and request.risk != "high":
            raise ApprovalInvalidError("agents_md_write is a high-risk approval")
        if request.kind == "agents_md_write" and (not isinstance(request.path, str) or not request.path.strip()):
            raise ApprovalInvalidError("agents_md_write needs the context-file path it approves")
        for name in ("before_sha256", "after_sha256"):
            digest = getattr(request, name)
            if digest is not None and not _is_sha256(digest):
                raise ApprovalInvalidError(f"agents_md_write {name} must be a lowercase 64-character SHA-256 digest")
        if request.kind == "agents_md_write":
            for name in ("before_sha256", "after_sha256"):
                if getattr(request, name) is None:
                    raise ApprovalInvalidError(f"agents_md_write needs {name} bound to the proposal")
            if (
                not isinstance(request.context_content, str)
                or not request.context_content.strip()
                or len(request.context_content) > 20_000
            ):
                raise ApprovalInvalidError("agents_md_write needs the context content it approves (max 20000 chars)")
        if not request.summary or not request.summary.strip():
            raise ApprovalInvalidError("the approval request needs a summary")
        if not isinstance(request.diff, str):
            raise ApprovalInvalidError("the approval diff must be text")
        for edit in request.edits:
            if not isinstance(edit, SymbolEdit):
                raise ApprovalInvalidError(f"the approval request contains {type(edit).__name__}, expected SymbolEdit")

    def _validate_decision(self, decision: CodingApprovalDecision) -> None:
        if decision.decision not in _DECISIONS:
            raise ApprovalInvalidError(
                f"unknown approval decision {decision.decision!r}; accepted: approve, reject, edit"
            )
        if decision.decision == "edit":
            if not decision.edits:
                raise ApprovalInvalidError("an edit decision needs at least one corrected edit")
        elif decision.edits:
            raise ApprovalInvalidError("only an edit decision carries corrected edits")
        for edit in decision.edits:
            if not isinstance(edit, SymbolEdit):
                raise ApprovalInvalidError(f"the decision contains {type(edit).__name__}, expected SymbolEdit")


def _edit_to_mapping(edit: SymbolEdit, *, author: str | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "anchor": asdict(edit.anchor),
        "op": edit.op,
        "new_text": edit.new_text,
        "rationale": edit.rationale,
    }
    if author is not None:
        payload["author"] = author
    return payload


def _edit_from_mapping(value: Mapping[str, Any]) -> SymbolEdit:
    if not isinstance(value, Mapping):
        raise ApprovalInvalidError(f"a stored edit must be a mapping, not {type(value).__name__}")
    anchor_data = value.get("anchor")
    if not isinstance(anchor_data, Mapping):
        raise ApprovalInvalidError("a stored edit needs an anchor mapping")
    unknown = set(anchor_data) - _ANCHOR_FIELDS
    if unknown:
        raise ApprovalInvalidError(f"a stored edit anchor has unknown field(s): {', '.join(sorted(unknown))}")
    try:
        anchor = SymbolAnchor(**dict(anchor_data))
    except TypeError as exc:
        raise ApprovalInvalidError(f"a stored edit anchor is malformed: {exc}") from exc
    if not isinstance(anchor.file, str) or not isinstance(anchor.symbol, str):
        raise ApprovalInvalidError("a stored edit anchor needs a file and a symbol")
    op = value.get("op")
    new_text = value.get("new_text", "")
    rationale = value.get("rationale", "")
    if not isinstance(op, str) or not isinstance(new_text, str) or not isinstance(rationale, str):
        raise ApprovalInvalidError("a stored edit has a malformed op, new_text or rationale")
    return SymbolEdit(anchor=anchor, op=op, new_text=new_text, rationale=rationale)


def _request_from_approval(approval: CodingApproval) -> CodingApprovalRequest:
    payload = approval.request
    if not isinstance(payload, Mapping):
        raise ApprovalInvalidError(f"approval {approval.id!r} has a malformed request payload")
    kind = payload.get("kind")
    risk = payload.get("risk", "high")
    summary = payload.get("summary")
    task_id = approval.task_id or payload.get("task_id")
    if not isinstance(kind, str) or kind not in _KINDS:
        raise ApprovalInvalidError(f"approval {approval.id!r} has an unknown kind")
    if not isinstance(risk, str) or risk not in _RISKS:
        raise ApprovalInvalidError(f"approval {approval.id!r} has an unknown risk")
    if not isinstance(summary, str) or not summary.strip():
        raise ApprovalInvalidError(f"approval {approval.id!r} has no summary")
    if not isinstance(task_id, str) or not task_id:
        raise ApprovalInvalidError(f"approval {approval.id!r} has no task id")
    diff = payload.get("diff", "")
    if not isinstance(diff, str):
        raise ApprovalInvalidError(f"approval {approval.id!r} has a malformed diff")
    edits_data = payload.get("edits", ())
    if isinstance(edits_data, (str, bytes)) or not isinstance(edits_data, Sequence):
        raise ApprovalInvalidError(f"approval {approval.id!r} has a malformed edits list")
    path = payload.get("path")
    if path is not None and not isinstance(path, str):
        raise ApprovalInvalidError(f"approval {approval.id!r} has a malformed path")
    hashes = {}
    for name in ("before_sha256", "after_sha256"):
        digest = payload.get(name)
        if digest is not None and not _is_sha256(digest):
            raise ApprovalInvalidError(f"approval {approval.id!r} has a malformed {name}")
        hashes[name] = digest
    context_content = payload.get("context_content")
    if context_content is not None and (not isinstance(context_content, str) or len(context_content) > 20_000):
        raise ApprovalInvalidError(f"approval {approval.id!r} has malformed context_content")
    if kind == "agents_md_write":
        if not isinstance(path, str) or not path.strip():
            raise ApprovalInvalidError(f"approval {approval.id!r} has no agents_md_write path")
        for name in ("before_sha256", "after_sha256"):
            if not _is_sha256(hashes[name]):
                raise ApprovalInvalidError(f"approval {approval.id!r} has a malformed or missing {name}")
        if not isinstance(context_content, str) or not context_content.strip():
            raise ApprovalInvalidError(f"approval {approval.id!r} has no agents_md_write context content")
    return CodingApprovalRequest(
        run_id=approval.run_id,
        task_id=task_id,
        kind=kind,  # type: ignore[arg-type]
        summary=summary,
        diff=diff,
        edits=tuple(_edit_from_mapping(edit) for edit in edits_data),
        risk=risk,  # type: ignore[arg-type]
        path=path,
        before_sha256=hashes["before_sha256"],
        after_sha256=hashes["after_sha256"],
        context_content=context_content,
    )


def _is_sha256(value: object) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)
