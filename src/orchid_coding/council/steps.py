"""Deterministic council proposer step, runtime protocol and ContextVar scope.

The step reads the per-run ``CouncilRuntime`` from an async-task-local
``ContextVar`` so one pipeline execution never leaks runtime state into another.
It validates the map input shape, bounds the task/context snapshot and returns a
JSON-safe proposal mapping for the pipeline map join. No source writes, provider
imports or unbounded payloads happen here.
"""

from __future__ import annotations

import inspect
import math
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

from orchid_ai import OrchidDecisionModel

__all__ = [
    "COUNCIL_MAX_CONTEXT_CHARS",
    "COUNCIL_MAX_PROPOSAL_CHARS",
    "CouncilProposal",
    "CouncilRuntime",
    "CouncilRuntimeError",
    "CouncilStepError",
    "ProposalRequest",
    "current_council_runtime",
    "propose_candidate",
    "use_council_runtime",
]

COUNCIL_MAX_CONTEXT_CHARS = 8000
COUNCIL_MAX_PROPOSAL_CHARS = 20_000
_MAX_TASK_TEXT = 2000
_MAX_LIST_ITEMS = 50
_MAX_ITEM_CHARS = 500
_MAX_PROMPT_CHARS = 8000
_MAX_SUMMARY_CHARS = 500
_MAX_USAGE_KEYS = 16


class CouncilRuntimeError(RuntimeError):
    """No council runtime is active in the current async task."""

    code = "council_runtime_missing"


class CouncilStepError(RuntimeError):
    """A council pipeline step received invalid/bounded data or a bad result."""

    code = "council_step_invalid"


@dataclass(frozen=True, slots=True)
class ProposalRequest:
    """Bounded proposer request constructed by ``propose_candidate``."""

    index: int
    agent: str
    model: str
    prompt: str
    task: Mapping[str, Any]
    context: str


@dataclass(frozen=True, slots=True)
class CouncilProposal:
    """Frozen proposer output returned by a ``CouncilRuntime``."""

    proposal: str
    agent: str
    model: str
    summary: str = ""
    usage: Mapping[str, int] = field(default_factory=dict)
    latency_ms: float = 0.0
    fallback: bool = False


class CouncilRuntime(Protocol):
    """Per-run collaborator injected by the composition root.

    The production runtime (P-136) owns counting models, ledger/counters,
    event/decision hooks and the clock. ``propose_candidate`` only calls
    ``propose``; ``make_judge_model`` lets the runner inject its judge adapter;
    ``now``, ``emit_event`` and ``record_decision`` expose the remaining hooks
    for orchestration code.
    """

    async def propose(self, request: ProposalRequest) -> CouncilProposal: ...

    def make_judge_model(self, *, labels: Sequence[str], question: str) -> OrchidDecisionModel: ...

    def now(self) -> datetime: ...

    async def emit_event(self, event_type: str, payload: Mapping[str, Any]) -> None: ...

    async def record_decision(self, point: str, outcome: Mapping[str, Any]) -> None: ...


_RUNTIME: ContextVar[CouncilRuntime | None] = ContextVar("orchid_coding_council_runtime", default=None)


@contextmanager
def use_council_runtime(runtime: CouncilRuntime) -> Iterator[CouncilRuntime]:
    """Bind ``runtime`` for the current async task and reset it in ``finally``."""

    if runtime is None:
        raise TypeError("council runtime must not be None")
    token = _RUNTIME.set(runtime)
    try:
        yield runtime
    finally:
        _RUNTIME.reset(token)


def current_council_runtime() -> CouncilRuntime:
    """Return the task-local runtime or raise a typed missing-runtime error."""

    runtime = _RUNTIME.get()
    if runtime is None:
        raise CouncilRuntimeError("no council runtime is active for this pipeline step")
    return runtime


def _clip(value: Any, limit: int) -> str:
    text = "" if value is None else str(value)
    return text[:limit]


