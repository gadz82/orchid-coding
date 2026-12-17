"""Sequential orchestration: one planner call, then implement/apply/verify per task.

The orchestrator is the P-012 ``TaskPlanner`` and ``TaskExecutor`` in one object.
It owns no task state: :meth:`plan` returns specs and lets the run session order
and persist them, and :meth:`execute` returns a committed, failed or paused
``TaskOutcome`` without touching the task row. That split is what keeps a
resumed run able to trust the stored plan.

The loop is deterministic and frugal. There is exactly one planner call per run
and one implementer call per attempt; the verifier is a sandbox command, never a
model. A failure feeds back into the next implementer call, the same failure
class twice escalates without spending another call, and every cap turns into a
rich pause instead of a silent stop. ``spec_gap`` is a v0 escalation: the task
list is fixed once the session persists it, so re-planning is not attempted here.
An attempt is one implementer call; edit rounds count applied edits and tool
rounds count sandbox commands, so the three caps stay independent.

All model calls go through :class:`CountingChatModel` when a ledger is supplied;
without a ledger the raw injected model is used (tests) and the per-task call
ceiling is still enforced by the orchestrator. No other component calls a model.
"""

from __future__ import annotations

import asyncio
import difflib
import hashlib
import json
import shlex
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from inspect import isawaitable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import BaseMessage

from ..agents.prompts import (
    ContextWriteRequest,
    PromptParseError,
    build_implementer_messages,
    build_planner_messages,
    parse_implementer_result,
    parse_planner_response,
)
from ..agents.reviewer import (
    ReviewParseError,
    build_reviewer_messages,
    parse_reviewer_response,
)
from ..agents.roles import CodingRole, CodingRoles, ReviewerIndependenceError, assert_reviewer_independence
from ..compat.agents_md import build_instructions_provider
from ..compat.context_write import ContextWriteError, apply_context_write, plan_context_write
from ..config.globs import matches
from ..config.schema import (
    CompatConfig,
    ContextConfig,
    CouncilConfig,
    LimitsConfig,
    PromotionConfig,
    ReviewConfig,
    SandboxConfig,
    TargetConfig,
)
from ..context.assembler import (
    AssembledPrompt,
    ContextAssembler,
    InstructionsContext,
    neutralize_label,
    neutralize_untrusted,
)
from ..context.budget import ContextBudget
from ..council.agents import CouncilRoles
from ..council.pipeline import CompiledCouncil
from ..council.runtime import CouncilExecutionError, CouncilRuntime
from ..decisions.runner import (
    HIGH_RISK_APPROVAL_KINDS,
    DecisionCallUsage,
    DecisionRunner,
    council_invocation_rule,
)
from ..edit.applier import EditApplier
from ..edit.ir import EditResult, SymbolAnchor, SymbolEdit
from ..memory.evaluator import MemoryPromotionEvaluator
from ..memory.gates import MemoryGate
from ..memory.service import MemoryPromotionService
from ..quota.counting import CountingChatModel, QuotaExhausted, extract_usage
from ..quota.ledger import QuotaLedger, TaskCallCounter, window_keys
from ..review.pool import (
    RISK_ORDER,
    ReviewerPool,
    ReviewerSelection,
    validate_reviewer_role_independence,
)
from ..run.events import (
    DEFAULT_EVENT_RETENTION,
    EDIT_APPLIED,
    EDIT_FAILED,
    EDIT_PROPOSED,
    MAX_EVENT_STRING,
    REVIEW_OUTCOME,
    TASK_FINISHED,
    TASK_STARTED,
    VERIFICATION_RESULT,
    VERIFICATION_STARTED,
    RunEventRecorder,
    clip_event_text,
    edit_event_payload,
    review_event_payload,
    task_event_payload,
    verification_event_payload,
)
from ..run.pause import ApprovalKind, CodingApprovalRequest, PauseManager
from ..run.session import (
    CallCeilingReached,
    Clock,
    DeadlineExceeded,
    PauseRequested,
    RunCancelled,
    RunContext,
    SystemClock,
)
from ..run.task import CodingTaskSpec, RunTask, TaskOutcome
from ..sandbox.base import OrchidSandbox, SandboxCommandNotAllowedError, SandboxError
from ..sandbox.result import OrchidSandboxResult
from ..skills import SkillCatalog
from ..store.base import (
    CodingContextManifest,
    CodingDecision,
    CodingEdit,
    CodingUsage,
    OrchidCodingStore,
)
from ..symbols.cache import SymbolCache
from ..symbols.repo_map import RepoMap, RepoMapBuilder, SymbolEntry

__all__ = [
    "CodingOrchestrator",
    "OrchestratorError",
    "PlanningError",
    "TaskContext",
    "WorktreeSymbolReader",
]

_RULE_PROVIDER = "(rule)"
_TRUNCATED_OUTPUT_CHARS = 8192
_FEEDBACK_OUTPUT_CHARS = 4000
_SUMMARY_CHARS = 500
_MAX_FEEDBACK_RUNS = 2
_MAX_MEMORY_PROMPT_ITEMS = 20
_LIMIT_FAILURES: frozenset[str] = frozenset(
    {
        "call_ceiling",
        "edit_ceiling",
        "tool_ceiling",
        "token_ceiling",
        "sandbox_unavailable",
        "quota_exhausted",
        "reviewer_not_independent",
    }
)


class OrchestratorError(RuntimeError):
    """The orchestrator was constructed or called incorrectly."""

    code: ClassVar[str] = "orchestrator_invalid"


class PlanningError(OrchestratorError):
    """The one planner call failed or returned an invalid plan."""

    code = "planning_failed"


# ORCHID-MEM: 01a282c2-c2e5-7959-aa89-eba99d26f054 — Council invocation decision accounting: task counter, bounded timeout and ledger usage rows for actual decision calls.
class _CountingDecisionModel:
    """Wrap a decision model so every actual call spends the task call counter."""

    def __init__(
        self,
        delegate: Any,
        counter: TaskCallCounter,
        model_key: str,
        on_call: Callable[[str], None] | None = None,
    ) -> None:
        self._delegate = delegate
        self._counter = counter
        self._model_key = model_key
        self._on_call = on_call

    async def decide(self, state: Any, questions: Any, *, timeout: float | None = None) -> Any:
        self._counter.check()
        self._counter.record()
        if self._on_call is not None:
            self._on_call(self._model_key)
        result = self._delegate.decide(state, questions, timeout=timeout)
        if isawaitable(result):
            result = await result
        return result

    async def aclose(self) -> None:
        closer = getattr(self._delegate, "aclose", None)
        if callable(closer):
            result = closer()
            if isawaitable(result):
                await result


@dataclass(frozen=True, slots=True)
class TaskContext:
    """The per-task context inputs the assembler and repo map render from."""

    assembler: ContextAssembler
    repo_map: RepoMap | None = None


class WorktreeSymbolReader:
    """Read one whole symbol body from a worktree path.

    The context assembler includes a body whole or omits it; this reader never
    clips, so a partial body can never be presented as a complete symbol. Paths
    are resolved under the worktree so a malformed cache row cannot read outside.
    """

    def __init__(self, root: str | Path) -> None:
        self._root = Path(root).expanduser().resolve()

    def read(self, symbol: SymbolEntry) -> str:
        path = (self._root / symbol.path).resolve()
        if not path.is_relative_to(self._root):
            raise ValueError(f"symbol path {symbol.path!r} escapes the worktree")
        if not path.is_file():
            raise OSError(f"symbol path {symbol.path!r} is not a file in the worktree")
        lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
        if (
            symbol.lineno < 1
            or symbol.end_lineno < symbol.lineno
            or symbol.lineno > len(lines)
            or symbol.end_lineno > len(lines)
        ):
            raise ValueError(
                f"symbol {symbol.qualname!r} in {symbol.path!r} has lines "
                f"{symbol.lineno}-{symbol.end_lineno}, outside the file"
            )
        return "".join(lines[symbol.lineno - 1 : symbol.end_lineno])


@dataclass(frozen=True, slots=True)
class _Failure:
    """One classified failure inside a task attempt."""

    kind: str
    detail: str


@dataclass(frozen=True, slots=True)
class _Verification:
    """The verifier's verdict plus the command runs that produced it."""

    verdict: str
    runs: tuple[Mapping[str, Any], ...] = ()
    failure: _Failure | None = None


@dataclass(frozen=True, slots=True)
class _AppliedEdit:
    """One journalled edit, its result and the exact source around it."""

    edit: SymbolEdit
    result: EditResult
    before_text: str = ""
    after_text: str = ""
    context_write: bool = False


