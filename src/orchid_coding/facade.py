"""The in-process coding facade: composition root, lifecycle and error mapping.

``OrchidCodingAgent`` is the package's public entry point. It validates one
configuration, composes the store, workspace, sandbox, roles, orchestrator and
pause manager, and owns no run state of its own: every start or resume builds a
fresh session with a fresh sandbox and lets :class:`OrchidCodingRun` persist the
lifecycle. A resumed run in a new process therefore re-attaches through
``WorkspaceGit.load`` and never reuses a disposed sandbox or orchestrator.

The facade writes no chat row, no checkpoint and no agent graph state. It also
never calls a model on its own: models are built lazily by the orchestrator for
the role calls a task actually needs. The CLI imports this module; this module
never imports the CLI or the HTTP API.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import math
import uuid
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar, Protocol, Self

from orchid_ai.config import OrchidAgentsConfig
from orchid_ai.llm_factory import build_chat_model

from .agents.roles import CodingRoles, ReviewerIndependenceError, assert_reviewer_independence, resolve_roles
from .compat.context_write import (
    ContextWriteError,
    ContextWriteProposal,
    ContextWriteResult,
    resolve_context_write_target,
)
from .compat.context_write import (
    apply_context_write as _apply_context_write,
)
from .compat.context_write import (
    plan_context_write as _plan_context_write,
)
from .config.loader import CodingConfigError, load_coding_config
from .config.schema import CodingConfig, PromotionConfig
from .council.agents import CouncilError, CouncilRoles
from .council.pipeline import CompiledCouncil
from .edit.applier import EditApplier
from .edit.registry import backend_selector
from .mcp.manager import CodingMcpManager
from .memory.evaluator import MemoryPromotionEvaluator
from .memory.gates import MemoryGate
from .memory.proposal import PromotionProposal
from .memory.service import MemoryDecisionError, MemoryPromotionService, PromotionOutcome
from .quota.ledger import QuotaLedger, QuotaRoute
from .quota.policy import QuotaPolicy, validate_quota_policy
from .rag.chunker import CodeRagIndex, build_code_rag
from .report import (
    EnvSigningKeyProvider,
    FileSigningKeyProvider,
    ReportBuilder,
    ReportIntegrityVerifier,
    RunReport,
    VerificationResult,
)
from .review.pool import ReviewerPool, resolve_reviewer_pool
from .run.events import (
    RUN_FAILED,
    RUN_QUEUED,
    TERMINAL_EVENT_TYPES,
    RunEventRecorder,
    run_event_payload,
)
from .run.orchestrator import CodingOrchestrator
from .run.pause import (
    CodingApprovalDecision,
    CodingApprovalRequest,
    PauseManager,
)
from .run.session import (
    BudgetCounter,
    Clock,
    CodingRunResult,
    FeedbackNotActiveError,
    NullBudgetCounter,
    OrchidCodingRun,
    RunContext,
    SystemClock,
    TaskExecutor,
    WorkspacePort,
    WorkspaceSnapshot,
)
from .run.task import CodingTaskSpec, RunTask, TaskOutcome
from .sandbox.base import OrchidSandbox, SandboxNotStartedError
from .sandbox.docker import OrchidDockerSandbox
from .store.base import CodingDecision, CodingRun, OrchidCodingStore
from .store.redacting import redacting_store
from .store.sqlite import OrchidSQLiteCodingStore
from .workspace.git import WorkspaceGit, WorkspaceInvalidError
from .workspace.workspace import OrchidWorkspace

__all__ = [
    "EXIT_CODES",
    "CodingFacadeError",
    "OrchidCodingAgent",
    "SignalEmitter",
    "exit_code_for",
]

# Contracts §8: the CLI exit code is a property of the stable error code, not of
# the exception type, so an adapter or a fake can raise the same code and get the
# same process status.
EXIT_CODES: dict[str, int] = {
    "config_invalid": 2,
    "store_conflict": 2,
    "workspace_not_git": 2,
    "workspace_exists": 2,
    "workspace_invalid": 2,
    "async_unavailable": 2,
    "facade_closed": 2,
    "workspace_lost": 3,
    "workspace_has_children": 3,
    "workspace_dirty": 3,
    "anchor_not_found": 3,
    "stale_anchor": 3,
    "invalid_edit": 3,
    "out_of_scope_path": 3,
    "delete_not_allowed": 3,
    "approval_conflict": 3,
    "approval_invalid": 3,
    "approval_pending": 3,
    "approval_resume_unavailable": 3,
    "run_not_resumable": 3,
    "feedback_not_active": 3,
    "invalid_run_state": 3,
    "host_tool_not_declared": 3,
    "host_tool_prefix_mismatch": 3,
    "host_tool_hash_mismatch": 3,
    "mcp_stdio_refused": 3,
    "memory_not_found": 5,
    "memory_decision_invalid": 3,
    "mcp_transport_invalid": 2,
    "command_not_allowed": 3,
    "deadline_exceeded": 4,
    "call_ceiling_reached": 4,
    "sandbox_timeout": 4,
    "sandbox_unavailable": 4,
    "run_not_found": 5,
    "approval_not_found": 5,
    "report_not_found": 5,
    "report_signing_key_missing": 2,
    "report_signing_key_invalid": 2,
    "report_integrity_invalid": 3,
    "report_signature_invalid": 3,
    "internal_error": 1,
    "run_error": 1,
    "run_execution_error": 1,
    "orchestrator_invalid": 1,
    "planning_failed": 1,
    "quota_invalid": 1,
    "sandbox_error": 1,
    "sandbox_image_missing": 1,
    "sandbox_invalid": 1,
    "sandbox_not_started": 1,
    "sandbox_build_failed": 1,
    "sandbox_start_failed": 1,
    "sandbox_execution_failed": 1,
    "feedback_invalid": 2,
    "role_invalid": 2,
    "role_config_invalid": 2,
    "role_agent_missing": 2,
    "model_not_configured": 2,
    "reviewer_not_independent": 2,
    "workspace_git_failed": 1,
    "coding_runner_invalid": 1,
}


def exit_code_for(code: str | None) -> int:
    """Map a stable error code to the documented CLI exit status."""

    if code is None:
        return 1
    return EXIT_CODES.get(code, 1)


class CodingFacadeError(RuntimeError):
    """A facade failure with a stable machine code.

    The class owns the code-to-exit mapping so the CLI never has to inspect
    exception types from the run, workspace, store, quota or sandbox layers.
    """

    code: ClassVar[str] = "internal_error"

    def __init__(self, code: str | None = None, message: str | None = None) -> None:
        self.code = code or type(self).code
        self.exit_code = exit_code_for(self.code)
        super().__init__(message or self.code)


class SignalEmitter(Protocol):
    """The one-method emitter the facade needs; ``DispatcherSignalEmitter`` fits."""

    async def emit(self, envelope: Any) -> Any: ...


@dataclass(frozen=True, slots=True)
class _CodingSignalEnvelope:
    """The public signal shape, mirrored so the facade imports no core module.

    ``orchid_ai`` does not re-export ``SignalEnvelope`` outside ``core``, and the
    package boundary forbids importing ``core``. The dispatcher reads these
    attributes structurally, so a field-compatible frozen value is accepted by
    ``DispatcherSignalEmitter`` without sharing a core type.
    """

    type: str
    payload: dict[str, Any]
    source: str
    occurred_at: datetime
    tenant_key: str
    user_id: str | None = None
    correlation_id: str | None = None
    dedupe_key: str | None = None
    identity_claim: dict[str, Any] | None = None
    chat_binding: dict[str, Any] | None = None


class _NullExecutor:
    """The executor a read-only session carries; it must never be called."""

    async def execute(self, task: RunTask, context: RunContext) -> TaskOutcome:
        raise CodingFacadeError("internal_error", "a read-only coding session cannot execute a task")

    async def dispose(self) -> None:
        return None


async def _dispose_best_effort(sandbox: OrchidSandbox) -> None:
    try:
        await sandbox.dispose()
    except Exception:  # noqa: BLE001, S110 - closing the store still has to run
        pass


class _CoordinatedSandbox(OrchidSandbox):
    """Proxy that serializes sandbox disposal against in-flight MCP launches."""

    def __init__(self, inner: OrchidSandbox, lock: asyncio.Lock) -> None:
        self._inner = inner
        self._lock = lock
        self._disposed = False

    async def start(self) -> None:
        if self._disposed:
            raise SandboxNotStartedError("the run sandbox was disposed")
        await self._inner.start()

    async def execute(self, argv, *, timeout: float | None = None):
        return await self._inner.execute(argv, timeout=timeout)

    async def read_text(self, path: str) -> str:
        return await self._inner.read_text(path)

    async def write_text(self, path: str, content: str) -> None:
        await self._inner.write_text(path, content)

    def stdio_command(self, argv, env):
        if self._disposed:
            raise SandboxNotStartedError("the run sandbox was disposed")
        return self._inner.stdio_command(argv, env)

    async def dispose(self) -> None:
        async with self._lock:
            if self._disposed:
                return
            self._disposed = True
            await self._inner.dispose()


class _GitWorkspacePort:
    """Adapt :class:`WorkspaceGit` to the run session's workspace port."""

    def __init__(
        self,
        git: WorkspaceGit,
        *,
        precreated: OrchidWorkspace | None = None,
        keep_worktree: bool = False,
    ) -> None:
        self._git = git
        self._precreated = precreated
        self._keep_worktree = keep_worktree

    def create(self, run_id: str) -> OrchidWorkspace:
        if self._precreated is None:
            return self._git.create(run_id)
        handle = self._precreated
        if handle.run_id != run_id:
            raise WorkspaceInvalidError(f"pre-created worktree {handle.run_id!r} does not belong to run {run_id!r}")
        return handle

    def load(self, run: CodingRun) -> OrchidWorkspace:
        return self._git.load(run)

    def snapshot(self, workspace: OrchidWorkspace) -> WorkspaceSnapshot:
        return WorkspaceSnapshot(diff=self._git.diff(workspace), head_sha=self._git.head_sha(workspace))

    def dispose(self, workspace: OrchidWorkspace) -> None:
        if self._keep_worktree:
            return
        self._git.dispose(workspace)