def _bounded_task(task: Any) -> dict[str, Any]:
    if not isinstance(task, Mapping):
        raise CouncilStepError("council input.task must be a mapping")
    goal = _clip(task.get("goal", ""), _MAX_TASK_TEXT)
    acceptance_raw = task.get("acceptance", [])
    if not isinstance(acceptance_raw, Sequence) or isinstance(acceptance_raw, (str, bytes, bytearray)):
        raise CouncilStepError("council input.task.acceptance must be a list")
    paths_raw = task.get("target_paths", [])
    if not isinstance(paths_raw, Sequence) or isinstance(paths_raw, (str, bytes, bytearray)):
        raise CouncilStepError("council input.task.target_paths must be a list")
    constraints_raw = task.get("constraints", [])
    if not isinstance(constraints_raw, Sequence) or isinstance(constraints_raw, (str, bytes, bytearray)):
        raise CouncilStepError("council input.task.constraints must be a list")
    return {
        "goal": goal,
        "acceptance": [_clip(item, _MAX_ITEM_CHARS) for item in list(acceptance_raw)[:_MAX_LIST_ITEMS]],
        "target_paths": [_clip(item, _MAX_ITEM_CHARS) for item in list(paths_raw)[:_MAX_LIST_ITEMS]],
        "constraints": [_clip(item, _MAX_ITEM_CHARS) for item in list(constraints_raw)[:_MAX_LIST_ITEMS]],
    }


def _select_item(ctx: Any) -> tuple[dict[str, Any], int]:
    job = getattr(ctx, "job", None)
    index_raw = getattr(job, "index", None) if job is not None else None
    if isinstance(index_raw, bool) or not isinstance(index_raw, int) or index_raw < 0:
        raise CouncilStepError("council step requires a non-negative integer job.index")
    index = index_raw
    item = getattr(job, "item", None) if job is not None else None
    if item is None:
        mapping_context = getattr(ctx, "mapping_context", None)
        if isinstance(mapping_context, Mapping):
            candidate = mapping_context.get("proposer")
            if isinstance(candidate, Mapping):
                item = candidate
    if item is None:
        source_input = getattr(ctx, "input", None)
        proposers = source_input.get("proposers") if isinstance(source_input, Mapping) else None
        if not isinstance(proposers, Sequence) or isinstance(proposers, (str, bytes, bytearray)):
            raise CouncilStepError("council input.proposers must be a list of proposer mappings")
        if not 0 <= index < len(proposers):
            raise CouncilStepError(f"council proposer index {index} is outside input.proposers")
        item = proposers[index]
    if not isinstance(item, Mapping):
        raise CouncilStepError("council proposer item must be a mapping")
    agent = item.get("agent")
    model = item.get("model")
    prompt = item.get("prompt", "")
    if not isinstance(agent, str) or not agent.strip():
        raise CouncilStepError("council proposer item needs a non-empty 'agent'")
    if not isinstance(model, str) or not model.strip():
        raise CouncilStepError("council proposer item needs a non-empty 'model'")
    if not isinstance(prompt, str):
        raise CouncilStepError("council proposer item 'prompt' must be a string")
    return {
        "agent": _clip(agent.strip(), _MAX_ITEM_CHARS),
        "model": _clip(model.strip(), _MAX_ITEM_CHARS),
        "prompt": _clip(prompt, _MAX_PROMPT_CHARS),
    }, index


def _coerce_usage(value: Any) -> dict[str, int]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise CouncilStepError("council proposal usage must be a mapping")
    if any(not isinstance(key, str) for key in value):
        raise CouncilStepError("council proposal usage keys must be strings")
    usage: dict[str, int] = {}
    for key in sorted(value)[:_MAX_USAGE_KEYS]:
        item = value[key]
        if isinstance(item, bool) or not isinstance(item, int) or item < 0:
            raise CouncilStepError(f"council proposal usage[{key!r}] must be a non-negative integer")
        usage[_clip(key, 48)] = min(item, 1_000_000_000_000)
    return usage