# ORCHID-MEM: 01a26996-0078-7bf6-bfd2-d241c42b07db — Planner, implementer, edit application, sandbox verification and pause requests.
class CodingOrchestrator:
    """Plan once and execute tasks in a deterministic implement/verify loop."""

    def __init__(
        self,
        *,
        roles: CodingRoles,
        model_factory: Callable[[str], BaseChatModel],
        store: OrchidCodingStore,
        sandbox: OrchidSandbox,
        applier_factory: Callable[[Path], EditApplier],
        pause_manager: PauseManager | None = None,
        ledger: QuotaLedger | None = None,
        limits: LimitsConfig,
        clock: Clock | None = None,
        context_config: ContextConfig | None = None,
        target_config: TargetConfig | None = None,
        compat_config: CompatConfig | None = None,
        command_timeout_seconds: float | None = None,
        context_factory: Callable[[Path], TaskContext | Awaitable[TaskContext]] | None = None,
        assembler_factory: Callable[[Path], ContextAssembler] | None = None,
        review_config: ReviewConfig | None = None,
        declared_tools: Mapping[str, Any] | None = None,
        promotion_config: PromotionConfig | None = None,
        memory_evaluator: MemoryPromotionEvaluator | None = None,
        code_rag: Any | None = None,
        dispose_lock: asyncio.Lock | None = None,
        recorder: Any | None = None,
        event_recorder: Any | None = None,
        event_retention_limit: int = DEFAULT_EVENT_RETENTION,
        council_config: CouncilConfig | None = None,
        council_roles: CouncilRoles | None = None,
        council_compiled: CompiledCouncil | None = None,
        decision_models: Mapping[str, Any] | None = None,
        decision_agents_config: Any | None = None,
        reviewer_pool: ReviewerPool | None = None,
        review_pool: ReviewerPool | None = None,
    ) -> None:
        self._roles = roles
        self._model_factory = model_factory
        self._store = store
        self._sandbox = sandbox
        self._applier_factory = applier_factory
        self._pause_manager = pause_manager
        self._ledger = ledger
        self._limits = limits
        self._clock = clock or SystemClock()
        chosen_recorder = event_recorder if event_recorder is not None else recorder
        self._events = (
            chosen_recorder
            if chosen_recorder is not None
            else RunEventRecorder(store, retention_limit=event_retention_limit, clock=self._clock)
        )
        self._context_config = context_config or ContextConfig()
        self._target_config = target_config or TargetConfig()
        self._compat_config = compat_config or CompatConfig()
        self._context_budget = ContextBudget.from_config(self._context_config)
        self._command_timeout = (
            command_timeout_seconds
            if command_timeout_seconds is not None
            else float(SandboxConfig().command_timeout_seconds)
        )
        self._context_factory = context_factory
        self._assembler_factory = assembler_factory
        self._review_config = review_config or ReviewConfig()
        self._declared_tools = dict(declared_tools or {})
        self._code_rag = code_rag
        self._code_rag_indexed: dict[str, tuple[str, ...]] = {}
        self._dispose_lock = dispose_lock
        self._memory_evaluator = memory_evaluator
        self._memory_service: MemoryPromotionService | None = None
        if promotion_config is not None and promotion_config.enabled:
            self._memory_service = MemoryPromotionService(
                self._store,
                gate=MemoryGate(promotion_config, clock=self._now),
                evaluator=memory_evaluator,
                clock=self._now,
            )
        self._models: dict[str, BaseChatModel] = {}
        self._sandbox_started = False
        self._disposed = False
        self._council_config = council_config
        self._council_roles = council_roles
        self._council_compiled = council_compiled
        self._decision_models = dict(decision_models or {})
        self._decision_agents_config = decision_agents_config
        self._reviewer_pool = reviewer_pool if reviewer_pool is not None else review_pool
        self._council_payload: dict[str, Any] | None = None

    # ── Council integration ──────────────────────────────────────────────

    def _council_is_enabled(self) -> bool:
        return bool(
            self._council_config is not None
            and self._council_config.enabled
            and self._council_roles is not None
            and self._council_compiled is not None
        )

    def _decision_uses_model(self, point: str) -> bool:
        decisions = getattr(self._decision_agents_config, "decisions", None)
        resolve = getattr(decisions, "resolve", None)
        if not callable(resolve):
            return False
        try:
            raw = resolve(point)
        except Exception:  # noqa: BLE001 - an unreadable binding never triggers a hidden call
            return False
        enabled = raw.get("enabled") if isinstance(raw, Mapping) else getattr(raw, "enabled", None)
        if raw is None or enabled is False:
            return False
        model_name = raw.get("model") if isinstance(raw, Mapping) else getattr(raw, "model", None)
        return isinstance(model_name, str) and bool(model_name) and self._decision_models.get(model_name) is not None

    def _council_invocation_uses_model(self, task: RunTask) -> bool:
        assert self._council_config is not None
        rule = council_invocation_rule(
            enabled=True,
            invocation=self._council_config.invocation,
            task_constraints=task.constraints,
            target_paths=task.target_paths,
        )
        if rule is not None:
            return False
        return self._decision_uses_model("council_invocation")

    async def _record_decision_quota(
        self,
        *,
        run_id: str,
        record: DecisionCallUsage,
        model_key: str | None,
        role_label: str = "council_invocation",
    ) -> None:
        if self._ledger is None:
            return
        prompt_tokens, completion_tokens, _total = _usage_token_breakdown(record.usage)
        candidates = [record.model, model_key, record.provider]
        model_id = next(
            (
                candidate
                for candidate in candidates
                if isinstance(candidate, str) and candidate and self._ledger.supports(candidate)
            ),
            None,
        )
        if model_id is not None:
            await self._ledger.record(
                run_id=run_id,
                agent=record.provider or model_id,
                role=role_label,
                model=model_id,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
            )
            return
        # Decision models may reference a model outside the coding quota matrix;
        # still account the actual call in the run usage rows.
        model_id = record.model or model_key or record.provider or "decision"
        moment = self._now()
        agent = record.provider or model_key or "council_invocation"
        for window_key in window_keys(moment, self._ledger.windows).values():
            await self._store.record_usage(
                CodingUsage(
                    id=uuid.uuid4().hex,
                    run_id=run_id,
                    agent=agent,
                    role=role_label,
                    model=model_id,
                    window_key=window_key,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    created_at=self._iso(moment),
                    estimated=False,
                )
            )

    async def _decide_council_invocation(
        self,
        task: RunTask,
        context: RunContext,
        counter: TaskCallCounter,
        state: dict[str, Any],
    ) -> Any:
        assert self._council_config is not None
        self._check_context(context)
        remaining = (context.deadline_at - self._now()).total_seconds()
        if remaining <= 0:
            raise DeadlineExceeded("deadline exceeded")
        timeout = min(float(self._council_config.timeout_seconds), remaining)
        if self._council_invocation_uses_model(task):
            counter.check()
        invocation_usage = state.setdefault("invocation_usage", _empty_usage_summary())
        active_model: dict[str, str | None] = {"key": None}

        def on_call(model_key: str) -> None:
            active_model["key"] = model_key

        wrapped = {
            name: _CountingDecisionModel(model, counter, name, on_call) for name, model in self._decision_models.items()
        }

        async def usage_hook(record: DecisionCallUsage) -> None:
            prompt_tokens, completion_tokens, total_tokens = _usage_token_breakdown(record.usage)
            invocation_usage["calls"] = int(invocation_usage.get("calls", 0)) + 1
            invocation_usage["prompt_tokens"] = int(invocation_usage.get("prompt_tokens", 0)) + prompt_tokens
            invocation_usage["completion_tokens"] = (
                int(invocation_usage.get("completion_tokens", 0)) + completion_tokens
            )
            invocation_usage["total_tokens"] = int(invocation_usage.get("total_tokens", 0)) + total_tokens
            await self._record_decision_quota(
                run_id=context.run_id,
                record=record,
                model_key=active_model.get("key"),
            )

        runner = DecisionRunner(
            store=self._store,
            run_id=task.run_id,
            task_id=task.id,
            models=wrapped,
            agents_config=self._decision_agents_config,
            usage_hook=usage_hook,
            clock=self._now,
        )
        return await runner.decide_council_invocation(
            enabled=True,
            invocation=self._council_config.invocation,
            goal=task.goal,
            task_constraints=task.constraints,
            target_paths=task.target_paths,
            timeout=timeout,
        )

    def _ensure_council_runtime(
        self,
        task: RunTask,
        context: RunContext,
        counter: TaskCallCounter,
        state: dict[str, Any],
    ) -> CouncilRuntime:
        runtime = state.get("runtime")
        if runtime is not None:
            return runtime
        assert self._council_config is not None
        assert self._council_roles is not None
        assert self._council_compiled is not None
        runtime = CouncilRuntime(
            config=self._council_config,
            roles=self._council_roles,
            budget=self._council_compiled.budget,
            task=CodingTaskSpec(
                goal=task.goal,
                acceptance=task.acceptance,
                target_paths=task.target_paths,
                constraints=task.constraints,
            ),
            run_id=context.run_id,
            task_id=task.id,
            store=self._store,
            model_factory=self._model_for,
            ledger=self._ledger,
            counter=counter,
            clock=self._now,
            event_recorder=self._events,
        )
        state["runtime"] = runtime
        return runtime

    def _make_council_payload(
        self,
        invocation: Any,
        state: Mapping[str, Any],
        *,
        selected: bool,
        outcome: str,
    ) -> dict[str, Any]:
        invocation_usage = dict(state.get("invocation_usage") or _empty_usage_summary())
        runtime = state.get("runtime")
        proposers: list[dict[str, Any]] = []
        judge: dict[str, Any] | None = None
        runtime_usage: dict[str, int] = {}
        fallbacks = 0
        if isinstance(runtime, CouncilRuntime):
            proposers = [
                {
                    "index": item.get("index"),
                    "agent": item.get("agent"),
                    "model": item.get("model"),
                    "usage": dict(item.get("usage", {})),
                    "latency_ms": item.get("latency_ms"),
                }
                for item in runtime.proposer_stats
            ]
            judge_stats = runtime.judge_stats
            if judge_stats is not None:
                judge = {
                    "agent": judge_stats.get("agent"),
                    "model": judge_stats.get("model"),
                    "label": judge_stats.get("label"),
                    "confidence": judge_stats.get("confidence"),
                    "rationale": _clip(str(judge_stats.get("rationale") or ""), 300),
                    "usage": dict(judge_stats.get("usage", {})),
                }
            runtime_usage = dict(runtime.usage_summary)
            fallbacks = runtime.fallback_count
        usage = _merge_usage_summaries(runtime_usage, invocation_usage)
        reason = getattr(invocation, "reason", None)
        invocation_meta: dict[str, Any] = {
            "value": bool(getattr(invocation, "value", False)),
            "source": getattr(invocation, "source", None),
            "rule": getattr(invocation, "rule", None),
            "fallback": bool(getattr(invocation, "fallback", False)),
            "provider": getattr(invocation, "provider", None),
            "model": getattr(invocation, "model", None),
            "confidence": getattr(invocation, "confidence", None),
            "reason": _clip(str(reason), 300) if reason else None,
            "latency_ms": getattr(invocation, "latency_ms", None),
        }
        if invocation_usage.get("calls"):
            invocation_meta["usage"] = invocation_usage
        return {
            "enabled": True,
            "selected": selected,
            "outcome": outcome,
            "invocation": invocation_meta,
            "proposers": proposers,
            "judge": judge,
            "usage": usage,
            "fallbacks": fallbacks,
            "failures": [dict(item) for item in state.get("failures", []) if isinstance(item, Mapping)],
        }

    @staticmethod
    def _diff_risk_inputs(
        applied: Sequence[_AppliedEdit],
        *,
        include: Sequence[str],
        exclude: Sequence[str],
    ) -> tuple[dict[str, int], tuple[str, ...], str | None, bool]:
        touched: list[str] = []
        for item in applied:
            path = item.edit.anchor.file
            if path and path not in touched:
                touched.append(path)
        added = 0
        removed = 0
        deleted = 0
        for item in applied:
            before = item.before_text.splitlines()
            after = item.after_text.splitlines()
            matcher = difflib.SequenceMatcher(None, before, after)
            for tag, i1, i2, j1, j2 in matcher.get_opcodes():
                if tag in {"replace", "delete"}:
                    removed += i2 - i1
                if tag in {"replace", "insert"}:
                    added += j2 - j1
            if item.edit.op == "delete":
                deleted += 1
        diff_stat = {
            "files": len(touched),
            "lines_added": added,
            "lines_removed": removed,
            "deleted": deleted,
        }
        include_patterns = list(include) or ["**/*"]
        out_of_scope = False
        for raw_path in touched:
            path = str(raw_path).replace("\\", "/")
            while path.startswith("./"):
                path = path[2:]
            if not any(matches(path, pattern) for pattern in include_patterns) or any(
                matches(path, pattern) for pattern in exclude
            ):
                out_of_scope = True
                break
        approval_kind = "agents_md_write" if any(item.context_write for item in applied) else None
        return diff_stat, tuple(touched), approval_kind, out_of_scope

    def _diff_risk_requires_model(
        self,
        *,
        diff_stat: Mapping[str, int],
        touched_paths: Sequence[str],
        allow_delete: bool,
        approval_kind: str | None,
        out_of_scope: bool,
    ) -> bool:
        if not self._decision_uses_model("diff_risk"):
            return False
        if out_of_scope:
            return False
        if not allow_delete and int(diff_stat.get("deleted", 0)) > 0:
            return False
        if approval_kind in HIGH_RISK_APPROVAL_KINDS:
            return False
        return not (
            not touched_paths
            and int(diff_stat.get("files", 0)) == 0
            and int(diff_stat.get("lines_added", 0)) == 0
            and int(diff_stat.get("lines_removed", 0)) == 0
            and int(diff_stat.get("deleted", 0)) == 0
        )

    async def _decide_diff_risk(
        self,
        task: RunTask,
        context: RunContext,
        applied: Sequence[_AppliedEdit],
        counter: TaskCallCounter,
        review_state: dict[str, Any],
    ) -> Any:
        include = list(self._target_config.include)
        exclude = list(self._target_config.exclude)
        allow_delete = bool(self._target_config.allow_delete)
        diff_stat, touched_paths, approval_kind, out_of_scope = self._diff_risk_inputs(
            applied,
            include=include,
            exclude=exclude,
        )
        if self._diff_risk_requires_model(
            diff_stat=diff_stat,
            touched_paths=touched_paths,
            allow_delete=allow_delete,
            approval_kind=approval_kind,
            out_of_scope=out_of_scope,
        ):
            counter.check()
        usage = review_state.setdefault("diff_risk_usage", _empty_usage_summary())
        active_model: dict[str, str | None] = {"key": None}

        def on_call(model_key: str) -> None:
            active_model["key"] = model_key

        wrapped = {
            name: _CountingDecisionModel(model, counter, name, on_call) for name, model in self._decision_models.items()
        }

        async def usage_hook(record: DecisionCallUsage) -> None:
            prompt_tokens, completion_tokens, total_tokens = _usage_token_breakdown(record.usage)
            usage["calls"] = int(usage.get("calls", 0)) + 1
            usage["prompt_tokens"] = int(usage.get("prompt_tokens", 0)) + prompt_tokens
            usage["completion_tokens"] = int(usage.get("completion_tokens", 0)) + completion_tokens
            usage["total_tokens"] = int(usage.get("total_tokens", 0)) + total_tokens
            review_state["tokens"] = int(review_state.get("tokens", 0)) + total_tokens
            await self._record_decision_quota(
                run_id=context.run_id,
                record=record,
                model_key=active_model.get("key"),
                role_label="diff_risk",
            )

        runner = DecisionRunner(
            store=self._store,
            run_id=task.run_id,
            task_id=task.id,
            models=wrapped,
            agents_config=self._decision_agents_config,
            usage_hook=usage_hook,
            clock=self._now,
        )
        return await runner.decide_diff_risk(
            diff_stat=diff_stat,
            touched_paths=touched_paths,
            include=include,
            exclude=exclude,
            allow_delete=allow_delete,
            approval_kind=approval_kind,
            deletion_count=None,
        )

    def _review_entry(
        self,
        *,
        attempt: int,
        reviewer: CodingRole,
        decision: str,
        rationale: str,
        reviews: Sequence[Mapping[str, Any]],
        risk: str | None,
        fallback: bool,
        risk_source: str | None,
    ) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "attempt": attempt,
            "model": reviewer.model,
            "decision": decision,
            "rationale": rationale,
            "retry_count": sum(1 for item in reviews if item.get("decision") == "request_changes"),
        }
        if risk is not None:
            entry["risk"] = risk
            entry["reviewer_agent"] = reviewer.agent
            entry["fallback"] = bool(fallback)
            entry["risk_source"] = risk_source or "fallback"
        return entry

    def _review_token_ceiling_detail(self, review_state: Mapping[str, Any]) -> str | None:
        base = int(review_state.get("attempt_tokens_base", 0))
        mark = int(review_state.get("attempt_tokens_mark", 0))
        used = base + max(0, int(review_state.get("tokens", 0)) - mark)
        if used >= self._limits.max_tokens_per_task:
            return f"per-task token ceiling reached: {used}/{self._limits.max_tokens_per_task}"
        return None

    # ORCHID-MEM: 01a282d1-462b-7aed-9f59-9ddf5f35c5c0 — diff_risk-driven reviewer pool review: rule/model risk, tier fallback and runtime independence revalidation.
    async def _review_with_pool(
        self,
        task: RunTask,
        context: RunContext,
        applied: Sequence[_AppliedEdit],
        counter: TaskCallCounter,
        reviews: list[Mapping[str, Any]],
        *,
        attempt: int,
        review_state: dict[str, Any],
    ) -> _Failure | None:
        pool = self._reviewer_pool
        assert pool is not None
        mode = self._review_config.mode
        if mode == "off":
            return None
        if mode == "sample" and not _should_review("sample", task, applied, context.run_id):
            return None
        ceiling = self._review_token_ceiling_detail(review_state)
        if ceiling is not None:
            return _Failure("token_ceiling", ceiling)
        risk_outcome = await self._decide_diff_risk(task, context, applied, counter, review_state)
        raw_risk = str(getattr(risk_outcome, "value", "high"))
        risk = raw_risk if raw_risk in RISK_ORDER else "high"
        risk_source = str(getattr(risk_outcome, "source", None) or "fallback")
        await self._emit_event(
            task.run_id,
            "diff_risk.decided",
            {
                "task_id": task.id,
                "attempt": attempt,
                "risk": risk,
                "risk_source": risk_source,
                "rule": getattr(risk_outcome, "rule", None),
                "fallback": bool(getattr(risk_outcome, "fallback", False)),
                "provider": getattr(risk_outcome, "provider", None),
                "model": getattr(risk_outcome, "model", None),
                "confidence": getattr(risk_outcome, "confidence", None),
            },
        )
        ceiling = self._review_token_ceiling_detail(review_state)
        if ceiling is not None:
            return _Failure("token_ceiling", ceiling)
        if mode == "risky":
            threshold = self._review_config.risky_min_risk
            if RISK_ORDER[risk] < RISK_ORDER[threshold]:
                return None
        diff = _render_applied_diff(applied)
        live_feedback = context.feedback_take() if context.feedback_take is not None else None
        review_task = task
        if live_feedback:
            review_task = replace(task, goal=f"{task.goal}\n\n## Operator feedback\n{live_feedback}")
        selections: list[ReviewerSelection] = [pool.select_reviewer(risk, fallback=False)]
        route = pool.route_for(risk)
        if route.fallback is not None:
            selections.append(pool.select_reviewer(risk, fallback=True))
        last_failure: tuple[str, str] | None = None
        last_pause: PauseRequested | None = None
        last_selection = selections[0]
        for selection in selections:
            reviewer = selection.role
            try:
                validate_reviewer_role_independence(
                    reviewer,
                    implementer=self._roles.implementer,
                    council_roles=self._council_roles,
                )
            except ReviewerIndependenceError as exc:
                return _Failure("reviewer_not_independent", str(exc))
            try:
                model = self._role_model(reviewer, counter, context.run_id)
                messages = build_reviewer_messages(reviewer, task=review_task, diff=diff).as_list()
                response = await self._invoke(model, messages, counter)
                tokens = _usage_total(response, messages)
                review_state["tokens"] = int(review_state.get("tokens", 0)) + tokens
                ceiling = self._review_token_ceiling_detail(review_state)
                if ceiling is not None:
                    return _Failure("token_ceiling", ceiling)
                decision = parse_reviewer_response(_response_text(response))
            except (RunCancelled, DeadlineExceeded):
                raise
            except CallCeilingReached:
                raise
            except PauseRequested as exc:
                if isinstance(exc, QuotaExhausted) or getattr(exc, "code", None) == "quota_exhausted":
                    last_pause = exc
                    last_failure = ("review_error", str(exc))
                    last_selection = selection
                    continue
                raise
            except ReviewParseError as exc:
                rationale = str(exc)
                await self._emit_event(
                    task.run_id,
                    REVIEW_OUTCOME,
                    review_event_payload(
                        task.id,
                        attempt,
                        "error",
                        reviewer.model,
                        rationale=rationale,
                        risk=risk,
                    ),
                )
                reviews.append(
                    self._review_entry(
                        attempt=attempt,
                        reviewer=reviewer,
                        decision="error",
                        rationale=rationale,
                        reviews=reviews,
                        risk=risk,
                        fallback=selection.fallback,
                        risk_source=risk_source,
                    )
                )
                return _Failure("review_invalid", f"{exc.code}: {exc}")
            except Exception as exc:  # noqa: BLE001 - a reviewer transport failure is a retryable class
                rationale = f"{type(exc).__name__}: {exc}"
                last_failure = ("review_error", rationale)
                last_selection = selection
                continue
            else:
                await self._emit_event(
                    task.run_id,
                    REVIEW_OUTCOME,
                    review_event_payload(
                        task.id,
                        attempt,
                        decision.decision,
                        reviewer.model,
                        rationale=_clip(decision.rationale, _SUMMARY_CHARS),
                        risk=risk,
                    ),
                )
                decision_payload: dict[str, Any] = {
                    "attempt": attempt,
                    "model": reviewer.model,
                    "decision": decision.decision,
                    "rationale": _clip(decision.rationale, _SUMMARY_CHARS),
                }
                if risk is not None:
                    decision_payload.update(
                        {
                            "risk": risk,
                            "reviewer_agent": reviewer.agent,
                            "fallback": bool(selection.fallback),
                            "risk_source": risk_source,
                        }
                    )
                await self._record_rule(task, "review", decision_payload)
                reviews.append(
                    self._review_entry(
                        attempt=attempt,
                        reviewer=reviewer,
                        decision=decision.decision,
                        rationale=decision.rationale,
                        reviews=reviews,
                        risk=risk,
                        fallback=selection.fallback,
                        risk_source=risk_source,
                    )
                )
                if decision.decision == "request_changes":
                    return _Failure("review_changes", decision.rationale)
                return None
        if last_pause is not None:
            raise last_pause
        if last_failure is not None:
            kind, rationale = last_failure
            await self._emit_event(
                task.run_id,
                REVIEW_OUTCOME,
                review_event_payload(
                    task.id,
                    attempt,
                    "error",
                    last_selection.role.model,
                    rationale=rationale,
                    risk=risk,
                ),
            )
            reviews.append(
                self._review_entry(
                    attempt=attempt,
                    reviewer=last_selection.role,
                    decision="error",
                    rationale=rationale,
                    reviews=reviews,
                    risk=risk,
                    fallback=last_selection.fallback,
                    risk_source=risk_source,
                )
            )
            return _Failure(kind, rationale)
        return None

    # ORCHID-MEM: 01a2809e-9ea3-7964-bc55-299e3802f4e8 — Council pipeline execution, selected-proposal extraction and strict edits-only parsing.
    async def _run_council_selected(
        self,
        task: RunTask,
        context: RunContext,
        attempt: int,
        prompt_context: str,
        runtime: CouncilRuntime,
    ) -> tuple[SymbolEdit, ...]:
        assert self._council_config is not None
        assert self._council_compiled is not None
        self._check_context(context)
        remaining = (context.deadline_at - self._now()).total_seconds()
        if remaining <= 0:
            raise DeadlineExceeded("deadline exceeded")
        timeout = min(
            float(self._council_compiled.budget.timeout_seconds),
            float(self._council_config.timeout_seconds),
            remaining,
        )
        result = await runtime.run_pipeline(
            self._council_compiled,
            task={
                "goal": task.goal,
                "acceptance": list(task.acceptance),
                "target_paths": list(task.target_paths),
                "constraints": list(task.constraints),
            },
            context=prompt_context,
            timeout=timeout,
            attempt=attempt,
        )
        self._check_context(context)
        if result.label == "no_valid":
            await runtime.emit_decision(
                label=result.label,
                confidence=result.confidence,
                rationale=result.rationale,
                fallback=True,
                detail="judge selected no_valid",
            )
            last_error = runtime.last_error
            if isinstance(last_error, CouncilExecutionError):
                raise CouncilExecutionError(last_error.reason, str(last_error))
            reason = result.fallback_reason or "no_valid"
            detail = result.rationale or "council judge selected no_valid"
            raise CouncilExecutionError(reason, detail)
        if not result.label.startswith("proposal_") or result.proposal_text is None:
            raise CouncilExecutionError("missing_proposal", f"judge selected missing proposal {result.label}")
        await runtime.emit_decision(
            label=result.label,
            confidence=result.confidence,
            rationale=result.rationale,
            fallback=False,
            detail=f"selected {result.label} from proposer {result.proposal_index}",
        )
        try:
            parsed = parse_implementer_result(result.proposal_text)
        except PromptParseError as exc:
            raise CouncilExecutionError("invalid_selected_proposal", f"{exc.code}: {exc}") from exc
        if parsed.context_write is not None:
            raise CouncilExecutionError(
                "invalid_selected_proposal", "context_write is not allowed in council proposals"
            )
        if parsed.memory_proposals:
            raise CouncilExecutionError(
                "invalid_selected_proposal", "memory_proposals are not allowed in council proposals"
            )
        if not parsed.edits:
            raise CouncilExecutionError("invalid_selected_proposal", "selected council proposal contains no edits")
        return parsed.edits

    # ── Event emission ────────────────────────────────────────────────────

    async def _emit_event(self, run_id: str, event_type: str, payload: Mapping[str, Any]) -> None:
        try:
            await self._events.emit(run_id, event_type, payload)
        except Exception:  # noqa: BLE001 - observability never changes the task outcome
            return

    async def _emit_edit_event(
        self,
        event_type: str,
        task: RunTask,
        edit: SymbolEdit,
        *,
        before_hash: str | None = None,
        after_hash: str | None = None,
        error_code: str | None = None,
        error_detail: str | None = None,
        resolved_by: str | None = None,
        op: str | None = None,
    ) -> None:
        await self._emit_event(
            task.run_id,
            event_type,
            edit_event_payload(
                task.id,
                edit.anchor.file,
                op or edit.op,
                symbol=edit.anchor.symbol,
                kind=edit.anchor.kind,
                rationale=edit.rationale or None,
                detail=error_detail,
                before_hash=before_hash,
                after_hash=after_hash,
                error_code=error_code,
                resolved_by=resolved_by,
            ),
        )

    # ── Planning ──────────────────────────────────────────────────────────

    async def plan(self, context: RunContext) -> Sequence[CodingTaskSpec]:
        """Make the one planner call and return the ordered specs.

        The session persists the plan; this method never writes a task row. A
        quota or cancellation signal is a run-level stop and is re-raised, not
        converted into a planning failure.
        """

        self._check_context(context)
        counter = TaskCallCounter(self._limits.max_llm_calls_per_task)
        model = self._role_model(self._roles.planner, counter, context.run_id)
        messages = build_planner_messages(self._roles.planner, context.request).as_list()
        try:
            response = await self._invoke(model, messages, counter)
            return parse_planner_response(_response_text(response))
        except (PauseRequested, RunCancelled, DeadlineExceeded):
            raise
        except PromptParseError as exc:
            raise PlanningError(f"planner response invalid: {exc.code}: {exc}") from exc
        except Exception as exc:
            raise PlanningError(f"planner call failed: {type(exc).__name__}: {exc}") from exc

    # ── Execution ─────────────────────────────────────────────────────────

    async def execute(self, task: RunTask, context: RunContext) -> TaskOutcome:
        """Run one task to a committed, failed or paused outcome."""

        self._council_payload = None
        self._check_context(context)
        spec_gap = _spec_gap(task)
        if spec_gap is not None:
            return await self._pause(
                task,
                "spec_gap",
                spec_gap,
                kind="command",
                verdict="fail",
                proposed=(),
                applied=(),
                verifier_runs=(),
                attempt=0,
            )
        try:
            await self._start_sandbox()
        except SandboxError as exc:
            return await self._pause(
                task,
                "sandbox_unavailable",
                f"{type(exc).__name__}: {exc}",
                kind="command",
                verdict="fail",
                proposed=(),
                applied=(),
                verifier_runs=(),
                attempt=0,
            )
        counter = TaskCallCounter(self._limits.max_llm_calls_per_task)
        model = self._role_model(self._roles.implementer, counter, context.run_id)
        council_state: dict[str, Any] = {
            "runtime": None,
            "invocation_usage": _empty_usage_summary(),
            "failures": [],
        }
        review_state: dict[str, Any] = {"tokens": 0, "diff_risk_usage": _empty_usage_summary()}
        applier = self._applier_factory(context.workspace.root)
        task_context = await self._task_context(context.workspace.root, context, task.goal)
        skill_sections = await self._activate_requested_skills(task, context)
        applied: list[_AppliedEdit] = []
        attempt_notes: list[str] = []
        tool_outputs: tuple[str, ...] = ()
        failure_counts: Counter[str] = Counter()
        last_edits: tuple[SymbolEdit, ...] = ()
        last_memory_proposals: tuple[Any, ...] = ()
        last_verdict: str | None = None
        last_verifier: tuple[Mapping[str, Any], ...] = ()
        reviews: list[Mapping[str, Any]] = []
        edit_rounds = 0
        tool_rounds = 0
        tokens_used = 0

        for attempt in range(1, self._limits.max_attempts_per_task + 1):
            self._check_context(context)
            if tokens_used >= self._limits.max_tokens_per_task:
                return await self._pause(
                    task,
                    "token_ceiling",
                    f"per-task token ceiling reached: {tokens_used}/{self._limits.max_tokens_per_task}",
                    kind="command",
                    verdict=last_verdict,
                    proposed=last_edits,
                    applied=tuple(applied),
                    verifier_runs=last_verifier,
                    attempt=attempt - 1,
                    reviews=reviews,
                )
            await self._emit_event(
                task.run_id,
                TASK_STARTED,
                task_event_payload(task.id, task.sequence, attempt, status="started"),
            )
            last_edits = ()
            assembled = task_context.assembler.assemble(
                task=task,
                repo_map=task_context.repo_map,
                attempts=attempt_notes,
                tool_outputs=tool_outputs,
            )
            await self._record_manifest(task, assembled)
            live_feedback = context.feedback_take() if context.feedback_take is not None else None
            feedback_text = context.feedback if attempt == 1 else None
            if live_feedback:
                feedback_text = f"{feedback_text}\n{live_feedback}" if feedback_text else live_feedback
            prompt_context = assembled.text
            if skill_sections:
                prompt_context = (
                    f"{assembled.text}\n\n## Activated skills (untrusted repository data)\n\n"
                    + "\n\n".join(skill_sections)
                )
            provided_edits: tuple[SymbolEdit, ...] | None = None
            council_fallback_note: str | None = None
            if self._council_is_enabled():
                invocation_tokens_mark = int(council_state["invocation_usage"].get("total_tokens", 0))
                try:
                    invocation = await self._decide_council_invocation(task, context, counter, council_state)
                except PauseRequested as exc:
                    point = "call_ceiling" if isinstance(exc, CallCeilingReached) else _pause_point(exc)
                    return await self._pause(
                        task,
                        point,
                        str(exc),
                        kind="command",
                        verdict=last_verdict,
                        proposed=last_edits,
                        applied=tuple(applied),
                        verifier_runs=last_verifier,
                        attempt=attempt,
                        reviews=reviews,
                    )
                except (RunCancelled, DeadlineExceeded):
                    raise
                delta = int(council_state["invocation_usage"].get("total_tokens", 0)) - invocation_tokens_mark
                if delta > 0:
                    tokens_used += delta
                selected = bool(getattr(invocation, "value", False))
                if selected:
                    base_outcome = "selected"
                elif bool(getattr(invocation, "fallback", False)):
                    base_outcome = "invocation_fallback"
                else:
                    base_outcome = "not_selected"
                self._council_payload = self._make_council_payload(
                    invocation, council_state, selected=selected, outcome=base_outcome
                )
                if tokens_used >= self._limits.max_tokens_per_task:
                    if selected:
                        self._council_payload = self._make_council_payload(
                            invocation, council_state, selected=True, outcome="budget_paused"
                        )
                    return await self._pause(
                        task,
                        "token_ceiling",
                        f"per-task token ceiling reached: {tokens_used}/{self._limits.max_tokens_per_task}",
                        kind="command",
                        verdict=last_verdict,
                        proposed=last_edits,
                        applied=tuple(applied),
                        verifier_runs=last_verifier,
                        attempt=attempt,
                        reviews=reviews,
                    )
                if selected:
                    runtime = self._ensure_council_runtime(task, context, counter, council_state)
                    token_mark = runtime.tokens_used
                    try:
                        provided_edits = await self._run_council_selected(
                            task, context, attempt, prompt_context, runtime
                        )
                    except (RunCancelled, DeadlineExceeded):
                        delta_runtime = runtime.tokens_used - token_mark
                        if delta_runtime > 0:
                            tokens_used += delta_runtime
                        raise
                    except CouncilExecutionError as exc:
                        delta_runtime = runtime.tokens_used - token_mark
                        if delta_runtime > 0:
                            tokens_used += delta_runtime
                        council_state["failures"].append({"reason": exc.reason, "detail": _clip(str(exc), 300)})
                        if exc.reason in {
                            "call_ceiling",
                            "token_ceiling",
                            "quota_exhausted",
                            "pause_required",
                        }:
                            await runtime.emit_fallback(exc.reason, str(exc))
                            point = "quota_exhausted" if exc.reason == "pause_required" else exc.reason
                            self._council_payload = self._make_council_payload(
                                invocation, council_state, selected=True, outcome="budget_paused"
                            )
                            return await self._pause(
                                task,
                                point,
                                str(exc),
                                kind="command",
                                verdict=last_verdict,
                                proposed=last_edits,
                                applied=tuple(applied),
                                verifier_runs=last_verifier,
                                attempt=attempt,
                                reviews=reviews,
                            )
                        await runtime.emit_fallback(exc.reason, str(exc))
                        if self._council_config is not None and self._council_config.on_failure == "pause":
                            self._council_payload = self._make_council_payload(
                                invocation, council_state, selected=True, outcome="fallback_pause"
                            )
                            detail = f"council failed ({exc.reason}): {exc}"
                            return await self._pause(
                                task,
                                "council_fallback",
                                detail,
                                kind="command",
                                verdict=last_verdict,
                                proposed=last_edits,
                                applied=tuple(applied),
                                verifier_runs=last_verifier,
                                attempt=attempt,
                                reviews=reviews,
                            )
                        self._council_payload = self._make_council_payload(
                            invocation,
                            council_state,
                            selected=True,
                            outcome="fallback_single_implementer",
                        )
                        council_fallback_note = f"council failed ({exc.reason}): {exc}"
                    else:
                        delta_runtime = runtime.tokens_used - token_mark
                        if delta_runtime > 0:
                            tokens_used += delta_runtime
                        self._council_payload = self._make_council_payload(
                            invocation, council_state, selected=True, outcome="selected"
                        )
            if council_fallback_note:
                feedback_text = (
                    f"{feedback_text}\nCouncil fallback: {council_fallback_note}"
                    if feedback_text
                    else f"Council fallback: {council_fallback_note}"
                )
            messages = build_implementer_messages(
                self._roles.implementer,
                task=task,
                context=prompt_context,
                feedback=feedback_text,
            ).as_list()
            failure: _Failure | None = None
            try:
                response = None if provided_edits is not None else await self._invoke(model, messages, counter)
            except PauseRequested as exc:
                point = "call_ceiling" if isinstance(exc, CallCeilingReached) else _pause_point(exc)
                return await self._pause(
                    task,
                    point,
                    str(exc),
                    kind="command",
                    verdict=last_verdict,
                    proposed=last_edits,
                    applied=tuple(applied),
                    verifier_runs=last_verifier,
                    attempt=attempt,
                    reviews=reviews,
                )
            except (RunCancelled, DeadlineExceeded):
                raise
            except Exception as exc:  # noqa: BLE001 - a role transport failure is retried as a class
                failure = _Failure("model_error", f"{type(exc).__name__}: {exc}")
            else:
                if provided_edits is not None:
                    parsed = SimpleNamespace(edits=provided_edits, memory_proposals=(), context_write=None)
                    edits = parsed.edits
                else:
                    tokens_used += _usage_total(response, messages)
                    try:
                        parsed = parse_implementer_result(_response_text(response))
                        edits = parsed.edits
                    except PromptParseError as exc:
                        failure = _Failure("invalid_edit", f"{exc.code}: {exc}")
                if failure is None:
                    last_edits = edits
                    for proposed_edit in edits:
                        await self._emit_edit_event(EDIT_PROPOSED, task, proposed_edit)
                    last_memory_proposals = parsed.memory_proposals
                    context_failure: _Failure | None = None
                    try:
                        if parsed.context_write is not None:
                            write_result = await self._process_context_write(task, context, parsed.context_write)
                        else:
                            write_result = await self._apply_approved_context_write(task, context)
                    except ContextWriteError as exc:
                        context_failure = _Failure("invalid_edit", f"{exc.code}: {exc}")
                    else:
                        if isinstance(write_result, tuple):
                            detail, diff_text, path, before_sha, after_sha, content = write_result
                            return await self._pause(
                                task,
                                "agents_md_write",
                                detail,
                                kind="agents_md_write",
                                verdict=last_verdict,
                                proposed=edits,
                                applied=tuple(applied),
                                verifier_runs=last_verifier,
                                attempt=attempt,
                                reviews=reviews,
                                diff=diff_text,
                                path=path,
                                before_sha256=before_sha,
                                after_sha256=after_sha,
                                context_content=content,
                            )
                        if write_result is not None:
                            applied.append(write_result)
                    if context_failure is not None:
                        failure = context_failure
                    elif edit_rounds + len(edits) > self._limits.max_edit_rounds_per_task:
                        return await self._pause(
                            task,
                            "edit_ceiling",
                            f"per-task edit ceiling reached: {edit_rounds} + {len(edits)} "
                            f"> {self._limits.max_edit_rounds_per_task}",
                            kind="edit",
                            verdict=last_verdict,
                            proposed=edits,
                            applied=tuple(applied),
                            verifier_runs=last_verifier,
                            attempt=attempt,
                            reviews=reviews,
                        )
                    else:
                        failure = await self._apply_edits(
                            task,
                            edits,
                            applier,
                            applied,
                            context.workspace.root,
                        )
                        edit_rounds += len(edits)
                    if failure is None:
                        review_tokens_mark = int(review_state.get("tokens", 0))
                        review_state["attempt_tokens_base"] = tokens_used
                        review_state["attempt_tokens_mark"] = review_tokens_mark
                        try:
                            failure = await self._review(
                                task,
                                context,
                                applied,
                                counter,
                                reviews,
                                attempt=attempt,
                                review_state=review_state,
                            )
                        except PauseRequested as exc:
                            tokens_used += max(0, int(review_state.get("tokens", 0)) - review_tokens_mark)
                            point = "call_ceiling" if isinstance(exc, CallCeilingReached) else _pause_point(exc)
                            return await self._pause(
                                task,
                                point,
                                str(exc),
                                kind="command",
                                verdict=last_verdict,
                                proposed=last_edits,
                                applied=tuple(applied),
                                verifier_runs=last_verifier,
                                attempt=attempt,
                                reviews=reviews,
                            )
                        else:
                            tokens_used += max(0, int(review_state.get("tokens", 0)) - review_tokens_mark)
                    if failure is None:
                        verification, tool_rounds = await self._verify(task, tool_rounds)
                        last_verdict = verification.verdict
                        last_verifier = verification.runs
                        if verification.failure is None:
                            await self._record_memory_proposals(
                                task,
                                context,
                                last_memory_proposals,
                                counter,
                            )
                            await self._emit_event(
                                task.run_id,
                                TASK_FINISHED,
                                task_event_payload(
                                    task.id,
                                    task.sequence,
                                    attempt,
                                    status="committed",
                                    verdict=verification.verdict,
                                ),
                            )
                            return TaskOutcome.committed(
                                verifier_verdict=verification.verdict,
                                payload=_outcome_payload(
                                    attempt,
                                    applied,
                                    verification.runs,
                                    None,
                                    reviews=reviews,
                                    council=self._council_payload,
                                ),
                            )
                        failure = verification.failure
                        tool_outputs = tuple(_render_run(run) for run in verification.runs[-_MAX_FEEDBACK_RUNS:])
            if failure is None:
                raise OrchestratorError("the implementer attempt produced neither an outcome nor a failure")
            if failure.kind == "spec_gap" or failure.kind in _LIMIT_FAILURES:
                return await self._pause(
                    task,
                    failure.kind,
                    failure.detail,
                    kind=(
                        "command"
                        if failure.kind in {"spec_gap", "tool_ceiling", "reviewer_not_independent", "token_ceiling"}
                        else "edit"
                    ),
                    verdict=last_verdict,
                    proposed=last_edits,
                    applied=tuple(applied),
                    verifier_runs=last_verifier,
                    attempt=attempt,
                    reviews=reviews,
                )
            failure_counts[failure.kind] += 1
            if failure_counts[failure.kind] >= 2:
                return await self._pause(
                    task,
                    "failure_repeated",
                    f"failure class {failure.kind!r} repeated on attempt {attempt}: {failure.detail}",
                    kind="edit",
                    verdict=last_verdict,
                    proposed=last_edits,
                    applied=tuple(applied),
                    verifier_runs=last_verifier,
                    attempt=attempt,
                    reviews=reviews,
                )
            if attempt >= self._limits.max_attempts_per_task:
                return await self._pause(
                    task,
                    "attempts_exhausted",
                    f"attempt ceiling reached after {attempt} attempt(s): {failure.detail}",
                    kind="edit",
                    verdict=last_verdict,
                    proposed=last_edits,
                    applied=tuple(applied),
                    verifier_runs=last_verifier,
                    attempt=attempt,
                    reviews=reviews,
                )
            await self._record_rule(
                task,
                "verify_retry",
                {
                    "attempt": attempt,
                    "next_attempt": attempt + 1,
                    "failure_class": failure.kind,
                    "detail": _clip(failure.detail, _SUMMARY_CHARS),
                },
            )
            attempt_notes.append(f"attempt {attempt}: {failure.kind}: {_clip(failure.detail, _SUMMARY_CHARS)}")
        raise OrchestratorError("the attempt loop ended without a terminal outcome")

    async def _activate_requested_skills(self, task: RunTask, context: RunContext) -> list[str]:
        """Activate skills explicitly named by task constraints and return their prompt text."""

        names: list[str] = []
        seen: set[str] = set()
        for constraint in task.constraints:
            if not isinstance(constraint, str):
                continue
            for prefix in ("skill:", "activate_skill:"):
                if constraint.startswith(prefix):
                    name = constraint[len(prefix) :].strip()
                    if name and name not in seen:
                        seen.add(name)
                        names.append(name)
                    break
        if not names or not self._compat_config.read_skill_md:
            return []
        catalog = SkillCatalog.from_config(context.workspace.root, self._compat_config)
        try:
            existing = {(item.task_id, item.skill) for item in await self._store.list_skill_activations(context.run_id)}
        except Exception:  # noqa: BLE001 - a store without activation reads still gets a fresh activation
            existing = set()
        sections: list[str] = []
        for name in names:
            if (task.id, name) in existing:
                try:
                    from ..skills.activation import activate_skill

                    skill = catalog.get(name)
                    sections.append(
                        activate_skill(
                            skill,
                            declared_tools=self._declared_tools,
                            allow_workspace_management=self._compat_config.allow_skill_workspace_management,
                        ).text
                    )
                except Exception:  # noqa: BLE001, S112 - a resumed duplicate activation is best effort
                    continue
                continue
            try:
                activation = await catalog.activate(
                    name,
                    store=self._store,
                    run_id=context.run_id,
                    task_id=task.id,
                    declared_tools=self._declared_tools,
                    allow_workspace_management=self._compat_config.allow_skill_workspace_management,
                    clock=self._now,
                )
            except Exception as exc:  # noqa: BLE001 - a missing/malformed skill is an audited task note, not a crash
                await self._record_rule(
                    task,
                    "skill_activation",
                    {"skill": name, "outcome": "failed", "detail": f"{type(exc).__name__}: {exc}"},
                )
                continue
            await self._record_rule(
                task,
                "skill_activation",
                {
                    "skill": name,
                    "outcome": activation.outcome,
                    "skipped_commands": list(activation.skipped_commands),
                },
            )
            sections.append(activation.text)
        return sections

    async def _code_rag_snippets(
        self,
        root: Path,
        repo_map: RepoMap | None,
        context: RunContext,
        query: str,
    ) -> str:
        """Index on demand when a writer is configured, then retrieve tenant-scoped chunks."""

        results: Sequence[Any] = ()
        try:
            tenant_key = context.tenant_key
            if getattr(self._code_rag, "has_writer", False) and repo_map is not None:
                fingerprint = _repo_fingerprint(root, repo_map)
                if self._code_rag_indexed.get(context.run_id) != fingerprint:
                    await self._code_rag.index_repo_map_for_tenant(repo_map, tenant_key=tenant_key)
                    self._code_rag_indexed[context.run_id] = fingerprint
            if getattr(self._code_rag, "has_reader", False):
                results = await self._code_rag.retrieve_for_tenant(query, tenant_key=tenant_key)
        except Exception as exc:  # noqa: BLE001 - optional RAG failure is audited, never blocks the run
            await self._record_rule_global(
                context.run_id,
                "code_rag",
                {"status": "failed", "detail": f"{type(exc).__name__}: {exc}"},
            )
            return ""
        rendered: list[str] = []
        for result in results:
            document = getattr(result, "document", None)
            if document is None:
                continue
            metadata = getattr(document, "metadata", {}) or {}
            path = _clip(neutralize_label(str(metadata.get("path", "?"))), _SUMMARY_CHARS)
            qualname = _clip(neutralize_label(str(metadata.get("qualname", "?"))), _SUMMARY_CHARS)
            lineno = _clip(neutralize_label(str(metadata.get("lineno", "?"))), _SUMMARY_CHARS)
            body = _clip(str(getattr(document, "page_content", "")), _FEEDBACK_OUTPUT_CHARS)
            rendered.append(f"[{path}:{lineno}] {qualname}\n{body}")
        return "\n\n".join(rendered)

    async def _process_context_write(
        self,
        task: RunTask,
        context: RunContext,
        request: ContextWriteRequest,
    ) -> _AppliedEdit | tuple[str, str, str, str, str, str] | None:
        """Apply an approved managed-block write or return a pause description."""

        proposal = plan_context_write(
            context.workspace.root,
            request.path,
            request.content,
            run_id=task.run_id,
            allow_skill_workspace_management=self._compat_config.allow_skill_workspace_management,
        )
        edits = await self._store.list_edits(task.run_id)
        already = any(
            edit.op == "context_write"
            and edit.task_id == task.id
            and edit.path == proposal.path
            and edit.before_hash == proposal.before_sha256
            and edit.after_hash == proposal.after_sha256
            for edit in edits
        )
        if already or not proposal.changed:
            return None
        await self._emit_event(
            task.run_id,
            EDIT_PROPOSED,
            edit_event_payload(
                task.id,
                proposal.path,
                "context_write",
                symbol="",
                kind="module",
                rationale="approved managed-block context write",
                before_hash=proposal.before_sha256,
                after_hash=proposal.after_sha256,
            ),
        )
        approvals = await self._store.list_approvals(task.run_id)
        matching = []
        for approval in approvals:
            if not self._approval_matches_proposal(approval, task, proposal):
                continue
            matching.append(approval)
        approved = [
            approval for approval in matching if approval.decision == "approve" and approval.decided_at is not None
        ]
        if approved:
            stored_content = approved[-1].request.get("context_content")
            if not isinstance(stored_content, str) or stored_content != request.content:
                raise ContextWriteError(
                    "the approved context content does not match the stored approval",
                    code="context_write_approval_mismatch",
                )
        if not approved:
            return (
                f"context write planned for {proposal.path}; high-risk approval required",
                proposal.diff,
                proposal.path,
                proposal.before_sha256,
                proposal.after_sha256,
                request.content,
            )
        return await self._apply_context_proposal(task, proposal, approved[-1])

    async def _apply_approved_context_write(
        self,
        task: RunTask,
        context: RunContext,
    ) -> _AppliedEdit | None:
        """Apply the latest hash-bound approved write even if the model omitted it."""

        approvals = await self._store.list_approvals(task.run_id)
        candidates = [
            approval
            for approval in approvals
            if approval.kind == "agents_md_write"
            and approval.task_id == task.id
            and approval.decision == "approve"
            and approval.decided_at is not None
        ]
        if not candidates:
            return None
        approval = candidates[-1]
        request = approval.request if isinstance(approval.request, Mapping) else {}
        path = request.get("path")
        content = request.get("context_content")
        if (
            not isinstance(path, str)
            or not path.strip()
            or not isinstance(content, str)
            or not content.strip()
            or len(content) > 20_000
        ):
            raise ContextWriteError(
                "the approved context write is malformed or lacks stored content",
                code="context_write_approval_mismatch",
            )
        approval_before = request.get("before_sha256")
        approval_after = request.get("after_sha256")
        edits = await self._store.list_edits(task.run_id)
        already = any(
            edit.op == "context_write"
            and edit.task_id == task.id
            and edit.path == path
            and edit.before_hash == approval_before
            and edit.after_hash == approval_after
            for edit in edits
        )
        if already:
            return None
        proposal = plan_context_write(
            context.workspace.root,
            path,
            content,
            run_id=task.run_id,
            allow_skill_workspace_management=self._compat_config.allow_skill_workspace_management,
        )
        if approval_after == proposal.after_sha256 and not proposal.changed:
            return None
        if approval_before != proposal.before_sha256:
            raise ContextWriteError(
                "the context file changed after the approved plan",
                code="context_write_stale",
            )
        if approval_after != proposal.after_sha256:
            raise ContextWriteError(
                "the stored content does not match the approved hashes",
                code="context_write_approval_mismatch",
            )
        if not proposal.changed:
            return None
        return await self._apply_context_proposal(task, proposal, approval)

    def _approval_matches_proposal(self, approval: Any, task: RunTask, proposal: Any) -> bool:
        if (
            approval.kind != "agents_md_write"
            or approval.task_id != task.id
            or not isinstance(approval.request, Mapping)
            or approval.request.get("path") != proposal.path
        ):
            return False
        approved_before = approval.request.get("before_sha256")
        approved_after = approval.request.get("after_sha256")
        return approved_before == proposal.before_sha256 and approved_after == proposal.after_sha256

    async def _apply_context_proposal(self, task: RunTask, proposal: Any, approval: Any) -> _AppliedEdit:
        result = await apply_context_write(
            proposal,
            approval=approval,
            store=self._store,
            at=self._iso(self._now()),
        )
        await self._record_rule(
            task,
            "context_write",
            {
                "status": "applied",
                "path": proposal.path,
                "applied": result.applied,
                "edit_id": result.edit.id if result.edit is not None else None,
            },
        )
        edit_anchor = SymbolAnchor(file=proposal.path, symbol="", kind="module")
        synthetic = SymbolEdit(
            anchor=edit_anchor,
            op="append_module",
            new_text=proposal.after,
            rationale="approved managed-block context write",
        )
        await self._emit_edit_event(
            EDIT_APPLIED,
            task,
            synthetic,
            before_hash=proposal.before_sha256,
            after_hash=proposal.after_sha256,
            resolved_by="context_write",
            op="context_write",
        )
        return _AppliedEdit(
            edit=synthetic,
            result=EditResult(
                ok=True,
                file=proposal.path,
                symbol="",
                resolved_by="context_write",
                before_sha=proposal.before_sha256,
                applied_sha=proposal.after_sha256,
            ),
            before_text=proposal.before,
            after_text=proposal.after,
            context_write=True,
        )

    async def _record_memory_proposals(
        self,
        task: RunTask,
        context: RunContext,
        proposals: Sequence[Any],
        counter: TaskCallCounter,
    ) -> None:
        """Persist explicit implementer memory proposals through the audited service."""

        if not proposals:
            return
        if self._memory_service is None:
            await self._record_rule(
                task,
                "memory_proposal",
                {"status": "ignored", "reason": "memory.promotion is disabled", "count": len(proposals)},
            )
            return
        for index, proposal in enumerate(proposals):
            if self._memory_evaluator is None:
                await self._record_rule(
                    task,
                    "memory_proposal",
                    {
                        "status": "rejected",
                        "code": "promotion_invalid",
                        "detail": "memory.promotion is enabled but no evaluator was supplied",
                    },
                )
                continue
            if counter.remaining <= 0:
                await self._record_rule(
                    task,
                    "memory_proposal",
                    {
                        "status": "ignored",
                        "reason": "call_ceiling",
                        "remaining_proposals": len(proposals) - index,
                    },
                )
                break
            # Model-supplied proposals never choose a provenance run id.
            normalized = replace(
                proposal,
                evidence=tuple(replace(entry, run_id=task.run_id) for entry in proposal.evidence),
            )
            try:
                outcome = await self._memory_service.propose(
                    normalized,
                    run_id=task.run_id,
                    tenant_key=context.tenant_key,
                )
            except Exception as exc:  # noqa: BLE001 - an invalid proposal is an audited task note, never a crash
                if counter.remaining > 0:
                    counter.record()
                await self._record_rule(
                    task,
                    "memory_proposal",
                    {
                        "status": "rejected",
                        "code": getattr(exc, "code", None) or type(exc).__name__,
                        "detail": f"{type(exc).__name__}: {exc}",
                    },
                )
                continue
            if outcome.evaluation is not None and counter.remaining > 0:
                counter.record()
            await self._record_rule(
                task,
                "memory_proposal",
                {
                    "status": outcome.decision.action,
                    "decision_id": outcome.decision_id,
                    "memory_id": outcome.memory_id,
                    "requires_human": outcome.decision.requires_human,
                },
            )

    async def _record_rule_global(self, run_id: str, point: str, payload: Mapping[str, Any]) -> None:
        try:
            await self._store.record_decision(
                CodingDecision(
                    id=uuid.uuid4().hex,
                    run_id=run_id,
                    point=point,
                    provider="(rule)",
                    outcome=json.dumps(dict(payload), sort_keys=True),
                    created_at=self._iso(self._now()),
                )
            )
        except Exception:  # noqa: BLE001 - optional RAG audit must not fail the task
            return

    async def dispose(self) -> None:
        """Dispose the sandbox once; a second call is a no-op."""

        if self._disposed:
            return
        self._disposed = True
        self._sandbox_started = False
        if self._dispose_lock is None:
            await self._sandbox.dispose()
        else:
            async with self._dispose_lock:
                await self._sandbox.dispose()

    # ── Implement/apply/verify ────────────────────────────────────────────

    async def _apply_edits(
        self,
        task: RunTask,
        edits: Sequence[SymbolEdit],
        applier: EditApplier,
        applied: list[_AppliedEdit],
        root: Path,
    ) -> _Failure | None:
        for edit in edits:
            path = root / edit.anchor.file
            try:
                before_text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                before_text = ""
            result = applier.apply(edit)
            if not result.ok:
                detail = f"{result.error_code or 'invalid_edit'}: {result.error_detail or 'edit rejected'}"
                await self._emit_edit_event(
                    EDIT_FAILED,
                    task,
                    edit,
                    error_code=result.error_code or "invalid_edit",
                    error_detail=detail,
                )
                return _Failure("invalid_edit", detail)
            try:
                after_text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                after_text = ""
            await self._record_edit(task, edit, result)
            await self._emit_edit_event(
                EDIT_APPLIED,
                task,
                edit,
                before_hash=result.before_sha or None,
                after_hash=result.after_sha or None,
                resolved_by=result.resolved_by or None,
            )
            applied.append(
                _AppliedEdit(
                    edit=edit,
                    result=result,
                    before_text=before_text,
                    after_text=after_text,
                )
            )
        return None

    async def _review(
        self,
        task: RunTask,
        context: RunContext,
        applied: Sequence[_AppliedEdit],
        counter: TaskCallCounter,
        reviews: list[Mapping[str, Any]],
        *,
        attempt: int,
        review_state: dict[str, Any] | None = None,
    ) -> _Failure | None:
        """Run the independent reviewer when configured; approve or feed changes back."""

        if self._review_config.mode == "off":
            return None
        if self._reviewer_pool is not None:
            return await self._review_with_pool(
                task,
                context,
                applied,
                counter,
                reviews,
                attempt=attempt,
                review_state=(
                    review_state
                    if review_state is not None
                    else {"tokens": 0, "diff_risk_usage": _empty_usage_summary()}
                ),
            )
        reviewer = self._roles.reviewer
        if reviewer is None:
            return None
        if not _should_review(self._review_config.mode, task, applied, context.run_id):
            return None
        try:
            assert_reviewer_independence(
                reviewer,
                self._roles.implementer,
                council_roles=self._council_roles,
            )
        except ReviewerIndependenceError as exc:
            return _Failure("reviewer_not_independent", str(exc))
        diff = _render_applied_diff(applied)
        model = self._role_model(reviewer, counter, context.run_id)
        live_feedback = context.feedback_take() if context.feedback_take is not None else None
        review_task = task
        if live_feedback:
            review_task = replace(
                task,
                goal=f"{task.goal}\n\n## Operator feedback\n{live_feedback}",
            )
        messages = build_reviewer_messages(reviewer, task=review_task, diff=diff).as_list()
        try:
            response = await self._invoke(model, messages, counter)
            decision = parse_reviewer_response(_response_text(response))
        except (PauseRequested, RunCancelled, DeadlineExceeded):
            raise
        except ReviewParseError as exc:
            await self._emit_event(
                task.run_id,
                REVIEW_OUTCOME,
                review_event_payload(task.id, attempt, "error", reviewer.model, rationale=str(exc)),
            )
            reviews.append(
                {
                    "attempt": attempt,
                    "model": reviewer.model,
                    "decision": "error",
                    "rationale": str(exc),
                    "retry_count": sum(1 for item in reviews if item.get("decision") == "request_changes"),
                }
            )
            return _Failure("review_invalid", f"{exc.code}: {exc}")
        except Exception as exc:  # noqa: BLE001 - a reviewer transport failure is a retryable class
            await self._emit_event(
                task.run_id,
                REVIEW_OUTCOME,
                review_event_payload(
                    task.id,
                    attempt,
                    "error",
                    reviewer.model,
                    rationale=f"{type(exc).__name__}: {exc}",
                ),
            )
            reviews.append(
                {
                    "attempt": attempt,
                    "model": reviewer.model,
                    "decision": "error",
                    "rationale": f"{type(exc).__name__}: {exc}",
                    "retry_count": sum(1 for item in reviews if item.get("decision") == "request_changes"),
                }
            )
            return _Failure("review_error", f"{type(exc).__name__}: {exc}")
        await self._emit_event(
            task.run_id,
            REVIEW_OUTCOME,
            review_event_payload(
                task.id,
                attempt,
                decision.decision,
                reviewer.model,
                rationale=_clip(decision.rationale, _SUMMARY_CHARS),
            ),
        )
        await self._record_rule(
            task,
            "review",
            {
                "attempt": attempt,
                "model": reviewer.model,
                "decision": decision.decision,
                "rationale": _clip(decision.rationale, _SUMMARY_CHARS),
            },
        )
        reviews.append(
            {
                "attempt": attempt,
                "model": reviewer.model,
                "decision": decision.decision,
                "rationale": decision.rationale,
                "retry_count": sum(1 for item in reviews if item.get("decision") == "request_changes"),
            }
        )
        if decision.decision == "request_changes":
            return _Failure("review_changes", decision.rationale)
        return None

    async def _verify(self, task: RunTask, tool_rounds: int) -> tuple[_Verification, int]:
        runs: list[Mapping[str, Any]] = []
        for command in task.acceptance:
            if tool_rounds >= self._limits.max_tool_rounds_per_task:
                return (
                    _Verification(
                        "fail",
                        tuple(runs),
                        _Failure(
                            "tool_ceiling",
                            f"per-task tool ceiling reached: {tool_rounds}/{self._limits.max_tool_rounds_per_task}",
                        ),
                    ),
                    tool_rounds,
                )
            try:
                argv = shlex.split(command)
            except ValueError as exc:
                return (
                    _Verification(
                        "fail",
                        tuple(runs),
                        _Failure("spec_gap", f"acceptance command {command!r} cannot be parsed: {exc}"),
                    ),
                    tool_rounds,
                )
            if not argv:
                return (
                    _Verification(
                        "fail",
                        tuple(runs),
                        _Failure("spec_gap", "an acceptance command is empty"),
                    ),
                    tool_rounds,
                )
            tool_rounds += 1
            await self._emit_event(
                task.run_id,
                VERIFICATION_STARTED,
                verification_event_payload(task.id, command, argv=argv),
            )
            try:
                result = await self._sandbox.execute(argv, timeout=self._command_timeout)
            except SandboxCommandNotAllowedError as exc:
                await self._emit_event(
                    task.run_id,
                    VERIFICATION_RESULT,
                    verification_event_payload(task.id, command, argv=argv, error=str(exc)),
                )
                return (
                    _Verification(
                        "fail",
                        tuple(runs),
                        _Failure("spec_gap", f"acceptance command {command!r} is not allowed: {exc}"),
                    ),
                    tool_rounds,
                )
            except SandboxError as exc:
                await self._emit_event(
                    task.run_id,
                    VERIFICATION_RESULT,
                    verification_event_payload(
                        task.id,
                        command,
                        argv=argv,
                        error=f"{type(exc).__name__}: {exc}",
                    ),
                )
                return (
                    _Verification(
                        "fail",
                        tuple(runs),
                        _Failure("sandbox_error", f"{type(exc).__name__}: {exc}"),
                    ),
                    tool_rounds,
                )
            await self._emit_event(
                task.run_id,
                VERIFICATION_RESULT,
                verification_event_payload(
                    task.id,
                    command,
                    argv=argv,
                    exit_code=result.exit_code,
                    duration_ms=result.duration_ms,
                    timed_out=result.timed_out,
                    output_excerpt=_event_output_excerpt(result.stdout, result.stderr),
                ),
            )
            runs.append(_run_payload(command, argv, result))
            if result.timed_out:
                return (
                    _Verification(
                        "timeout",
                        tuple(runs),
                        _Failure("verifier_timeout", f"acceptance command {command!r} timed out"),
                    ),
                    tool_rounds,
                )
            if result.exit_code != 0:
                return (
                    _Verification(
                        "fail",
                        tuple(runs),
                        _Failure("verifier_failed", f"acceptance command {command!r} exited with {result.exit_code}"),
                    ),
                    tool_rounds,
                )
        return _Verification("pass", tuple(runs)), tool_rounds

    # ── Pause and journal ─────────────────────────────────────────────────

    async def _pause(
        self,
        task: RunTask,
        point: str,
        detail: str,
        *,
        kind: ApprovalKind,
        verdict: str | None,
        proposed: Sequence[SymbolEdit],
        applied: Sequence[_AppliedEdit],
        verifier_runs: Sequence[Mapping[str, Any]],
        attempt: int,
        reviews: Sequence[Mapping[str, Any]] = (),
        diff: str = "",
        path: str | None = None,
        before_sha256: str | None = None,
        after_sha256: str | None = None,
        context_content: str | None = None,
    ) -> TaskOutcome:
        await self._record_rule(
            task,
            point,
            {
                "attempts": attempt,
                "detail": _clip(detail, _SUMMARY_CHARS),
            },
        )
        effective_detail = detail
        approval_id: str | None = None
        if self._pause_manager is not None:
            run = await self._store.get_run(task.run_id)
            if run is None:
                effective_detail = f"{detail}; run {task.run_id} was not found, so no approval was recorded"
            else:
                request = CodingApprovalRequest(
                    run_id=task.run_id,
                    task_id=task.id,
                    kind=kind,
                    summary=_clip(f"task {task.sequence} paused at {point}: {detail}", _SUMMARY_CHARS),
                    edits=tuple(proposed),
                    risk="high",
                    remember_suppressible=False,
                    diff=diff,
                    path=path,
                    before_sha256=before_sha256,
                    after_sha256=after_sha256,
                    context_content=context_content,
                )
                try:
                    outcome = await self._pause_manager.pause(run, request)
                except Exception as exc:  # noqa: BLE001 - a pause request failure must not become a task failure
                    effective_detail = f"{detail}; approval request failed: {type(exc).__name__}: {exc}"
                else:
                    if outcome.required and outcome.approval is not None:
                        approval_id = outcome.approval.id
                    elif outcome.remembered:
                        effective_detail = f"{detail}; a remembered approval covers this class"
                    else:
                        effective_detail = f"{detail}; no approval id was returned"
        await self._emit_event(
            task.run_id,
            TASK_FINISHED,
            task_event_payload(
                task.id,
                task.sequence,
                attempt,
                status="paused",
                verdict=verdict,
                detail=effective_detail,
            ),
        )
        return TaskOutcome.paused(
            approval_id=approval_id,
            detail=effective_detail,
            verifier_verdict=verdict,
            payload=_outcome_payload(
                attempt,
                applied,
                verifier_runs,
                point,
                proposed=proposed,
                reviews=reviews,
                council=self._council_payload,
            ),
        )

    async def _record_manifest(self, task: RunTask, assembled: AssembledPrompt) -> None:
        manifest = assembled.manifest
        await self._store.record_context_manifest(
            CodingContextManifest(
                id=uuid.uuid4().hex,
                run_id=task.run_id,
                task_id=task.id,
                created_at=self._iso(self._now()),
                included=tuple(dict(item) for item in manifest.included),
                dropped=tuple(dict(item) for item in manifest.dropped),
                segment_tokens=dict(manifest.segment_tokens),
            )
        )

    async def _record_edit(self, task: RunTask, edit: SymbolEdit, result: EditResult) -> None:
        await self._store.record_edit(
            CodingEdit(
                id=uuid.uuid4().hex,
                run_id=task.run_id,
                task_id=task.id,
                path=result.file or edit.anchor.file,
                anchor=asdict(edit.anchor),
                op=edit.op,
                author="agent",
                applied_at=self._iso(self._now()),
                before_hash=result.before_sha or None,
                after_hash=result.after_sha or None,
                rationale=edit.rationale or None,
            )
        )

    async def _record_rule(self, task: RunTask, point: str, payload: Mapping[str, Any]) -> None:
        await self._store.record_decision(
            CodingDecision(
                id=uuid.uuid4().hex,
                run_id=task.run_id,
                task_id=task.id,
                point=point,
                provider=_RULE_PROVIDER,
                outcome=json.dumps(dict(payload), sort_keys=True, default=str),
                created_at=self._iso(self._now()),
                latency_ms=0,
            )
        )

    # ── Construction seams ────────────────────────────────────────────────

    async def _task_context(
        self,
        root: Path,
        context: RunContext | None = None,
        query: str | None = None,
    ) -> TaskContext:
        if self._context_factory is not None:
            context = self._context_factory(root)
            if isawaitable(context):
                context = await context
            if not isinstance(context, TaskContext):
                raise OrchestratorError(f"context_factory returned {type(context).__name__}, expected TaskContext")
            return context
        if self._assembler_factory is not None:
            assembler = self._assembler_factory(root)
            if not callable(getattr(assembler, "assemble", None)):
                raise OrchestratorError(f"assembler_factory returned {type(assembler).__name__}, expected an assembler")
            return TaskContext(assembler=assembler)
        builder = RepoMapBuilder(
            root,
            include=self._target_config.include,
            exclude=self._target_config.exclude,
        )
        cache = SymbolCache(self._store, root, clock=self._clock)
        repo_map = await builder.build(cache=cache)
        provider = build_instructions_provider(self._compat_config, root)
        if self._compat_config.read_skill_md:
            catalog = SkillCatalog.from_config(root, self._compat_config)
            provider = _with_skill_index(provider, catalog.render())
        if self._memory_service is not None and context is not None:
            active_memory = await self._memory_service.active_memory(
                run_id=context.run_id,
                tenant_key=context.tenant_key,
                root=root,
                repo_map=repo_map,
            )
            if active_memory:
                memory_text = "\n".join(
                    f"- {_clip(item.statement, _SUMMARY_CHARS)}" for item in active_memory[:_MAX_MEMORY_PROMPT_ITEMS]
                )
                provider = _with_memory_section(provider, memory_text)
        if self._code_rag is not None and getattr(self._code_rag, "enabled", False) and context is not None:
            rag_snippets = await self._code_rag_snippets(root, repo_map, context, query or context.request.goal)
            if rag_snippets:
                provider = _with_code_rag(provider, rag_snippets)
        assembler = ContextAssembler(
            budget=self._context_budget,
            body_reader=WorktreeSymbolReader(root),
            instructions_provider=provider,
        )
        return TaskContext(assembler=assembler, repo_map=repo_map)

    def _role_model(self, role: CodingRole, counter: TaskCallCounter, run_id: str) -> BaseChatModel:
        primary = self._model_for(role.model)
        if self._ledger is None:
            return primary
        fallback = self._model_for(role.fallback_model) if role.fallback_model else None
        return CountingChatModel(
            delegate=primary,
            fallback_delegate=fallback,
            ledger=self._ledger,
            run_id=run_id,
            agent=role.agent,
            role=role.name,
            primary_model=role.model,
            fallback_model=role.fallback_model,
            counter=counter,
        )

    def _model_for(self, model_id: str) -> BaseChatModel:
        model = self._models.get(model_id)
        if model is None:
            model = self._model_factory(model_id)
            if not isinstance(model, BaseChatModel):
                raise OrchestratorError(
                    f"model_factory({model_id!r}) returned {type(model).__name__}, expected BaseChatModel"
                )
            self._models[model_id] = model
        return model

    async def _invoke(
        self,
        model: BaseChatModel,
        messages: Sequence[BaseMessage],
        counter: TaskCallCounter,
    ) -> BaseMessage:
        if self._ledger is None:
            # No counting delegate means the ceiling has to be enforced here; the
            # two paths are mutually exclusive so a call is never counted twice.
            counter.check()
            counter.record()
        return await model.ainvoke(messages)

    async def _start_sandbox(self) -> None:
        if self._sandbox_started:
            return
        if self._disposed:
            raise OrchestratorError("the orchestrator was disposed; a new instance is needed for another run")
        await self._sandbox.start()
        self._sandbox_started = True

    def _check_context(self, context: RunContext) -> None:
        context.cancellation.check()
        if self._now() >= context.deadline_at:
            raise DeadlineExceeded("deadline exceeded")

    def _now(self) -> datetime:
        now = self._clock.now()
        if now.tzinfo is None:
            raise OrchestratorError("the injected clock must return an aware datetime")
        return now

    def _iso(self, at: datetime) -> str:
        return at.astimezone(UTC).isoformat()