class _RunResumer:
    """Build a new session for one resume; the pause manager holds no session."""

    def __init__(self, facade: OrchidCodingAgent, run_id: str) -> None:
        self._facade = facade
        self._run_id = run_id

    async def resume(self, *, feedback: str | None = None) -> CodingRunResult:
        return await self._facade._resume_run(self._run_id, feedback=feedback)


# ORCHID-MEM: 01a26995-fcdf-709d-b9c1-97105840aba2 — Facade composition root; one validated configuration owns the run lifecycle.
class OrchidCodingAgent:
    """Compose and drive one coding configuration in the current process."""

    def __init__(
        self,
        *,
        config: CodingConfig,
        roles: CodingRoles,
        store: OrchidCodingStore,
        workspace: WorkspaceGit,
        sandbox: OrchidSandbox | None = None,
        signal_emitter: SignalEmitter | None = None,
        clock: Clock | None = None,
        quota_policy: QuotaPolicy | None = None,
        warnings: tuple[str, ...] = (),
        reports_dir: str | Path | None = None,
        vector_reader: Any | None = None,
        vector_writer: Any | None = None,
        code_rag: CodeRagIndex | None = None,
        memory_evaluator: MemoryPromotionEvaluator | None = None,
        event_notifier: Any | None = None,
        event_recorder: Any | None = None,
        council_compiled: CompiledCouncil | None = None,
        council_roles: CouncilRoles | None = None,
        decision_models: Mapping[str, Any] | None = None,
        decision_agents_config: Any | None = None,
        reviewer_pool: ReviewerPool | None = None,
        report_signer: Any | None = None,
        report_key_provider: Any | None = None,
        report_verifier: Any | None = None,
    ) -> None:
        self._config = config
        self._roles = roles
        self._store = redacting_store(store)
        self._workspace = workspace
        self._sandbox = sandbox
        self._signal_emitter = signal_emitter
        self._clock = clock or SystemClock()
        self._event_recorder = (
            event_recorder
            if event_recorder is not None
            else RunEventRecorder(
                self._store,
                retention_limit=config.events.retention_events,
                notifier=event_notifier,
                clock=self._clock,
            )
        )
        self._quota_policy = quota_policy
        self._ledger: QuotaLedger | None = quota_policy.ledger(self._store) if quota_policy is not None else None
        self._warnings = tuple(warnings)
        self._reports_dir_override = Path(reports_dir).expanduser() if reports_dir is not None else None
        self._report_signer = report_signer
        self._report_key_provider = report_key_provider
        self._report_verifier = report_verifier or ReportIntegrityVerifier()
        self._report_builder = ReportBuilder(
            integrity_config=config.report.integrity,
            signer=report_signer,
            key_provider=report_key_provider,
        )
        self._config_hash = hashlib.sha256(config.model_dump_json().encode("utf-8")).hexdigest()
        self._opened = False
        self._closed = False
        self._closing = False
        self._close_event = asyncio.Event()
        self._active_sessions: dict[str, OrchidCodingRun] = {}
        self._live_sessions: set[str] = set()
        self._pending_feedback: dict[str, list[tuple[str, str]]] = {}
        self._vector_reader = vector_reader
        self._vector_writer = vector_writer
        self._code_rag = code_rag
        self._memory_evaluator = memory_evaluator
        self._council_compiled = council_compiled
        self._council_roles = council_roles
        self._decision_models = dict(decision_models or {})
        self._decision_agents_config = decision_agents_config
        self._reviewer_pool = reviewer_pool
        self._mcp_sandboxes: dict[str, OrchidSandbox] = {}
        self._run_sandboxes: dict[str, OrchidSandbox] = {}
        self._mcp_locks: dict[str, asyncio.Lock] = {}
        self._pause_manager = PauseManager(
            self._store,
            clock=self._clock,
            resumer_factory=self._resumer_for,
            recorder=self._event_recorder,
            event_retention_limit=config.events.retention_events,
        )

    # ── Construction ──────────────────────────────────────────────────────

    @classmethod
    def from_config_path(
        cls,
        path: str | Path | None,
        *,
        repository: str | Path | None = None,
        store: OrchidCodingStore | None = None,
        sandbox: OrchidSandbox | None = None,
        signal_emitter: SignalEmitter | None = None,
        home: str | Path | None = None,
        reports_dir: str | Path | None = None,
        vector_reader: Any | None = None,
        vector_writer: Any | None = None,
        code_rag: CodeRagIndex | None = None,
        memory_evaluator: MemoryPromotionEvaluator | None = None,
        event_notifier: Any | None = None,
        event_recorder: Any | None = None,
        report_signer: Any | None = None,
        report_key_provider: Any | None = None,
        report_verifier: Any | None = None,
    ) -> OrchidCodingAgent:
        """Load one validated configuration and compose the facade.

        ``repository`` overrides the configured target; ``store`` and ``sandbox``
        are test and embedding seams. Everything else is derived from the file.
        """

        try:
            loaded = load_coding_config(path, repository=repository, home=home)
            if not loaded.config.enabled:
                raise CodingFacadeError(
                    "config_invalid",
                    "coding.enabled is false; enable the coding block before starting a run",
                )
            if loaded.missing_models:
                missing = ", ".join(loaded.missing_models)
                raise CodingFacadeError(
                    "model_not_configured",
                    f"no model configured for coding role(s): {missing}; set "
                    "agents.<role>.llm.model (or defaults.llm.model) or ORCHID_CODING_MODEL",
                )
            agents = OrchidAgentsConfig.model_validate(dict(loaded.merged_document))
            roles = resolve_roles(loaded.config, agents.agents)
            policy = None
            if loaded.config.quota.models:
                policy = validate_quota_policy(loaded.config, roles.role_models())
            git = WorkspaceGit(
                repository=loaded.config.workspace.repository,
                worktree_root=loaded.config.workspace.worktree_root,
                base_ref=loaded.config.workspace.base_ref,
            )
            coding_store = store or OrchidSQLiteCodingStore(loaded.config.store.path)
            quota_models = loaded.config.quota.models if loaded.config.quota.models else None
            council_compiled: CompiledCouncil | None = None
            council_roles: CouncilRoles | None = None
            if loaded.config.council is not None and loaded.config.council.enabled:
                from .council.agents import resolve_council_roles
                from .council.pipeline import compile_council_pipeline

                council_roles = resolve_council_roles(
                    loaded.config.council,
                    agents.agents,
                    quota_models=quota_models,
                )
                council_compiled = compile_council_pipeline(
                    loaded.merged_document,
                    loaded.config.council,
                    council_roles,
                    pipelines=agents.pipelines,
                )
            reviewer_pool: ReviewerPool | None = None
            if loaded.config.review.pool is not None:
                reviewer_pool = resolve_reviewer_pool(
                    loaded.config.review,
                    agents.agents,
                    quota_models=quota_models,
                    implementer=roles.implementer,
                    council_roles=council_roles,
                )
            elif roles.reviewer is not None and council_roles is not None:
                assert_reviewer_independence(roles.reviewer, roles.implementer, council_roles=council_roles)
            if policy is not None and reviewer_pool is not None:
                routes = dict(policy.routes)
                for route in reviewer_pool.routes():
                    fallback_model = (
                        route.fallback.model if route.fallback is not None else route.primary.fallback_model
                    )
                    route_name = f"reviewer_{route.risk}"
                    routes[route_name] = QuotaRoute(
                        role=route_name,
                        primary=route.primary.model,
                        fallback=fallback_model,
                    )
                policy = replace(policy, routes=routes)
            decision_models: dict[str, Any] = {}
            decision_bindings = [agents.decisions.resolve(point) for point in ("council_invocation", "diff_risk")]
            if any(binding is not None and binding.model for binding in decision_bindings):
                from orchid_ai.decision import build_decision_models

                decision_models = dict(build_decision_models(agents, chat_model_factory=build_chat_model))
        except CodingFacadeError:
            raise
        except CouncilError as exc:
            raise CodingFacadeError(exc.code, str(exc)) from exc
        except CodingConfigError as exc:
            raise CodingFacadeError(exc.code, str(exc)) from exc
        except ReviewerIndependenceError as exc:
            raise CodingFacadeError(exc.code, str(exc)) from exc
        except Exception as exc:
            raise CodingFacadeError("config_invalid", f"cannot load coding configuration: {exc}") from exc
        return cls(
            config=loaded.config,
            roles=roles,
            store=coding_store,
            workspace=git,
            sandbox=sandbox,
            signal_emitter=signal_emitter,
            quota_policy=policy,
            warnings=loaded.warnings,
            reports_dir=reports_dir,
            vector_reader=vector_reader,
            vector_writer=vector_writer,
            code_rag=code_rag,
            memory_evaluator=memory_evaluator,
            event_notifier=event_notifier,
            event_recorder=event_recorder,
            council_compiled=council_compiled,
            council_roles=council_roles,
            decision_models=decision_models,
            decision_agents_config=agents,
            reviewer_pool=reviewer_pool,
            report_signer=report_signer,
            report_key_provider=report_key_provider,
            report_verifier=report_verifier,
        )

    @property
    def config(self) -> CodingConfig:
        return self._config

    @property
    def roles(self) -> CodingRoles:
        return self._roles

    @property
    def store(self) -> OrchidCodingStore:
        """The redacting store a Bloom host should share with the runner."""

        return self._store

    @property
    def warnings(self) -> tuple[str, ...]:
        return self._warnings

    # ── Lifecycle ─────────────────────────────────────────────────────────

    async def __aenter__(self) -> Self:
        await self._ensure_open()
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        await self.close()

    async def close(self) -> None:
        """Close the store this facade opened; run sandboxes are session-owned."""

        if self._closed:
            return
        if self._closing:
            await self._close_event.wait()
            return
        self._closing = True
        try:
            closer = getattr(self._signal_emitter, "aclose", None)
            if callable(closer):
                try:
                    await closer()
                except Exception:  # noqa: BLE001, S110 - closing the store still has to run
                    pass
            sandboxes, self._mcp_sandboxes = self._mcp_sandboxes, {}
            for run_id, sandbox in sandboxes.items():
                lock = self._mcp_locks.get(run_id)
                if lock is None:
                    await _dispose_best_effort(sandbox)
                else:
                    async with lock:
                        await _dispose_best_effort(sandbox)
            self._run_sandboxes.clear()
            self._mcp_locks.clear()
            try:
                await self._store.close()
            except Exception as exc:
                raise _facade_error(exc) from exc
        finally:
            self._closed = True
            self._closing = False
            self._close_event.set()

    # ── Run entry points ──────────────────────────────────────────────────

    async def run(self, spec: CodingTaskSpec, *, tenant_key: str | None = None) -> CodingRunResult:
        """Execute one task synchronously in a new run."""

        await self._ensure_open()
        _require_spec(spec)
        return await self._start_run(
            self._new_run_id(),
            spec,
            base_ref=None,
            tenant_key=tenant_key,
            live_feedback=False,
        )

    async def start(self, coding_input: Mapping[str, Any]) -> CodingRunResult:
        """The Bloom ``RunStarter``: start the run described by a trigger payload.

        A ``run_id`` in the payload is authoritative, so an async submission's
        generated id is the id the runner actually uses.
        """

        await self._ensure_open()
        spec, run_id, base_ref = _parse_coding_input(coding_input)
        tenant_key = coding_input.get("tenant_key")
        return await self._start_run(
            run_id or self._new_run_id(),
            spec,
            base_ref=base_ref,
            tenant_key=str(tenant_key) if tenant_key else None,
            live_feedback=True,
        )

    def start_run_task(
        self,
        spec: CodingTaskSpec,
        *,
        tenant_key: str | None = None,
    ) -> tuple[str, asyncio.Task[CodingRunResult]]:
        """Start a live-feedback run in the current loop and return its id/task."""

        _require_spec(spec)
        run_id = self._new_run_id()
        self._live_sessions.add(run_id)
        task = asyncio.create_task(
            self._start_run(
                run_id,
                spec,
                base_ref=None,
                tenant_key=tenant_key,
                live_feedback=True,
            )
        )
        task.add_done_callback(lambda _task, rid=run_id: self._live_sessions.discard(rid))
        return run_id, task

    async def _emit_run_event(self, run_id: str, event_type: str, payload: Mapping[str, Any]) -> None:
        try:
            await self._event_recorder.emit(run_id, event_type, payload)
        except Exception:  # noqa: BLE001 - observability never changes the facade operation
            return

    async def record_submission_failure(
        self,
        run_id: str,
        coding_input: Mapping[str, Any],
        detail: str,
    ) -> None:
        """Persist one pre-row async submission failure as a failed, tenant-owned run."""

        await self._ensure_open(allow_closing=True)
        if not isinstance(run_id, str) or not run_id.strip():
            return
        if await self._store.get_run(run_id) is not None:
            return
        now = self._now().isoformat()
        goal = coding_input.get("goal")
        tenant_key = coding_input.get("tenant_key")
        base_ref = coding_input.get("base_ref") or self._config.workspace.base_ref
        try:
            await self._store.create_run(
                CodingRun(
                    id=run_id,
                    goal=str(goal) if goal else "coding run",
                    status="failed",
                    workspace_path="",
                    created_at=now,
                    updated_at=now,
                    base_ref=str(base_ref) if base_ref else None,
                    tenant_key=str(tenant_key) if tenant_key else None,
                    finished_at=now,
                )
            )
        except Exception:
            if await self._store.get_run(run_id) is not None:
                return
            raise
        await self._store.record_decision(
            CodingDecision(
                id=uuid.uuid4().hex,
                run_id=run_id,
                point="run_outcome",
                provider="(session)",
                outcome=json.dumps({"status": "failed", "detail": detail}, sort_keys=True),
                created_at=now,
            )
        )
        await self._emit_run_event(run_id, RUN_FAILED, run_event_payload("failed", detail=detail))

    async def submit(self, spec: CodingTaskSpec, *, tenant_key: str | None = None) -> str:
        """Commit ``coding.task.requested`` and return its run id without running."""

        _require_spec(spec)
        await self._ensure_open()
        if self._signal_emitter is None:
            raise CodingFacadeError(
                "async_unavailable",
                "async submission needs a signal emitter; pass signal_emitter=... to "
                "OrchidCodingAgent.from_config_path or use run() instead",
            )
        run_id = self._new_run_id()
        envelope = _CodingSignalEnvelope(
            type="coding.task.requested",
            payload={
                "run_id": run_id,
                "goal": spec.goal,
                "acceptance": list(spec.acceptance),
                "target_paths": list(spec.target_paths),
                "constraints": list(spec.constraints),
                "base_ref": self._config.workspace.base_ref,
                **({"tenant_key": tenant_key} if tenant_key else {}),
            },
            source="coding",
            occurred_at=self._now(),
            tenant_key=tenant_key or "default",
            dedupe_key=f"coding:{run_id}",
        )
        try:
            await self._signal_emitter.emit(envelope)
        except Exception as exc:
            raise _facade_error(exc) from exc
        await self._emit_run_event(run_id, RUN_QUEUED, run_event_payload("queued"))
        return run_id

    # ── Reads and human decisions ─────────────────────────────────────────

    async def status(self, run_id: str) -> CodingRunResult:
        """Read the durable run state without starting a model or a sandbox."""

        await self._ensure_open()
        session = self._read_session(run_id)
        try:
            return await session.status()
        except Exception as exc:
            raise _facade_error(exc) from exc

    async def pending_approval(self, run_id: str) -> CodingApprovalRequest | None:
        """Return the pending approval, or ``None`` when the run is not paused."""

        await self._ensure_open()
        try:
            run = await self._store.get_run(run_id)
            if run is None:
                raise CodingFacadeError("run_not_found", f"coding run {run_id!r} was not found")
            return await self._pause_manager.pending(run_id)
        except Exception as exc:
            raise _facade_error(exc) from exc

    async def resume(
        self,
        run_id: str,
        decision: CodingApprovalDecision | None = None,
        *,
        feedback: str | None = None,
    ) -> CodingRunResult:
        """Record a human decision, or resume an already-decided run.

        ``decision`` is the facade/CLI path: the pending approval is read and
        decided through the compare-and-set. Omitting it is the P-016
        ``RunStarter`` path: the approval was decided by an earlier process and
        the runner only supplies the feedback; the pause manager reattaches to
        the recorded decision. Both paths rebuild the workspace, sandbox,
        orchestrator and session, so a disposed instance is never reused.

        An edit decision still needs pre-formed ``SymbolEdit`` values (P-015's
        real resolver is out of scope); corrected edits are never deleted.
        """

        await self._ensure_open()
        if decision is None:
            try:
                run = await self._store.get_run(run_id)
                if run is None:
                    raise CodingFacadeError("run_not_found", f"coding run {run_id!r} was not found")
                return await self._pause_manager.resume(run_id, feedback=feedback)
            except Exception as exc:
                raise _facade_error(exc) from exc
        if feedback is not None:
            raise CodingFacadeError(
                "config_invalid",
                "pass feedback in the decision or as the runner resume, not both",
            )
        if not isinstance(decision, CodingApprovalDecision):
            raise CodingFacadeError("config_invalid", "resume needs a CodingApprovalDecision")
        try:
            pending = await self._store.get_pending_approval(run_id)
            if pending is None:
                run = await self._store.get_run(run_id)
                if run is None:
                    raise CodingFacadeError("run_not_found", f"coding run {run_id!r} was not found")
                raise CodingFacadeError("approval_not_found", f"coding run {run_id!r} has no pending approval")
            outcome = await self._pause_manager.decide(run_id, pending.id, decision)
            if outcome.run_result is not None:
                return outcome.run_result
            # The decision was already recorded by an earlier process; resume it
            # when the run is still paused instead of reporting a finished run.
            run = await self._store.get_run(run_id)
            if run is not None and run.status == "paused":
                return await self._pause_manager.resume(run_id)
            return await self.status(run_id)
        except Exception as exc:
            raise _facade_error(exc) from exc

    # ORCHID-MEM: 01a27563-c7ed-7959-b2cf-e63bf16acf90 — Typed live feedback: steer the active task, journal a decision, never start a second run.
    async def send_feedback(
        self,
        run_id: str,
        text: str,
        *,
        decision_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> None:
        """Deliver typed steering to the active task without starting a run.

        In-process async runs receive the text directly on the live session. A
        CLI or another process can reach a live run through the store: the
        decision row is durable, the live session's poller picks it up at the
        next role turn, and a fresh heartbeat plus an active run row are
        required so a sync ``run()`` or a finished run refuses the call.
        """

        await self._ensure_open()
        if not isinstance(text, str) or not text.strip():
            raise CodingFacadeError("feedback_invalid", "feedback must be a non-empty string")
        normalized = text.strip()
        resolved_id = decision_id or (
            _feedback_decision_id(run_id, idempotency_key) if idempotency_key is not None else uuid.uuid4().hex
        )
        if decision_id is not None or idempotency_key is not None:
            decisions = await self._store.list_decisions(run_id)
            if any(item.id == resolved_id for item in decisions):
                return

        if run_id in self._live_sessions:
            session = self._active_sessions.get(run_id)
            if session is None:
                self._pending_feedback.setdefault(run_id, []).append((resolved_id, normalized))
                task_id: str | None = None
            else:
                if not session.accepts_feedback:
                    raise CodingFacadeError(
                        "feedback_not_active",
                        f"coding run {run_id!r} is not active; feedback was not delivered",
                    )
                task_id = session.active_task_id
            await self._record_feedback(run_id, normalized, task_id=task_id, decision_id=resolved_id)
            if session is not None:
                try:
                    session.send_feedback(normalized, decision_id=resolved_id)
                except FeedbackNotActiveError as exc:
                    raise CodingFacadeError("feedback_not_active", str(exc)) from exc
            return

        run = await self._store.get_run(run_id)
        if run is None or run.status not in {"running", "planning"}:
            raise CodingFacadeError(
                "feedback_not_active",
                f"coding run {run_id!r} has no active feedback channel; feedback was not delivered",
            )
        heartbeat = await self._store.latest_heartbeat(run_id)
        if not _heartbeat_is_fresh(heartbeat, now=self._now()):
            raise CodingFacadeError(
                "feedback_not_active",
                f"coding run {run_id!r} has no live feedback channel; feedback was not delivered",
            )
        task_id = await self._active_task_id_for(run_id)
        await self._record_feedback(run_id, normalized, task_id=task_id, decision_id=resolved_id)

    async def submit_feedback(
        self,
        run_id: str,
        text: str,
        *,
        idempotency_key: str | None = None,
        tenant_key: str | None = None,
    ) -> str:
        """Emit a Bloom feedback signal for a live async run."""

        await self._ensure_open()
        if not isinstance(text, str) or not text.strip():
            raise CodingFacadeError("feedback_invalid", "feedback must be a non-empty string")
        if self._signal_emitter is None:
            raise CodingFacadeError(
                "async_unavailable",
                "async feedback needs a signal emitter; pass signal_emitter=... to "
                "OrchidCodingAgent.from_config_path or call send_feedback() directly",
            )
        key = idempotency_key or uuid.uuid4().hex
        dedupe_key = f"coding-feedback:{run_id}:{key}"
        envelope = _CodingSignalEnvelope(
            type="coding.feedback.requested",
            payload={
                "run_id": run_id,
                "text": text.strip(),
                "idempotency_key": key,
                **({"tenant_key": tenant_key} if tenant_key else {}),
            },
            source="coding",
            occurred_at=self._now(),
            tenant_key=tenant_key or "default",
            dedupe_key=dedupe_key,
        )
        try:
            await self._signal_emitter.emit(envelope)
        except Exception as exc:
            raise _facade_error(exc) from exc
        return dedupe_key

    async def _record_feedback(
        self,
        run_id: str,
        text: str,
        *,
        task_id: str | None,
        decision_id: str,
    ) -> None:
        await self._store.record_decision(
            CodingDecision(
                id=decision_id,
                run_id=run_id,
                task_id=task_id,
                point="feedback",
                provider="(human)",
                outcome=text,
                created_at=self._now().isoformat(),
            )
        )

    async def _active_task_id_for(self, run_id: str) -> str | None:
        tasks = await self._store.list_tasks(run_id)
        for task in tasks:
            if task.status in {"editing", "verifying"}:
                return task.id
        return None

    async def abort(self, run_id: str) -> None:
        """Best-effort cancellation; the branch and its commits are kept."""

        await self._ensure_open()
        session = self._read_session(run_id)
        try:
            await session.cancel()
        except Exception as exc:
            raise _facade_error(exc) from exc

    async def proposals(self, run_id: str) -> list[Any]:
        """Return memory rows visible to the run's tenant (empty for an unknown run)."""

        await self._ensure_open()
        run = await self._store.get_run(run_id)
        if run is None:
            return []
        tenant = run.tenant_key
        items = await self._store.list_memory()
        if tenant is None:
            return [item for item in items if item.tenant_key is None or item.scope == "global"]
        return [item for item in items if item.tenant_key == tenant or item.scope == "global"]

    async def propose_memory(
        self,
        run_id: str,
        proposal: PromotionProposal,
        *,
        evaluator: MemoryPromotionEvaluator | None = None,
        timeout: float | None = None,
    ) -> PromotionOutcome:
        """Evaluate, gate, audit and persist one explicit memory proposal for a run."""

        await self._ensure_open()
        if not isinstance(proposal, PromotionProposal):
            raise CodingFacadeError("promotion_invalid", "propose_memory needs a PromotionProposal")
        try:
            run = await self._store.get_run(run_id)
            if run is None:
                raise CodingFacadeError("run_not_found", f"coding run {run_id!r} was not found")
            promotion = self._config.memory.promotion if self._config.memory is not None else PromotionConfig()
            service = MemoryPromotionService(
                self._store,
                gate=MemoryGate(promotion, clock=self._now),
                evaluator=evaluator or self._memory_evaluator,
                clock=self._now,
            )
            return await service.propose(
                proposal,
                run_id=run_id,
                tenant_key=run.tenant_key,
                timeout=timeout,
            )
        except CodingFacadeError:
            raise
        except MemoryDecisionError as exc:
            raise CodingFacadeError(exc.code, str(exc)) from exc
        except Exception as exc:
            raise _facade_error(exc) from exc

    async def decide_memory(
        self,
        run_id: str,
        memory_id: str,
        *,
        approve: bool,
        feedback: str | None = None,
    ) -> Any:
        """Approve or reject one pending memory row visible to the run tenant."""

        await self._ensure_open()
        try:
            run = await self._store.get_run(run_id)
            if run is None:
                raise CodingFacadeError("run_not_found", f"coding run {run_id!r} was not found")
            promotion = self._config.memory.promotion if self._config.memory is not None else PromotionConfig()
            service = MemoryPromotionService(
                self._store,
                gate=MemoryGate(promotion, clock=self._now),
                evaluator=self._memory_evaluator,
                clock=self._now,
            )
            return await service.decide(
                memory_id,
                run_id=run_id,
                tenant_key=run.tenant_key,
                approve=approve,
                feedback=feedback,
            )
        except CodingFacadeError:
            raise
        except MemoryDecisionError as exc:
            raise CodingFacadeError(exc.code, str(exc)) from exc
        except Exception as exc:
            raise _facade_error(exc) from exc

    async def plan_context_write(self, run_id: str, path: str, content: str) -> ContextWriteProposal:
        """Return a dry-run managed-block proposal for AGENTS.md or SKILL.md."""

        await self._ensure_open()
        try:
            run = await self._store.get_run(run_id)
            if run is None:
                raise CodingFacadeError("run_not_found", f"coding run {run_id!r} was not found")
            return _plan_context_write(
                Path(run.workspace_path),
                path,
                content,
                run_id=run_id,
                allow_skill_workspace_management=self._config.compat.allow_skill_workspace_management,
            )
        except CodingFacadeError:
            raise
        except ContextWriteError as exc:
            raise CodingFacadeError(exc.code, str(exc)) from exc
        except Exception as exc:
            raise _facade_error(exc) from exc

    async def apply_context_write(
        self,
        run_id: str,
        proposal: ContextWriteProposal,
        approval_id: str,
    ) -> ContextWriteResult:
        """Apply a planned context write only when a matching high-risk approval exists."""

        await self._ensure_open()
        if not isinstance(proposal, ContextWriteProposal) or proposal.run_id != run_id:
            raise CodingFacadeError(
                "context_write_invalid",
                "the context-write proposal must belong to the requested run",
            )
        try:
            run = await self._store.get_run(run_id)
            if run is None:
                raise CodingFacadeError("run_not_found", f"coding run {run_id!r} was not found")
            run_root = Path(run.workspace_path).expanduser().resolve()
            if Path(proposal.root).expanduser().resolve() != run_root:
                raise CodingFacadeError(
                    "context_write_out_of_scope",
                    "the context-write proposal root does not match the run worktree",
                )
            target, relative = resolve_context_write_target(
                run_root,
                proposal.path,
                allow_skill_workspace_management=self._config.compat.allow_skill_workspace_management,
            )
            if relative != proposal.path.replace("\\", "/") or target != (run_root / relative):
                raise CodingFacadeError(
                    "context_write_out_of_scope",
                    "the context-write path must stay inside the run worktree",
                )
            approvals = await self._store.list_approvals(run_id)
            approval = next((item for item in approvals if item.id == approval_id), None)
            if approval is None:
                raise CodingFacadeError("approval_not_found", f"approval {approval_id!r} was not found")
            return await _apply_context_write(
                proposal,
                approval=approval,
                store=self._store,
                at=self._now().isoformat(),
            )
        except CodingFacadeError:
            raise
        except ContextWriteError as exc:
            raise CodingFacadeError(exc.code, str(exc)) from exc
        except Exception as exc:
            raise _facade_error(exc) from exc

    async def start_mcp_server(self, run_id: str, name: str) -> Any:
        """Start one declared stdio MCP server inside the run's coding sandbox."""

        await self._ensure_open()
        declared = next((server for server in self._config.mcp_servers if server.name == name), None)
        if declared is None:
            raise CodingFacadeError(
                "mcp_stdio_refused",
                f"stdio MCP server {name!r} is not declared in coding.mcp_servers",
            )
        if not declared.allow_stdio:
            raise CodingFacadeError(
                "mcp_stdio_refused",
                f"stdio MCP server {name!r} requires allow_stdio=true",
            )
        lock = self._mcp_locks.setdefault(run_id, asyncio.Lock())
        async with lock:
            try:
                run = await self._store.get_run(run_id)
                if run is None:
                    raise CodingFacadeError("run_not_found", f"coding run {run_id!r} was not found")
                workspace = await asyncio.to_thread(self._workspace.load, run)
                workspace_root = workspace.root
                sandbox = self._run_sandboxes.get(run_id)
                if sandbox is None:
                    sandbox = self._sandbox
                owned_new = False
                if sandbox is None:
                    sandbox = self._mcp_sandboxes.get(run_id)
                    if sandbox is None:
                        sandbox = OrchidDockerSandbox(workspace=workspace, config=self._config.sandbox)
                        self._mcp_sandboxes[run_id] = sandbox
                        owned_new = True
                manager = CodingMcpManager(
                    self._config.mcp_servers,
                    run_id=run_id,
                    sandbox=sandbox,
                    store=self._store,
                    workspace_root=workspace_root,
                    clock=self._clock,
                )
                try:
                    return await manager.start(name)
                except Exception:
                    if owned_new and self._mcp_sandboxes.get(run_id) is sandbox:
                        self._mcp_sandboxes.pop(run_id, None)
                        try:
                            await sandbox.dispose()
                        except Exception:  # noqa: BLE001, S110 - preserve the launch failure
                            pass
                    raise
            except CodingFacadeError:
                raise
            except Exception as exc:
                raise _facade_error(exc) from exc

    async def run_events(
        self,
        run_id: str,
        *,
        after: int = 0,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Return durable event envelopes after ``after`` for an existing/queued run."""

        await self._ensure_open()
        if not isinstance(after, int) or isinstance(after, bool) or after < 0 or after > _MAX_CURSOR:
            raise CodingFacadeError("config_invalid", "after must be a non-negative integer within range")
        if limit is not None and (not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0):
            raise CodingFacadeError("config_invalid", "limit must be positive")
        try:
            run = await self._store.get_run(run_id)
            events = await self._store.list_run_events(run_id, after_seq=after, limit=limit)
            if run is None and not events:
                existing = await self._store.list_run_events(run_id, after_seq=0, limit=1)
                if not existing:
                    raise CodingFacadeError("run_not_found", f"coding run {run_id!r} was not found")
        except CodingFacadeError:
            raise
        except Exception as exc:
            raise _facade_error(exc) from exc
        return [_event_envelope(event) for event in events]

    # ORCHID-MEM: 01a27fe1-d731-74a4-b861-434ae9adb79f — Facade run-event read/watch API: cursor replay, pre-v2 fallback, terminal stop and injectable polling seam.
    async def watch_events(
        self,
        run_id: str,
        *,
        after: int = 0,
        poll_interval: float = 0.25,
        heartbeat_seconds: float | None = None,
        sleep: Callable[[float], Any] | None = None,
        event_source: Callable[..., Any] | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Yield new durable event envelopes until a terminal event or run end.

        Pre-v2 runs with no event rows yield nothing (callers use the run status as
        the explicit fallback). Unknown runs raise ``CodingFacadeError('run_not_found')``.
        """

        await self._ensure_open()
        if not isinstance(after, int) or isinstance(after, bool) or after < 0 or after > _MAX_CURSOR:
            raise CodingFacadeError("config_invalid", "after must be a non-negative integer within range")
        if isinstance(poll_interval, bool) or not isinstance(poll_interval, (int, float)):
            raise CodingFacadeError("config_invalid", "poll_interval must be a positive number")
        poll_interval = float(poll_interval)
        if not math.isfinite(poll_interval) or poll_interval <= 0:
            raise CodingFacadeError("config_invalid", "poll_interval must be a positive finite number")
        if heartbeat_seconds is not None:
            if isinstance(heartbeat_seconds, bool) or not isinstance(heartbeat_seconds, (int, float)):
                raise CodingFacadeError("config_invalid", "heartbeat_seconds must be positive")
            heartbeat_seconds = float(heartbeat_seconds)
            if not math.isfinite(heartbeat_seconds) or heartbeat_seconds <= 0:
                raise CodingFacadeError("config_invalid", "heartbeat_seconds must be a positive finite number")
        sleep_fn = sleep or asyncio.sleep
        effective_poll = poll_interval if heartbeat_seconds is None else min(poll_interval, heartbeat_seconds)
        cursor = after
        try:
            run = await self._store.get_run(run_id)
            existing = await self._store.list_run_events(run_id, after_seq=0, limit=1)
        except Exception as exc:
            raise _facade_error(exc) from exc
        if run is None and not existing:
            raise CodingFacadeError("run_not_found", f"coding run {run_id!r} was not found")
        if event_source is None and run is not None and not existing:
            return
        queued_only = run is None and bool(existing)

        async def fetch(after_seq: int) -> list[dict[str, Any]]:
            if event_source is not None:
                try:
                    raw = await _call_event_source(event_source, run_id, after_seq)
                except Exception as exc:
                    raise _facade_error(exc) from exc
                return [_event_envelope(item) for item in raw]
            try:
                events = await self._store.list_run_events(run_id, after_seq=after_seq)
            except Exception as exc:
                raise _facade_error(exc) from exc
            return [_event_envelope(item) for item in events]

        while True:
            batch = await fetch(cursor)
            for envelope in batch:
                seq = _envelope_seq(envelope)
                if seq is None or seq <= cursor:
                    continue
                cursor = seq
                yield envelope
                if envelope.get("type") in TERMINAL_EVENT_TYPES:
                    return
            try:
                current = await self._store.get_run(run_id)
            except Exception as exc:
                raise _facade_error(exc) from exc
            if event_source is None:
                if current is None:
                    if not queued_only and not batch:
                        return
                else:
                    queued_only = False
                    if getattr(current, "status", None) in _TERMINAL_RUN_STATUSES:
                        return
            elif current is not None and getattr(current, "status", None) in _TERMINAL_RUN_STATUSES and not batch:
                return
            result = sleep_fn(effective_poll)
            if inspect.isawaitable(result):
                await result

    async def report(self, run_id: str) -> RunReport:
        """Build the audit report from the store without starting a run."""

        await self._ensure_open()
        try:
            return await self._report_builder.build(self._store, run_id)
        except Exception as exc:
            raise _facade_error(exc) from exc

    async def verify_report(
        self,
        path_or_run_id: str | Path,
        *,
        key_provider: Any | None = None,
        key_file: str | Path | None = None,
        key_env: str | None = None,
        key_id: str | None = None,
        sidecar_path: str | Path | None = None,
    ) -> VerificationResult:
        """Verify a written report file, or a run's stored report by run id."""

        await self._ensure_open()
        candidate = str(path_or_run_id)
        target = Path(path_or_run_id).expanduser()
        if not target.exists():
            if target.suffix or "/" in candidate or "\\" in candidate:
                raise CodingFacadeError("report_not_found", f"report file {target} was not found")
            run = await self._store.get_run(candidate)
            if run is None:
                raise CodingFacadeError("run_not_found", f"coding run {candidate!r} was not found")
            report_path = getattr(run, "report_path", None)
            if not report_path:
                raise CodingFacadeError("report_not_found", f"coding run {candidate!r} has no written report")
            target = Path(report_path).expanduser()
            if not target.is_file():
                raise CodingFacadeError("report_not_found", f"report file {target} is missing")
        provider = key_provider
        if provider is None:
            if key_file is not None:
                provider = FileSigningKeyProvider(key_file)
            elif key_env is not None:
                provider = EnvSigningKeyProvider(key_env)
            elif self._report_key_provider is not None:
                provider = self._report_key_provider
            elif getattr(self._report_signer, "key_provider", None) is not None:
                provider = self._report_signer.key_provider
            elif self._config.report.integrity.key_file is not None:
                provider = FileSigningKeyProvider(self._config.report.integrity.key_file)
            else:
                provider = EnvSigningKeyProvider(self._config.report.integrity.key_env)
        try:
            return self._report_verifier.verify_file(
                target,
                key_provider=provider,
                key_id=key_id,
                sidecar_path=sidecar_path,
            )
        except FileNotFoundError as exc:
            raise CodingFacadeError("report_not_found", f"report file {target} was not found") from exc
        except (OSError, UnicodeDecodeError) as exc:
            raise CodingFacadeError("report_integrity_invalid", f"cannot read report file {target}: {exc}") from exc

    # ── Session construction ──────────────────────────────────────────────

    async def _start_run(
        self,
        run_id: str,
        spec: CodingTaskSpec,
        *,
        base_ref: str | None,
        tenant_key: str | None = None,
        live_feedback: bool = False,
    ) -> CodingRunResult:
        existing = await self._store.get_run(run_id)
        if existing is not None:
            raise CodingFacadeError(
                "invalid_run_state",
                f"coding run {run_id!r} already exists; resume it instead of starting it again",
            )
        git = self._git_for(base_ref)
        try:
            workspace = await asyncio.to_thread(git.create, run_id)
        except Exception as exc:
            raise _facade_error(exc) from exc
        port = _GitWorkspacePort(
            git,
            precreated=workspace,
            keep_worktree=self._config.workspace.keep_worktree,
        )
        try:
            raw_sandbox = self._sandbox_for(workspace)
            sandbox = self._register_run_sandbox(run_id, raw_sandbox)
            dispose_lock = self._mcp_locks.get(run_id) if raw_sandbox is self._sandbox else None
            orchestrator = self._build_orchestrator(sandbox, workspace.root, dispose_lock=dispose_lock)
            session = self._build_session(
                run_id=run_id,
                spec=spec,
                port=port,
                executor=orchestrator,
                planner=orchestrator,
                budget=self._budget_for(run_id),
                config_hash=self._config_hash,
                tenant_key=tenant_key,
                live_feedback=live_feedback,
            )
        except Exception as exc:
            try:
                await asyncio.to_thread(port.dispose, workspace)
            except Exception:  # noqa: BLE001, S110 - the construction failure is the actionable one
                pass
            raise _facade_error(exc) from exc
        self._active_sessions[run_id] = session
        if live_feedback:
            self._live_sessions.add(run_id)
            for pending_id, pending_text in self._pending_feedback.pop(run_id, []):
                session.queue_feedback(pending_text, decision_id=pending_id)
        result: CodingRunResult | None = None
        try:
            result = await session.start()
        except Exception as exc:
            # The session disposes the worktree on most start failures, but a
            # pre-session refusal happens before it takes ownership; a second
            # disposal is a harmless workspace_lost.
            try:
                await asyncio.to_thread(port.dispose, workspace)
            except Exception:  # noqa: BLE001, S110 - the start failure is the actionable one
                pass
            raise _facade_error(exc) from exc
        finally:
            self._active_sessions.pop(run_id, None)
            self._live_sessions.discard(run_id)
            self._run_sandboxes.pop(run_id, None)
            self._mcp_locks.pop(run_id, None)
        return await self._write_report(result)

    async def _resume_run(self, run_id: str, *, feedback: str | None) -> CodingRunResult:
        await self._ensure_open()
        try:
            run = await self._store.get_run(run_id)
            if run is None:
                raise CodingFacadeError("run_not_found", f"coding run {run_id!r} was not found")
            workspace = await asyncio.to_thread(self._workspace.load, run)
            raw_sandbox = self._sandbox_for(workspace)
            sandbox = self._register_run_sandbox(run_id, raw_sandbox)
            dispose_lock = self._mcp_locks.get(run_id) if raw_sandbox is self._sandbox else None
            orchestrator = self._build_orchestrator(sandbox, workspace.root, dispose_lock=dispose_lock)
            port = _GitWorkspacePort(
                self._workspace,
                keep_worktree=self._config.workspace.keep_worktree,
            )
            session = self._build_session(
                run_id=run_id,
                spec=CodingTaskSpec(goal=run.goal),
                port=port,
                executor=orchestrator,
                planner=None,
                budget=self._budget_for(run_id),
                config_hash=self._config_hash,
                tenant_key=run.tenant_key,
                live_feedback=True,
            )
            self._active_sessions[run_id] = session
            self._live_sessions.add(run_id)
            for pending_id, pending_text in self._pending_feedback.pop(run_id, []):
                session.queue_feedback(pending_text, decision_id=pending_id)
            result: CodingRunResult | None = None
            try:
                result = await session.resume(workspace=workspace, feedback=feedback)
            finally:
                self._active_sessions.pop(run_id, None)
                self._live_sessions.discard(run_id)
                self._run_sandboxes.pop(run_id, None)
                self._mcp_locks.pop(run_id, None)
        except Exception as exc:
            raise _facade_error(exc) from exc
        return await self._write_report(result)

    async def _write_report(self, result: CodingRunResult) -> CodingRunResult:
        try:
            path = await self._report_builder.write(self._store, result.run_id, directory=self._reports_directory())
        except Exception as exc:  # noqa: BLE001 - a report failure must not hide a finished run
            code = getattr(exc, "code", None)
            label = f"{code}: {exc}" if isinstance(code, str) and code else f"{type(exc).__name__}: {exc}"
            message = f"report write failed: {label}"
            detail = f"{result.detail}; {message}" if result.detail else message
            return replace(result, detail=detail)
        return replace(result, report_path=path)

    def _reports_directory(self) -> Path:
        if self._reports_dir_override is not None:
            return self._reports_dir_override
        store_path = getattr(self._store, "path", None)
        base = Path(store_path).expanduser() if store_path is not None else Path(self._config.store.path).expanduser()
        if str(base) == ":memory:":
            base = Path(self._config.store.path).expanduser()
        return base.parent / "reports"

    def _read_session(self, run_id: str) -> OrchidCodingRun:
        return self._build_session(
            run_id=run_id,
            spec=CodingTaskSpec(goal="read-only coding run"),
            port=_GitWorkspacePort(
                self._workspace,
                keep_worktree=self._config.workspace.keep_worktree,
            ),
            executor=_NullExecutor(),
            planner=None,
            budget=NullBudgetCounter(),
        )

    def _build_session(
        self,
        *,
        run_id: str,
        spec: CodingTaskSpec,
        port: WorkspacePort,
        executor: TaskExecutor,
        planner: Any | None,
        budget: BudgetCounter,
        config_hash: str | None = None,
        tenant_key: str | None = None,
        live_feedback: bool = False,
    ) -> OrchidCodingRun:
        return OrchidCodingRun(
            run_id=run_id,
            spec=spec,
            store=self._store,
            workspace=port,
            executor=executor,
            clock=self._clock,
            planner=planner,
            budget=budget,
            max_tasks=self._config.limits.max_tasks,
            deadline_minutes=self._config.limits.deadline_minutes,
            cancel_poll_seconds=float(self._config.runtime.cancel_poll_seconds),
            config_hash=config_hash,
            tenant_key=tenant_key,
            live_feedback=live_feedback,
            recorder=self._event_recorder,
            event_retention_limit=self._config.events.retention_events,
        )

    def _build_orchestrator(
        self,
        sandbox: OrchidSandbox,
        root: Path | None = None,
        *,
        dispose_lock: asyncio.Lock | None = None,
    ) -> CodingOrchestrator:
        code_rag = self._code_rag
        if code_rag is None and root is not None and self._config.rag.enabled:
            code_rag = build_code_rag(
                self._config,
                root=root,
                reader=self._vector_reader,
                writer=self._vector_writer,
            )
        elif not self._config.rag.enabled:
            code_rag = None
        return CodingOrchestrator(
            roles=self._roles,
            model_factory=build_chat_model,
            store=self._store,
            sandbox=sandbox,
            applier_factory=self._applier_factory,
            pause_manager=self._pause_manager,
            ledger=self._ledger,
            limits=self._config.limits,
            clock=self._clock,
            context_config=self._config.context,
            target_config=self._config.target,
            compat_config=self._config.compat,
            review_config=self._config.review,
            declared_tools={tool.name: tool for tool in self._config.host_tools},
            promotion_config=(self._config.memory.promotion if self._config.memory is not None else None),
            memory_evaluator=self._memory_evaluator,
            code_rag=code_rag,
            dispose_lock=dispose_lock,
            command_timeout_seconds=float(self._config.sandbox.command_timeout_seconds),
            recorder=self._event_recorder,
            event_retention_limit=self._config.events.retention_events,
            council_config=self._config.council,
            council_roles=self._council_roles,
            council_compiled=self._council_compiled,
            decision_models=self._decision_models,
            decision_agents_config=self._decision_agents_config,
            reviewer_pool=self._reviewer_pool,
        )

    def _register_run_sandbox(self, run_id: str, sandbox: OrchidSandbox) -> OrchidSandbox:
        lock = self._mcp_locks.setdefault(run_id, asyncio.Lock())
        managed = sandbox if sandbox is self._sandbox else _CoordinatedSandbox(sandbox, lock)
        self._run_sandboxes[run_id] = managed
        return managed

    def _sandbox_for(self, workspace: OrchidWorkspace) -> OrchidSandbox:
        if self._sandbox is not None:
            return self._sandbox
        return OrchidDockerSandbox(workspace=workspace, config=self._config.sandbox)

    def _applier_factory(self, root: Path) -> EditApplier:
        return EditApplier(
            root,
            include=self._config.target.include,
            exclude=self._config.target.exclude,
            allow_delete=self._config.target.allow_delete,
            backend_selector=backend_selector(root),
        )

    def _budget_for(self, run_id: str) -> BudgetCounter:
        if self._ledger is None:
            return NullBudgetCounter()
        routes = tuple(self._quota_policy.routes.values()) if self._quota_policy is not None else ()
        return self._ledger.for_run(run_id, routes=routes)

    def _resumer_for(self, run_id: str) -> _RunResumer:
        return _RunResumer(self, run_id)

    def _git_for(self, base_ref: str | None) -> WorkspaceGit:
        if base_ref is None or base_ref == self._workspace.base_ref:
            return self._workspace
        return replace(self._workspace, base_ref=base_ref)

    def _new_run_id(self) -> str:
        return uuid.uuid4().hex

    def _now(self) -> datetime:
        now = self._clock.now()
        return now if now.tzinfo is not None else now.replace(tzinfo=UTC)

    async def _ensure_open(self, *, allow_closing: bool = False) -> None:
        if self._closed or (self._closing and not allow_closing):
            raise CodingFacadeError("facade_closed", "the coding facade is closed")
        if self._opened:
            return
        try:
            await self._store.open()
        except Exception as exc:
            raise _facade_error(exc) from exc
        self._opened = True


_TERMINAL_RUN_STATUSES: frozenset[str] = frozenset({"completed", "partial", "failed", "aborted", "cancelled"})
_MAX_CURSOR = 2**63 - 1


def _event_envelope(event: Any) -> dict[str, Any]:
    if isinstance(event, Mapping):
        payload = event.get("payload", {})
        return {
            "run_id": event.get("run_id"),
            "seq": int(event.get("seq", 0)) if str(event.get("seq", "")).lstrip("-").isdigit() else event.get("seq"),
            "type": event.get("type", event.get("event_type")),
            "timestamp": event.get("timestamp", event.get("created_at")),
            "payload": dict(payload) if isinstance(payload, Mapping) else {},
        }
    payload = getattr(event, "payload", {}) or {}
    if not isinstance(payload, Mapping):
        payload = {}
    return {
        "run_id": getattr(event, "run_id", None),
        "seq": int(getattr(event, "seq", 0)),
        "type": getattr(event, "event_type", getattr(event, "type", None)),
        "timestamp": getattr(event, "created_at", getattr(event, "timestamp", None)),
        "payload": dict(payload),
    }


def _envelope_seq(envelope: Mapping[str, Any]) -> int | None:
    value = envelope.get("seq")
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


async def _call_event_source(source: Callable[..., Any], run_id: str, after_seq: int) -> Sequence[Any]:
    try:
        parameters = [
            parameter
            for parameter in inspect.signature(source).parameters.values()
            if parameter.kind in {parameter.POSITIONAL_ONLY, parameter.POSITIONAL_OR_KEYWORD}
        ]
    except (TypeError, ValueError):
        parameters = []
    if len(parameters) >= 3:
        result = source(run_id, after_seq, None)
    elif len(parameters) == 2:
        result = source(run_id, after_seq)
    elif len(parameters) == 1:
        result = source(run_id)
    else:
        result = source()
    if inspect.isawaitable(result):
        result = await result
    if result is None:
        return ()
    if isinstance(result, Mapping):
        return (result,)
    return tuple(result)


def _require_spec(spec: CodingTaskSpec) -> None:
    if not isinstance(spec, CodingTaskSpec):
        raise CodingFacadeError("config_invalid", f"run() needs a CodingTaskSpec, not {type(spec).__name__}")


def _parse_coding_input(
    coding_input: Mapping[str, Any],
) -> tuple[CodingTaskSpec, str | None, str | None]:
    """Validate one trigger payload without inventing defaults for required fields."""

    if not isinstance(coding_input, Mapping):
        raise CodingFacadeError("config_invalid", "coding_input must be a mapping")
    goal = coding_input.get("goal")
    if not isinstance(goal, str) or not goal.strip():
        raise CodingFacadeError("config_invalid", "coding_input.goal must be a non-empty string")
    acceptance = _string_tuple(coding_input.get("acceptance"), "acceptance")
    target_paths = _string_tuple(coding_input.get("target_paths"), "target_paths")
    constraints = _string_tuple(coding_input.get("constraints"), "constraints")
    run_id = coding_input.get("run_id")
    if run_id is not None and (not isinstance(run_id, str) or not run_id.strip()):
        raise CodingFacadeError("config_invalid", "coding_input.run_id must be a non-empty string when present")
    base_ref = coding_input.get("base_ref")
    if base_ref is not None and (not isinstance(base_ref, str) or not base_ref.strip()):
        raise CodingFacadeError("config_invalid", "coding_input.base_ref must be a non-empty string when present")
    try:
        spec = CodingTaskSpec(
            goal=goal,
            acceptance=acceptance,
            target_paths=target_paths,
            constraints=constraints,
        )
    except ValueError as exc:
        raise CodingFacadeError("config_invalid", f"coding_input is not a valid task: {exc}") from exc
    return spec, run_id, base_ref


def _string_tuple(value: Any, field: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise CodingFacadeError("config_invalid", f"coding_input.{field} must be a list of strings")
    if not all(isinstance(item, str) for item in value):
        raise CodingFacadeError("config_invalid", f"coding_input.{field} must contain only strings")
    return tuple(value)


def _facade_error(exc: Exception) -> CodingFacadeError:
    """Preserve an underlying stable code; otherwise report an internal error."""

    if isinstance(exc, CodingFacadeError):
        return exc
    code = getattr(exc, "code", None)
    if not isinstance(code, str) or not code.strip():
        code = "internal_error"
    return CodingFacadeError(code, str(exc))


def _feedback_decision_id(run_id: str, idempotency_key: str) -> str:
    digest = hashlib.sha256(f"{run_id}:{idempotency_key}".encode()).hexdigest()[:32]
    return f"feedback-{digest}"


def _heartbeat_is_fresh(heartbeat: Any, *, now: datetime, stale_seconds: int = 30) -> bool:
    if heartbeat is None:
        return False
    try:
        beat = datetime.fromisoformat(heartbeat.beat_at)
    except (TypeError, ValueError):
        return False
    if beat.tzinfo is None:
        beat = beat.replace(tzinfo=UTC)
    return (now - beat.astimezone(UTC)).total_seconds() <= stale_seconds