def _coerce_proposal(result: Any, *, request: ProposalRequest) -> CouncilProposal:
    if isinstance(result, CouncilProposal):
        proposal = result
    elif isinstance(result, Mapping):
        proposal = CouncilProposal(
            proposal=result.get("proposal", ""),
            agent=result.get("agent", request.agent),
            model=result.get("model", request.model),
            summary=result.get("summary", ""),
            usage=result.get("usage", {}),
            latency_ms=result.get("latency_ms", 0.0),
            fallback=result.get("fallback", False),
        )
    else:
        raise CouncilStepError("council runtime.propose must return CouncilProposal or a mapping")
    text = proposal.proposal
    if not isinstance(text, str):
        raise CouncilStepError("council proposal text must be a string")
    agent = proposal.agent if isinstance(proposal.agent, str) and proposal.agent.strip() else request.agent
    model = proposal.model if isinstance(proposal.model, str) and proposal.model.strip() else request.model
    summary = proposal.summary if isinstance(proposal.summary, str) else ""
    latency = proposal.latency_ms
    if isinstance(latency, bool) or not isinstance(latency, (int, float)):
        raise CouncilStepError("council proposal latency_ms must be a finite non-negative number")
    try:
        latency_value = float(latency)
    except OverflowError as exc:
        raise CouncilStepError("council proposal latency_ms must be a finite non-negative number") from exc
    if not math.isfinite(latency_value) or latency_value < 0:
        raise CouncilStepError("council proposal latency_ms must be a finite non-negative number")
    return CouncilProposal(
        proposal=text[:COUNCIL_MAX_PROPOSAL_CHARS],
        agent=_clip(agent, _MAX_ITEM_CHARS),
        model=_clip(model, _MAX_ITEM_CHARS),
        summary=_clip(summary, _MAX_SUMMARY_CHARS),
        usage=_coerce_usage(proposal.usage),
        latency_ms=latency_value,
        fallback=bool(proposal.fallback),
    )


# ORCHID-MEM: 01a28029-6155-7994-915d-6dca69f5dcac — Council propose_candidate deterministic step bound to task-local runtime context.
async def propose_candidate(ctx: Any, **params: Any) -> dict[str, Any]:
    """Pipeline deterministic step: one proposer call via the active runtime.

    ``params`` are accepted for the deterministic-step contract but carry no
    behavior; shape/type errors raise bounded :class:`CouncilStepError` values
    and missing runtime context raises :class:`CouncilRuntimeError`.
    """

    del params
    runtime = current_council_runtime()
    job = getattr(ctx, "job", None)
    if job is None:
        raise CouncilStepError("council step context has no job")
    source_input = getattr(ctx, "input", None)
    if not isinstance(source_input, Mapping):
        raise CouncilStepError("council step context has no input mapping")
    task = _bounded_task(source_input.get("task"))
    raw_context = source_input.get("context", "")
    if not isinstance(raw_context, str):
        raise CouncilStepError("council input.context must be a string")
    context = raw_context[:COUNCIL_MAX_CONTEXT_CHARS]
    item, index = _select_item(ctx)
    request = ProposalRequest(
        index=index,
        agent=item["agent"],
        model=item["model"],
        prompt=item["prompt"],
        task=task,
        context=context,
    )
    try:
        result = runtime.propose(request)
        if inspect.isawaitable(result):
            result = await result
    except CouncilStepError:
        raise
    except Exception as exc:
        raise CouncilStepError(f"council proposer failed: {type(exc).__name__}") from exc
    proposal = _coerce_proposal(result, request=request)
    return {
        "index": index,
        "agent": proposal.agent,
        "model": proposal.model,
        "proposal": proposal.proposal,
        "summary": proposal.summary,
        "usage": dict(proposal.usage),
        "latency_ms": proposal.latency_ms,
        "fallback": proposal.fallback,
    }