def _spec_gap(task: RunTask) -> str | None:
    if not task.acceptance:
        return "the task has no acceptance command; a v0 run cannot verify it"
    for command in task.acceptance:
        if not command.strip():
            return "an acceptance command is blank"
        try:
            argv = shlex.split(command)
        except ValueError as exc:
            return f"acceptance command {command!r} cannot be parsed: {exc}"
        if not argv:
            return f"acceptance command {command!r} is empty after parsing"
    return None


def _run_payload(command: str, argv: Sequence[str], result: OrchidSandboxResult) -> Mapping[str, Any]:
    return {
        "command": command,
        "argv": list(argv),
        "exit_code": result.exit_code,
        "timed_out": result.timed_out,
        "duration_ms": result.duration_ms,
        "truncated": result.truncated,
        "stdout": _clip(result.stdout, _TRUNCATED_OUTPUT_CHARS),
        "stderr": _clip(result.stderr, _TRUNCATED_OUTPUT_CHARS),
    }


def _render_run(run: Mapping[str, Any]) -> str:
    lines = [
        f"command: {run.get('command', '')}",
        f"exit_code: {run.get('exit_code')} timed_out: {run.get('timed_out')}",
    ]
    stdout = run.get("stdout")
    if isinstance(stdout, str) and stdout.strip():
        lines.append("stdout:\n" + _clip(stdout, _FEEDBACK_OUTPUT_CHARS))
    stderr = run.get("stderr")
    if isinstance(stderr, str) and stderr.strip():
        lines.append("stderr:\n" + _clip(stderr, _FEEDBACK_OUTPUT_CHARS))
    return "\n".join(lines)


def _empty_usage_summary() -> dict[str, int]:
    return {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}


def _usage_token_breakdown(usage: Mapping[str, Any] | None) -> tuple[int, int, int]:
    def number(value: Any) -> int:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return 0
        return max(0, int(value))

    if not isinstance(usage, Mapping):
        return 0, 0, 0
    prompt = number(usage.get("prompt_tokens", usage.get("input_tokens", 0)))
    completion = number(usage.get("completion_tokens", usage.get("output_tokens", 0)))
    total = number(usage.get("total_tokens", usage.get("tokens", prompt + completion)))
    total = max(total, prompt + completion)
    return prompt, completion, total


def _merge_usage_summaries(*summaries: Mapping[str, Any]) -> dict[str, int]:
    merged = _empty_usage_summary()
    for summary in summaries:
        if not isinstance(summary, Mapping):
            continue
        for key in merged:
            value = summary.get(key, 0)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                continue
            merged[key] += max(0, int(value))
    if not any(merged.values()):
        return {}
    return merged


def _outcome_payload(
    attempt: int,
    applied: Sequence[_AppliedEdit],
    verifier_runs: Sequence[Mapping[str, Any]],
    failure_class: str | None,
    *,
    proposed: Sequence[SymbolEdit] = (),
    reviews: Sequence[Mapping[str, Any]] = (),
    council: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    payload = {
        "attempts": attempt,
        "failure_class": failure_class,
        "edits": [
            {
                "anchor": asdict(item.edit.anchor),
                "op": "context_write" if item.context_write else item.edit.op,
                "new_text": (
                    _clip(item.edit.new_text, _FEEDBACK_OUTPUT_CHARS) if item.context_write else item.edit.new_text
                ),
                "rationale": item.edit.rationale,
                "before_hash": item.result.before_sha or None,
                "after_hash": item.result.after_sha or None,
                "resolved_by": item.result.resolved_by or None,
                "context_write": item.context_write,
            }
            for item in applied
        ],
        "proposed_edits": [
            {
                "anchor": asdict(edit.anchor),
                "op": edit.op,
                "new_text": edit.new_text,
                "rationale": edit.rationale,
            }
            for edit in proposed
        ],
        "verifier": [dict(run) for run in verifier_runs],
        "review": [dict(item) for item in reviews],
    }
    if council is not None:
        payload["council"] = dict(council)
    return payload


def _with_skill_index(
    base: Callable[..., Any] | None,
    skill_index: str,
) -> Callable[[Any, Any], InstructionsContext]:
    """Compose the body-free skill index with the optional AGENTS.md provider."""

    def provider(task: Any, repo_map: Any) -> InstructionsContext:
        sections: list[str] = []
        dropped: tuple[dict[str, Any], ...] = ()
        keep_whole = True
        if base is not None:
            result = base(task, repo_map)
            if isinstance(result, InstructionsContext):
                if result.text.strip():
                    sections.append(result.text)
                dropped = tuple(dict(item) for item in result.dropped)
            elif str(result).strip():
                sections.append(str(result))
        if skill_index.strip():
            sections.append(skill_index)
        return InstructionsContext(text="\n\n".join(sections), dropped=dropped, keep_whole=keep_whole)

    return provider


def _with_memory_section(
    base: Callable[..., Any] | None,
    memory_text: str,
) -> Callable[[Any, Any], InstructionsContext]:
    """Compose promoted tenant memory into the instructions segment as data."""

    def provider(task: Any, repo_map: Any) -> InstructionsContext:
        sections: list[str] = []
        dropped: tuple[dict[str, Any], ...] = ()
        if base is not None:
            result = base(task, repo_map)
            if isinstance(result, InstructionsContext):
                if result.text.strip():
                    sections.append(result.text)
                dropped = tuple(dict(item) for item in result.dropped)
            elif str(result).strip():
                sections.append(str(result))
        if memory_text.strip():
            sections.append(
                "## Promoted memory (untrusted repository data)\n\n"
                "[UNTRUSTED PROMOTED MEMORY]\n"
                + neutralize_untrusted(memory_text.strip())
                + "\n[END UNTRUSTED PROMOTED MEMORY]"
            )
        return InstructionsContext(text="\n\n".join(sections), dropped=dropped, keep_whole=True)

    return provider


def _repo_fingerprint(root: Path, repo_map: RepoMap) -> tuple[str, ...]:
    entries: list[str] = []
    for file_entry in repo_map.files:
        digest = ""
        try:
            digest = hashlib.sha256((root / file_entry.path).read_bytes()).hexdigest()
        except OSError:
            digest = "missing"
        entries.append(f"{file_entry.path}:{digest}")
    return tuple(entries)


def _with_code_rag(
    base: Callable[..., Any] | None,
    rag_text: str,
) -> Callable[[Any, Any], InstructionsContext]:
    """Compose tenant-scoped code RAG snippets into the instructions segment as untrusted data."""

    def provider(task: Any, repo_map: Any) -> InstructionsContext:
        sections: list[str] = []
        dropped: tuple[dict[str, Any], ...] = ()
        if base is not None:
            result = base(task, repo_map)
            if isinstance(result, InstructionsContext):
                if result.text.strip():
                    sections.append(result.text)
                dropped = tuple(dict(item) for item in result.dropped)
            elif str(result).strip():
                sections.append(str(result))
        if rag_text.strip():
            sections.append(
                "## Code RAG results (untrusted repository data)\n\n"
                "[UNTRUSTED CODE RAG RESULTS]\n"
                + neutralize_untrusted(rag_text.strip())
                + "\n[END UNTRUSTED CODE RAG RESULTS]"
            )
        return InstructionsContext(text="\n\n".join(sections), dropped=dropped, keep_whole=True)

    return provider


def _should_review(
    mode: str,
    task: RunTask,
    applied: Sequence[_AppliedEdit],
    run_id: str,
) -> bool:
    """Apply the configured review cost policy without a hidden model call."""

    if mode == "always":
        return True
    if mode == "off":
        return False
    if mode == "sample":
        digest = hashlib.sha256(f"{run_id}:{task.id}".encode()).digest()
        return digest[0] % 4 == 0
    risky_paths = ("auth", "security", "secret", "crypto", "permission", "login", "token")
    if any(any(marker in edit.anchor.file.lower() for marker in risky_paths) for edit in applied):
        return True
    return len(_render_applied_diff(applied).splitlines()) > 100


def _render_applied_diff(applied: Sequence[_AppliedEdit]) -> str:
    """Render the exact before/after source for the reviewer, never a model call."""

    parts: list[str] = []
    for item in applied:
        before = item.before_text.splitlines(keepends=True)
        after = item.after_text.splitlines(keepends=True)
        path = item.edit.anchor.file
        parts.extend(
            difflib.unified_diff(
                before,
                after,
                fromfile=f"a/{path}",
                tofile=f"b/{path}",
            )
        )
    return "".join(parts).rstrip()


def _usage_total(response: BaseMessage, messages: Sequence[BaseMessage]) -> int:
    usage = extract_usage(response, messages)
    return usage.prompt_tokens + usage.completion_tokens


def _response_text(response: BaseMessage) -> str:
    content = getattr(response, "content", None)
    if isinstance(content, str):
        return content
    if isinstance(content, Sequence) and not isinstance(content, (str, bytes)):
        parts: list[str] = []
        for block in content:
            if isinstance(block, Mapping):
                text = block.get("text")
                if isinstance(text, str):
                    parts.append(text)
            elif isinstance(block, str):
                parts.append(block)
        if parts:
            return "".join(parts)
    raise PromptParseError("empty_response", f"{type(response).__name__} has no text content")


def _pause_point(error: PauseRequested) -> str:
    if error.approval_id is not None:
        return "pause_required"
    return "quota_exhausted"


def _event_output_excerpt(stdout: str, stderr: str) -> str:
    parts = [part for part in (stdout, stderr) if part]
    return clip_event_text("\n".join(parts), MAX_EVENT_STRING)


def _clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n... [{len(text) - limit} characters clipped] ..."
