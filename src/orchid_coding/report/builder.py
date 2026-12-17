"""Deterministic audit report for one coding run.

The report is a projection of the store, not a second source of truth: every
field is read from ``coding_runs`` and its child tables, free text is redacted
before it is rendered, and the diff is capped. A JSON summary carries the same
values for machine consumers. The builder never calls a model and never reads
the environment.

Counters are derived from the rows the run already writes. A model call is
recorded once per quota window, so the call count is read from one horizon
(``5h`` when present) instead of summing every window. A stale or invalid edit
is a failure decision or a terminal task payload, not a missing journal row:
the journal only contains edits that were applied.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar

from ..config.schema import ReportIntegrityConfig
from ..security.redaction import RedactionPattern, redact_secrets, redaction_markers
from ..store.base import (
    CodingApproval,
    CodingContextManifest,
    CodingDecision,
    CodingEdit,
    CodingHeartbeat,
    CodingMemory,
    CodingRun,
    CodingSkillActivation,
    CodingTask,
    HostToolInvocation,
    OrchidCodingStore,
    UsageWindow,
)
from .integrity import (
    HMACReportSigner,
    compute_report_integrity,
    render_markdown_with_integrity,
)

__all__ = [
    "DEFAULT_MAX_DIFF_CHARS",
    "ReportBuilder",
    "ReportError",
    "RunCounters",
    "RunReport",
    "redact_secrets",
]

DEFAULT_MAX_DIFF_CHARS = 200_000
_TRUNCATED_DIFF = "\n... [diff truncated] ...\n"


class _Redactor:
    """Apply every pattern once per distinct string and count the operations."""

    def __init__(self, extra: Sequence[RedactionPattern]) -> None:
        self._extra = tuple(extra)
        self._cache: dict[str, str] = {}
        self.count = 0

    def __call__(self, text: str) -> str:
        if text in self._cache:
            return self._cache[text]
        redacted, count = redact_secrets(text, extra_patterns=self._extra)
        self._cache[text] = redacted
        self.count += count
        return redacted


class ReportError(RuntimeError):
    """The report cannot be built from the store."""

    code: ClassVar[str] = "run_not_found"


@dataclass(frozen=True, slots=True)
class RunCounters:
    """The audit counters the report and the SLO checks read."""

    edits_applied: int = 0
    edits_stale: int = 0
    edits_invalid: int = 0
    calls_per_role: Mapping[str, int] = field(default_factory=dict)
    heartbeats: int = 0
    approval_latency_ms: tuple[int, ...] = ()
    sandbox_duration_ms: int = 0
    sandbox_timeouts: int = 0
    task_durations_ms: tuple[int, ...] = ()
    host_executions: int = 0
    framework_initiated_calls: int = 0
    downgrades: int = 0
    skills_activated: int = 0
    context_writes: int = 0
    memory_proposed: int = 0
    memory_merged: int = 0
    memory_conflicted: int = 0
    memory_promoted: int = 0
    memory_rejected: int = 0
    memory_stale: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "edits": {
                "applied": self.edits_applied,
                "stale": self.edits_stale,
                "invalid": self.edits_invalid,
            },
            "calls_per_role": dict(self.calls_per_role),
            "heartbeats": self.heartbeats,
            "approval_latency_ms": list(self.approval_latency_ms),
            "sandbox_duration_ms": self.sandbox_duration_ms,
            "sandbox_timeouts": self.sandbox_timeouts,
            "task_durations_ms": list(self.task_durations_ms),
            "host_executions": self.host_executions,
            "framework_initiated_calls": self.framework_initiated_calls,
            "downgrades": self.downgrades,
            "skills_activated": self.skills_activated,
            "context_writes": self.context_writes,
            "memory_proposed": self.memory_proposed,
            "memory_merged": self.memory_merged,
            "memory_conflicted": self.memory_conflicted,
            "memory_promoted": self.memory_promoted,
            "memory_rejected": self.memory_rejected,
            "memory_stale": self.memory_stale,
        }


@dataclass(frozen=True, slots=True)
class RunReport:
    """The rendered Markdown, its JSON summary and the counters behind both."""

    run_id: str
    generated_at: str
    markdown: str
    summary: Mapping[str, Any]
    counters: RunCounters
    redactions: int
    diff_truncated: bool
    integrity: Mapping[str, Any] = field(default_factory=dict)

    def to_json(self) -> str:
        return json.dumps(self.summary, indent=2, sort_keys=True)


@dataclass(frozen=True, slots=True)
class _ReportData:
    run: CodingRun
    tasks: tuple[CodingTask, ...]
    edits: tuple[CodingEdit, ...]
    approvals: tuple[CodingApproval, ...]
    usage: tuple[UsageWindow, ...]
    manifests: tuple[CodingContextManifest, ...]
    host_tools: tuple[HostToolInvocation, ...]
    decisions: tuple[CodingDecision, ...]
    activations: tuple[CodingSkillActivation, ...]
    memory: tuple[CodingMemory, ...]
    heartbeat: CodingHeartbeat | None


# ORCHID-MEM: 01a26996-0247-7302-b2a1-8e868441de24 — Deterministic audit report, JSON summary, secret redaction and run counters.
class ReportBuilder:
    """Read one run and render a deterministic report; no model, no implicit environment."""

    def __init__(
        self,
        *,
        max_diff_chars: int = DEFAULT_MAX_DIFF_CHARS,
        clock: Callable[[], datetime] | None = None,
        extra_secret_patterns: Sequence[RedactionPattern] = (),
        integrity_config: ReportIntegrityConfig | None = None,
        key_provider: Any | None = None,
        signer: HMACReportSigner | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        if isinstance(max_diff_chars, bool) or not isinstance(max_diff_chars, int) or max_diff_chars < 1:
            raise ValueError("max_diff_chars must be a positive integer")
        self._max_diff_chars = max_diff_chars
        self._clock = clock or (lambda: datetime.now(UTC))
        self._extra = tuple(extra_secret_patterns)
        config = integrity_config or ReportIntegrityConfig()
        self._integrity_config = config
        if signer is not None:
            self._signer = signer
        elif config.sign:
            from .integrity import FileOrEnvSigningKeyProvider, FileSigningKeyProvider

            if key_provider is not None:
                provider: Any = key_provider
            elif config.key_file is not None:
                provider = FileSigningKeyProvider(config.key_file)
            else:
                provider = FileOrEnvSigningKeyProvider(
                    key_file=None,
                    key_env=config.key_env,
                    environ=env,
                )
            self._signer = HMACReportSigner(provider, key_id=config.key_id)
        else:
            self._signer = None

    async def build(self, store: OrchidCodingStore, run_id: str) -> RunReport:
        """Read one run and return its report; a missing run is a typed error."""

        run = await store.get_run(run_id)
        if run is None:
            raise ReportError(f"coding run {run_id!r} was not found")
        run_tenant = getattr(run, "tenant_key", None)
        raw_memory = tuple(await store.list_memory())
        memory = tuple(
            item for item in raw_memory if getattr(item, "tenant_key", None) == run_tenant or item.scope == "global"
        )
        data = _ReportData(
            run=run,
            tasks=tuple(await store.list_tasks(run_id)),
            edits=tuple(await store.list_edits(run_id)),
            approvals=tuple(await store.list_approvals(run_id)),
            usage=tuple(await store.usage_windows(run_id=run_id)),
            manifests=tuple(await store.list_context_manifests(run_id)),
            host_tools=tuple(await store.list_host_tool_invocations(run_id)),
            decisions=tuple(await store.list_decisions(run_id)),
            activations=tuple(await store.list_skill_activations(run_id)),
            memory=memory,
            heartbeat=await store.latest_heartbeat(run_id),
        )
        return _render(
            data,
            generated_at=_now(self._clock),
            max_diff_chars=self._max_diff_chars,
            extra=self._extra,
            signer=self._signer,
        )

    async def write(
        self,
        store: OrchidCodingStore,
        run_id: str,
        *,
        directory: str | Path,
    ) -> Path:
        """Write ``<run_id>.md`` atomically and record its path on the run row."""

        report = await self.build(store, run_id)
        target_dir = Path(directory).expanduser()
        target_dir.mkdir(parents=True, exist_ok=True)
        _chmod(target_dir, 0o700)
        path = target_dir / f"{run_id}.md"
        temporary = target_dir / f".{run_id}.md.tmp"
        sidecar = target_dir / f"{run_id}.sig.json"
        sidecar_temp = target_dir / f".{run_id}.sig.json.tmp"
        signed = report.integrity.get("signed") is True
        try:
            temporary.write_text(report.markdown, encoding="utf-8")
            _chmod(temporary, 0o600)
            if signed:
                sidecar_temp.write_text(
                    json.dumps(dict(report.integrity), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
                    + "\n",
                    encoding="utf-8",
                )
                _chmod(sidecar_temp, 0o600)
            temporary.replace(path)
            if signed:
                sidecar_temp.replace(sidecar)
            elif sidecar.exists():
                sidecar.unlink(missing_ok=True)
        except BaseException:
            temporary.unlink(missing_ok=True)
            sidecar_temp.unlink(missing_ok=True)
            raise
        await store.update_run(run_id, at=report.generated_at, report_path=str(path))
        return path


def _render(
    data: _ReportData,
    *,
    generated_at: str,
    max_diff_chars: int,
    extra: Sequence[RedactionPattern],
    signer: HMACReportSigner | None = None,
) -> RunReport:
    redact = _Redactor(extra)
    counters = _counters(data)
    diff, diff_stat, state_head, detail = _extract_run_state(data)
    redacted_diff = redact(diff)
    capped_diff, truncated = _cap_diff(redacted_diff, max_diff_chars)
    redacted_stat = _clip(redact(diff_stat), max_diff_chars)
    head_sha = data.run.head_sha or state_head

    summary = _summary(
        data,
        counters=counters,
        head_sha=head_sha,
        detail=detail,
        diff=capped_diff,
        diff_stat=redacted_stat,
        truncated=truncated,
        redact=redact,
    )
    lines = _markdown(
        data,
        counters=counters,
        head_sha=head_sha,
        detail=detail,
        diff_stat=redacted_stat,
        diff=capped_diff,
        truncated=truncated,
        max_diff_chars=max_diff_chars,
        generated_at=generated_at,
        redact=redact,
    )
    markers = max(
        sum(redaction_markers(line) for line in lines),
        redaction_markers(json.dumps(summary, sort_keys=True, default=str)),
    )
    redactions = max(redact.count, markers)
    summary["redactions"] = redactions
    lines.extend(["", "## Redaction", ""])
    if redactions:
        lines.append(f"{redactions} redaction operation(s) were applied before rendering.")
    else:
        lines.append("No secret material was detected.")
    markdown_body = "\n".join(lines).rstrip() + "\n"
    integrity = compute_report_integrity(
        run_id=data.run.id,
        markdown_body=markdown_body,
        summary=summary,
        signer=signer,
    )
    summary["integrity"] = dict(integrity)
    markdown = render_markdown_with_integrity(markdown_body, integrity)
    return RunReport(
        run_id=data.run.id,
        generated_at=generated_at,
        markdown=markdown,
        summary=summary,
        counters=counters,
        redactions=redactions,
        diff_truncated=truncated,
        integrity=integrity,
    )


def _markdown(
    data: _ReportData,
    *,
    counters: RunCounters,
    head_sha: str | None,
    detail: str | None,
    diff_stat: str,
    diff: str,
    truncated: bool,
    max_diff_chars: int,
    generated_at: str,
    redact: _Redactor,
) -> list[str]:
    run = data.run
    lines = [
        f"# Coding run {run.id}",
        "",
        f"- Status: {run.status}",
        f"- Goal: {redact(run.goal)}",
        f"- Branch: {run.branch or '(none)'}",
        f"- Base: {run.base_sha or '(unknown)'}",
        f"- Head: {head_sha or '(unknown)'}",
        f"- Workspace: {run.workspace_path}",
        f"- Created: {run.created_at}",
        f"- Started: {run.started_at or '(not started)'}",
        f"- Finished: {run.finished_at or '(not finished)'}",
        f"- Config hash: {run.config_hash or '(unknown)'}",
        f"- Generated: {generated_at}",
    ]
    if detail:
        lines.append(f"- Detail: {redact(detail)}")

    lines.extend(["", "## Tasks", ""])
    if not data.tasks:
        lines.append("(no tasks recorded)")
    else:
        lines.extend(["| # | Goal | Status | Attempts | Verdict |", "|---:|---|---|---:|---|"])
        for task in data.tasks:
            lines.append(
                f"| {task.sequence} | {_cell(redact(task.goal))} | {task.status} | "
                f"{task.attempts} | {_cell(redact(task.verifier_verdict or '(none)'))} |"
            )
        for task in data.tasks:
            attempts = task.payload.get("attempts")
            if not isinstance(attempts, list) or not attempts:
                continue
            lines.extend(["", f"### {task.id} attempts", ""])
            for attempt in attempts:
                if not isinstance(attempt, Mapping):
                    continue
                verdict = attempt.get("verifier_verdict")
                verdict_text = f", verdict={verdict}" if verdict else ""
                detail_text = f", detail={redact(str(attempt.get('detail')))}" if attempt.get("detail") else ""
                lines.append(
                    f"- attempt {attempt.get('number', '?')}: {attempt.get('status', '?')} "
                    f"({attempt.get('started_at', '?')} -> {attempt.get('finished_at') or '...'})"
                    f"{verdict_text}{detail_text}"
                )

    code_edits = [edit for edit in data.edits if edit.op != "context_write"]
    context_changes = [edit for edit in data.edits if edit.op == "context_write"]
    lines.extend(["", "## Reviews", ""])
    review_rows = _review_rows(data.tasks)
    if not review_rows:
        lines.append("(no reviews recorded)")
    else:
        has_pool_fields = any(
            any(key in record for key in ("risk", "reviewer_agent", "fallback", "risk_source"))
            for _, record in review_rows
        )
        if has_pool_fields:
            lines.extend(
                [
                    "| Task | Attempt | Model | Agent | Risk | Risk source | Fallback | Decision | Retry | Rationale |",
                    "|---|---:|---|---|---|---|---|---|---:|---|",
                ]
            )
        else:
            lines.extend(
                [
                    "| Task | Attempt | Model | Decision | Retry | Rationale |",
                    "|---|---:|---|---|---:|---|",
                ]
            )
        for task, record in review_rows:
            if has_pool_fields:
                fallback_value = record.get("fallback")
                fallback_text = "yes" if fallback_value is True else ("no" if "fallback" in record else "-")
                lines.append(
                    f"| {task.id} | {record.get('attempt', '-')} | {_cell(redact(str(record.get('model', ''))))} | "
                    f"{_cell(redact(str(record.get('reviewer_agent', '-'))))} | "
                    f"{_cell(redact(str(record.get('risk', '-'))))} | "
                    f"{_cell(redact(str(record.get('risk_source', '-'))))} | "
                    f"{fallback_text} | "
                    f"{_cell(redact(str(record.get('decision', ''))))} | {record.get('retry_count', 0)} | "
                    f"{_cell(redact(str(record.get('rationale', ''))))} |"
                )
            else:
                lines.append(
                    f"| {task.id} | {record.get('attempt', '-')} | {_cell(redact(str(record.get('model', ''))))} | "
                    f"{_cell(redact(str(record.get('decision', ''))))} | {record.get('retry_count', 0)} | "
                    f"{_cell(redact(str(record.get('rationale', ''))))} |"
                )

    council_rows = _council_rows(data.tasks)
    lines.extend(["", "## Council", ""])
    if not council_rows:
        lines.append("(no council records)")
    else:
        lines.extend(
            [
                "| Task | Outcome | Selected | Proposers | Judge | Label | Rationale | Usage | Fallbacks | Failures |",
                "|---|---|---|---|---|---|---|---:|---:|---|",
            ]
        )
        for task, record in council_rows:
            proposers = record.get("proposers")
            proposer_text = (
                ", ".join(
                    f"{item.get('agent', '?')} ({item.get('model', '?')})"
                    for item in proposers
                    if isinstance(item, Mapping)
                )
                if isinstance(proposers, list)
                else ""
            )
            judge = record.get("judge") if isinstance(record.get("judge"), Mapping) else {}
            usage = record.get("usage") if isinstance(record.get("usage"), Mapping) else {}
            usage_text = f"calls={usage.get('calls', 0)}, tokens={usage.get('total_tokens', 0)}" if usage else "-"
            failures = record.get("failures")
            failure_text = (
                "; ".join(
                    f"{failure.get('reason', '')}: {failure.get('detail', '')}"
                    for failure in failures
                    if isinstance(failure, Mapping)
                )
                if isinstance(failures, list)
                else ""
            )
            lines.append(
                f"| {task.id} | {_cell(redact(str(record.get('outcome', ''))))} | "
                f"{'yes' if record.get('selected') else 'no'} | "
                f"{_cell(redact(proposer_text))} | "
                f"{_cell(redact(str(judge.get('agent', ''))))} / {_cell(redact(str(judge.get('model', ''))))} | "
                f"{_cell(redact(str(judge.get('label', ''))))} | "
                f"{_cell(redact(str(judge.get('rationale', ''))))} | {_cell(usage_text)} | "
                f"{record.get('fallbacks', 0)} | {_cell(redact(failure_text))} |"
            )

    lines.extend(["", "## Edits", ""])
    if not code_edits:
        lines.append("(no edits recorded)")
    else:
        lines.extend(
            [
                "| Path | Op | Author | Before | After | Task | Rationale |",
                "|---|---|---|---|---|---|---|",
            ]
        )
        for edit in code_edits:
            lines.append(
                f"| {_cell(redact(edit.path))} | {edit.op} | {edit.author} | "
                f"{_short(edit.before_hash)} | {_short(edit.after_hash)} | {edit.task_id or '-'} | "
                f"{_cell(redact(edit.rationale or ''))} |"
            )

    lines.extend(["", "## Context changes", ""])
    if not context_changes:
        lines.append("(no context-file changes recorded)")
    else:
        lines.extend(
            [
                "| Path | Task | Before | After | Rationale |",
                "|---|---|---|---|---|",
            ]
        )
        for edit in context_changes:
            lines.append(
                f"| {_cell(redact(edit.path))} | {edit.task_id or '-'} | "
                f"{_short(edit.before_hash)} | {_short(edit.after_hash)} | "
                f"{_cell(redact(edit.rationale or ''))} |"
            )

    lines.extend(["", "## Approvals", ""])
    if not data.approvals:
        lines.append("(no approvals recorded)")
    else:
        lines.extend(
            [
                "| Kind | Risk | Decision | Created | Decided | Latency | Remember | Summary | Feedback |",
                "|---|---|---|---|---|---|---|---|---|",
            ]
        )
        for approval in data.approvals:
            request = approval.request if isinstance(approval.request, Mapping) else {}
            latency = _latency_ms(approval)
            lines.append(
                f"| {approval.kind} | {_cell(redact(str(request.get('risk', ''))))} | "
                f"{approval.decision or 'pending'} | {approval.created_at} | {approval.decided_at or '-'} | "
                f"{latency} | {'yes' if approval.remember else 'no'} | "
                f"{_cell(redact(str(request.get('summary', ''))))} | {_cell(redact(approval.feedback or ''))} |"
            )

    lines.extend(["", "## Usage", ""])
    if not data.usage:
        lines.append("(no model usage recorded)")
    else:
        lines.extend(
            [
                "| Window | Model | Role | Calls | Prompt | Completion | Estimated |",
                "|---|---|---|---:|---:|---:|---:|",
            ]
        )
        for window in data.usage:
            lines.append(
                f"| {window.window_key} | {redact(window.model)} | {redact(window.role)} | {window.calls} | "
                f"{window.prompt_tokens} | {window.completion_tokens} | "
                f"{'yes' if window.estimated_calls else 'no'} |"
            )
    downgrades = [decision for decision in data.decisions if decision.fallback or decision.point == "quota_downgrade"]
    lines.extend(["", f"Downgrades: {len(downgrades)}"])
    for decision in downgrades:
        lines.append(f"- {decision.point}: {redact(decision.outcome)}")

    lines.extend(["", "## Memory", ""])
    if not data.memory:
        lines.append("(no memory items recorded)")
    else:
        lines.extend(
            [
                "| Scope | Status | Kind | Statement | Expires |",
                "|---|---|---|---|---|",
            ]
        )
        for item in data.memory:
            lines.append(
                f"| {_cell(redact(item.scope))} | {_cell(redact(item.status))} | {_cell(redact(item.kind or ''))} | "
                f"{_cell(redact(item.statement))} | {_cell(redact(item.expires_at or ''))} |"
            )

    lines.extend(["", "## Skill activations", ""])
    if not data.activations:
        lines.append("(no skill activations recorded)")
    else:
        lines.extend(
            [
                "| Skill | Task | Source | Outcome | Skipped commands | Activated |",
                "|---|---|---|---|---|---|",
            ]
        )
        for activation in data.activations:
            skipped = ", ".join(redact(command) for command in activation.skipped_commands) or "-"
            lines.append(
                f"| {_cell(redact(activation.skill))} | {activation.task_id or '-'} | "
                f"{_cell(redact(activation.source_path or ''))} | {_cell(redact(activation.outcome or ''))} | "
                f"{_cell(skipped)} | {activation.activated_at} |"
            )

    lines.extend(["", "## Context manifests", ""])
    if not data.manifests:
        lines.append("(no context manifests recorded)")
    else:
        lines.extend(
            [
                "| Task | Included | Dropped | Segment tokens |",
                "|---|---:|---:|---|",
            ]
        )
        for manifest in data.manifests:
            tokens = ", ".join(f"{name}={count}" for name, count in sorted(manifest.segment_tokens.items()))
            lines.append(
                f"| {manifest.task_id or '-'} | {len(manifest.included)} | "
                f"{len(manifest.dropped)} | {_cell(redact(tokens))} |"
            )
        lines.extend(["", "Included and dropped entries:", ""])
        for manifest in data.manifests:
            included = _manifest_items(manifest.included, redact)
            dropped = _manifest_items(manifest.dropped, redact)
            lines.append(f"- {manifest.task_id or manifest.id}: included [{included}]; dropped [{dropped}]")

    lines.extend(["", "## Host tool invocations", ""])
    if not data.host_tools:
        lines.append("(no host tool invocations recorded)")
    else:
        lines.extend(
            [
                "| Tool | Argv | Cwd | Exit | Duration | Approver | Invoked |",
                "|---|---|---|---:|---:|---|---|",
            ]
        )
        for invocation in data.host_tools:
            lines.append(
                f"| {_cell(redact(invocation.tool))} | {_cell(redact(' '.join(invocation.argv)))} | "
                f"{_cell(redact(invocation.cwd))} | {invocation.exit_code if invocation.exit_code is not None else '-'} | "
                f"{invocation.duration_ms if invocation.duration_ms is not None else '-'} | "
                f"{_cell(redact(invocation.approver or ''))} | {invocation.invoked_at} |"
            )

    lines.extend(["", "## Decisions", ""])
    if not data.decisions:
        lines.append("(no decisions recorded)")
    else:
        lines.extend(
            [
                "| Point | Provider | Outcome | Model | Latency | Fallback |",
                "|---|---|---|---|---:|---|",
            ]
        )
        for decision in data.decisions:
            lines.append(
                f"| {decision.point} | {_cell(redact(decision.provider))} | "
                f"{_cell(_clip(redact(decision.outcome), 160))} | "
                f"{_cell(redact(decision.model or ''))} | "
                f"{decision.latency_ms if decision.latency_ms is not None else '-'} | "
                f"{'yes' if decision.fallback else 'no'} |"
            )

    lines.extend(["", "## Counters", ""])
    lines.extend(
        [
            f"- edits applied: {counters.edits_applied}",
            f"- edits stale: {counters.edits_stale}",
            f"- edits invalid: {counters.edits_invalid}",
            f"- calls per role: {_format_counts(counters.calls_per_role)}",
            f"- heartbeats: {counters.heartbeats}",
            f"- approval latency: {_format_latency(counters.approval_latency_ms)}",
            f"- sandbox duration: {counters.sandbox_duration_ms} ms",
            f"- sandbox timeouts: {counters.sandbox_timeouts}",
            f"- task durations: {_format_latency(counters.task_durations_ms)}",
            f"- host executions: {counters.host_executions}",
            f"- framework-initiated calls: {counters.framework_initiated_calls} (expected 0)",
            f"- downgrades: {counters.downgrades}",
            f"- skill activations: {counters.skills_activated}",
            f"- context writes: {counters.context_writes}",
            f"- memory proposed: {counters.memory_proposed}",
            f"- memory merged: {counters.memory_merged}",
            f"- memory conflicted: {counters.memory_conflicted}",
            f"- memory promoted: {counters.memory_promoted}",
            f"- memory rejected: {counters.memory_rejected}",
            f"- memory stale: {counters.memory_stale}",
        ]
    )

    lines.extend(["", "## Diff", ""])
    if not diff:
        lines.append("(no diff)")
    else:
        lines.extend(["```diff", diff.rstrip(), "```"])
    if truncated:
        lines.append(f"\nThe diff was capped at {max_diff_chars} characters.")
    if diff_stat:
        lines.append(f"\nDiff stat: {diff_stat}")
    return lines


def _summary(
    data: _ReportData,
    *,
    counters: RunCounters,
    head_sha: str | None,
    detail: str | None,
    diff: str,
    diff_stat: str,
    truncated: bool,
    redact: _Redactor,
) -> dict[str, Any]:
    run = data.run
    return {
        "run": {
            "id": run.id,
            "goal": redact(run.goal),
            "status": run.status,
            "workspace_path": run.workspace_path,
            "base_ref": run.base_ref,
            "base_sha": run.base_sha,
            "head_sha": head_sha,
            "branch": run.branch,
            "config_hash": run.config_hash,
            "report_path": run.report_path,
            "created_at": run.created_at,
            "started_at": run.started_at,
            "finished_at": run.finished_at,
            "detail": redact(detail) if detail else None,
        },
        "tasks": [_task_summary(task, redact) for task in data.tasks],
        "memory": [_memory_summary(item, redact) for item in data.memory],
        "reviews": [_review_summary(task, record, redact) for task, record in _review_rows(data.tasks)],
        "council": [_council_summary(task, record, redact) for task, record in _council_rows(data.tasks)],
        "edits": [_edit_summary(edit, redact) for edit in data.edits if edit.op != "context_write"],
        "context_changes": [_edit_summary(edit, redact) for edit in data.edits if edit.op == "context_write"],
        "skill_activations": [_skill_summary(activation, redact) for activation in data.activations],
        "approvals": [_approval_summary(approval, redact) for approval in data.approvals],
        "usage": [_usage_summary(window) for window in data.usage],
        "context_manifests": [_manifest_summary(manifest, redact) for manifest in data.manifests],
        "host_tools": [_host_summary(invocation, redact) for invocation in data.host_tools],
        "decisions": [_decision_summary(decision, redact) for decision in data.decisions],
        "counters": counters.as_dict(),
        "diff": {"text": diff, "stat": diff_stat, "truncated": truncated},
    }


def _memory_summary(item: CodingMemory, redact: _Redactor) -> dict[str, Any]:
    return {
        "id": item.id,
        "scope": redact(item.scope),
        "statement": redact(item.statement),
        "kind": item.kind,
        "status": item.status,
        "confidence": item.confidence,
        "evidence": [_redact_value(entry, redact) for entry in item.evidence],
        "expires_at": item.expires_at,
    }


def _review_rows(tasks: Sequence[CodingTask]) -> list[tuple[CodingTask, Mapping[str, Any]]]:
    rows: list[tuple[CodingTask, Mapping[str, Any]]] = []
    for task in tasks:
        records = task.payload.get("review")
        if not isinstance(records, list):
            continue
        for record in records:
            if isinstance(record, Mapping):
                rows.append((task, record))
    return rows


def _review_summary(
    task: CodingTask,
    record: Mapping[str, Any],
    redact: _Redactor,
) -> dict[str, Any]:
    summary = {
        "task_id": task.id,
        "attempt": record.get("attempt"),
        "model": redact(str(record.get("model", ""))),
        "decision": redact(str(record.get("decision", ""))),
        "rationale": redact(str(record.get("rationale", ""))),
        "retry_count": record.get("retry_count", 0),
    }
    if any(key in record for key in ("risk", "reviewer_agent", "fallback", "risk_source")):
        summary["reviewer_agent"] = (
            redact(str(record.get("reviewer_agent"))) if record.get("reviewer_agent") is not None else None
        )
        summary["risk"] = redact(str(record.get("risk"))) if record.get("risk") is not None else None
        summary["risk_source"] = (
            redact(str(record.get("risk_source"))) if record.get("risk_source") is not None else None
        )
        summary["fallback"] = bool(record.get("fallback", False))
    return summary


def _council_rows(tasks: Sequence[CodingTask]) -> list[tuple[CodingTask, Mapping[str, Any]]]:
    rows: list[tuple[CodingTask, Mapping[str, Any]]] = []
    for task in tasks:
        record = task.payload.get("council")
        if isinstance(record, Mapping):
            rows.append((task, record))
    return rows


def _council_summary(
    task: CodingTask,
    record: Mapping[str, Any],
    redact: _Redactor,
) -> dict[str, Any]:
    def redacted(value: Any) -> Any:
        if isinstance(value, str):
            return redact(value)
        if isinstance(value, Mapping):
            return {str(key): redacted(item) for key, item in value.items()}
        if isinstance(value, list):
            return [redacted(item) for item in value]
        return value

    summary = redacted(dict(record))
    summary["task_id"] = task.id
    return summary


def _task_summary(task: CodingTask, redact: _Redactor) -> dict[str, Any]:
    attempts = task.payload.get("attempts")
    records: list[dict[str, Any]] = []
    if isinstance(attempts, list):
        for attempt in attempts:
            if not isinstance(attempt, Mapping):
                continue
            records.append(
                {
                    "number": attempt.get("number"),
                    "status": attempt.get("status"),
                    "started_at": attempt.get("started_at"),
                    "finished_at": attempt.get("finished_at"),
                    "verifier_verdict": attempt.get("verifier_verdict"),
                    "detail": redact(str(attempt.get("detail"))) if attempt.get("detail") else None,
                }
            )
    return {
        "id": task.id,
        "sequence": task.sequence,
        "goal": redact(task.goal),
        "status": task.status,
        "attempts": task.attempts,
        "verifier_verdict": task.verifier_verdict,
        "acceptance": [redact(item) for item in task.acceptance],
        "target_paths": [redact(item) for item in task.target_paths],
        "attempt_records": records,
    }


def _edit_summary(edit: CodingEdit, redact: _Redactor) -> dict[str, Any]:
    return {
        "id": edit.id,
        "task_id": edit.task_id,
        "path": redact(edit.path),
        "op": edit.op,
        "author": edit.author,
        "before_hash": edit.before_hash,
        "after_hash": edit.after_hash,
        "rationale": redact(edit.rationale) if edit.rationale else None,
        "applied_at": edit.applied_at,
    }


def _skill_summary(activation: CodingSkillActivation, redact: _Redactor) -> dict[str, Any]:
    return {
        "id": activation.id,
        "run_id": activation.run_id,
        "task_id": activation.task_id,
        "skill": redact(activation.skill),
        "source_path": redact(activation.source_path) if activation.source_path else None,
        "body_sha256": activation.body_sha256,
        "outcome": redact(activation.outcome) if activation.outcome else None,
        "skipped_commands": [redact(command) for command in activation.skipped_commands],
        "activated_at": activation.activated_at,
    }


def _approval_summary(approval: CodingApproval, redact: _Redactor) -> dict[str, Any]:
    request = approval.request if isinstance(approval.request, Mapping) else {}
    return {
        "id": approval.id,
        "task_id": approval.task_id,
        "kind": approval.kind,
        "risk": request.get("risk"),
        "summary": redact(str(request.get("summary", ""))),
        "decision": approval.decision,
        "feedback": redact(approval.feedback) if approval.feedback else None,
        "edits": len(approval.edits),
        "remember": approval.remember,
        "created_at": approval.created_at,
        "decided_at": approval.decided_at,
        "latency_ms": _latency_value(approval),
    }


def _usage_summary(window: UsageWindow) -> dict[str, Any]:
    return {
        "window_key": window.window_key,
        "model": window.model,
        "role": window.role,
        "prompt_tokens": window.prompt_tokens,
        "completion_tokens": window.completion_tokens,
        "calls": window.calls,
        "estimated_tokens": window.estimated_tokens,
        "estimated_calls": window.estimated_calls,
    }


def _manifest_summary(manifest: CodingContextManifest, redact: _Redactor) -> dict[str, Any]:
    return {
        "id": manifest.id,
        "task_id": manifest.task_id,
        "created_at": manifest.created_at,
        "included": _redact_value(manifest.included, redact),
        "dropped": _redact_value(manifest.dropped, redact),
        "segment_tokens": dict(manifest.segment_tokens),
    }


def _host_summary(invocation: HostToolInvocation, redact: _Redactor) -> dict[str, Any]:
    return {
        "id": invocation.id,
        "tool": redact(invocation.tool),
        "argv": [redact(argument) for argument in invocation.argv],
        "cwd": redact(invocation.cwd),
        "exit_code": invocation.exit_code,
        "duration_ms": invocation.duration_ms,
        "approver": redact(invocation.approver) if invocation.approver else None,
        "invoked_at": invocation.invoked_at,
    }


def _decision_summary(decision: CodingDecision, redact: _Redactor) -> dict[str, Any]:
    return {
        "id": decision.id,
        "task_id": decision.task_id,
        "point": decision.point,
        "provider": redact(decision.provider),
        "outcome": _clip(redact(decision.outcome), 2_000),
        "model": decision.model,
        "latency_ms": decision.latency_ms,
        "confidence": decision.confidence,
        "fallback": decision.fallback,
        "created_at": decision.created_at,
    }


def _counters(data: _ReportData) -> RunCounters:
    calls = _calls_per_role(data.usage)
    stale, invalid = _edit_failure_counts(data.tasks, data.decisions)
    sandbox_duration, sandbox_timeouts = _sandbox_measurements(data.tasks)
    return RunCounters(
        edits_applied=sum(1 for edit in data.edits if edit.op != "context_write"),
        edits_stale=stale,
        edits_invalid=invalid,
        calls_per_role=calls,
        heartbeats=1 if data.heartbeat is not None else 0,
        approval_latency_ms=_approval_latencies(data.approvals),
        sandbox_duration_ms=sandbox_duration,
        sandbox_timeouts=sandbox_timeouts,
        task_durations_ms=_task_durations(data.tasks),
        host_executions=len(data.host_tools),
        framework_initiated_calls=calls.get("framework", 0),
        downgrades=sum(1 for decision in data.decisions if decision.fallback or decision.point == "quota_downgrade"),
        skills_activated=sum(1 for activation in data.activations if activation.outcome != "refused"),
        context_writes=sum(1 for edit in data.edits if edit.op == "context_write"),
        memory_proposed=sum(1 for item in data.memory if item.status == "proposed"),
        memory_merged=sum(1 for item in data.memory if item.status == "merged")
        + sum(1 for decision in data.decisions if _memory_gate_merge_applied(decision)),
        memory_conflicted=sum(1 for item in data.memory if item.status == "conflicted"),
        memory_promoted=sum(1 for item in data.memory if item.status == "active"),
        memory_rejected=sum(1 for item in data.memory if item.status == "rejected"),
        memory_stale=sum(1 for item in data.memory if item.status == "stale"),
    )


def _calls_per_role(windows: Sequence[UsageWindow]) -> dict[str, int]:
    if not windows:
        return {}
    kinds = sorted({_window_kind(window.window_key) for window in windows})
    chosen = "5h" if "5h" in kinds else kinds[0]
    counts: Counter[str] = Counter()
    for window in windows:
        if _window_kind(window.window_key) == chosen:
            counts[window.role] += window.calls
    return dict(sorted(counts.items()))


def _window_kind(window_key: str) -> str:
    return window_key.split(":", 1)[0]


_EDIT_ERROR_CODES = (
    "stale_anchor",
    "invalid_edit",
    "anchor_not_found",
    "out_of_scope_path",
    "delete_not_allowed",
    "unsupported_file_type",
    "unsupported_encoding",
    "invalid_json",
    "not_an_object",
    "missing_edits",
    "invalid_edits",
    "empty_edits",
    "invalid_anchor",
    "invalid_value",
    "invalid_op",
)
_ATTEMPT_CEILING = re.compile(r"attempt ceiling reached after \d+ attempt\(s\): (.+)", re.DOTALL)
_REPEATED_FAILURE = re.compile(r"failure class '([^']+)' repeated on attempt \d+: (.+)", re.DOTALL)


def _edit_failure_counts(
    tasks: Sequence[CodingTask],
    decisions: Sequence[CodingDecision],
) -> tuple[int, int]:
    stale = 0
    invalid = 0
    classified_tasks: set[str | None] = set()
    for decision in decisions:
        payload = _json_mapping(decision.outcome)
        if payload is None:
            continue
        kind = _edit_failure_kind(decision.point, payload)
        if kind is None:
            continue
        classified_tasks.add(decision.task_id)
        if kind == "stale":
            stale += 1
        else:
            invalid += 1
    # The orchestrator records a decision for every pause and retry, so this
    # fallback only covers a payload from an older/fake store that has no
    # classification for the task.
    for task in tasks:
        if task.id in classified_tasks:
            continue
        attempts = task.payload.get("attempts")
        if not isinstance(attempts, list):
            continue
        for attempt in attempts:
            if not isinstance(attempt, Mapping):
                continue
            kind = _classify_any_detail(str(attempt.get("detail") or ""))
            if kind == "stale":
                stale += 1
            elif kind == "invalid":
                invalid += 1
    return stale, invalid


def _edit_failure_kind(point: str, payload: Mapping[str, Any]) -> str | None:
    detail = str(payload.get("detail") or "")
    if payload.get("failure_class") == "invalid_edit":
        # The failure class is authoritative: every rejected edit, including a
        # parse error such as ``invalid_json`` or ``empty_edits``, is counted as
        # invalid unless the detail names the stale-anchor subtype.
        return "stale" if detail.lstrip().startswith("stale_anchor:") else "invalid"
    if point == "attempts_exhausted":
        match = _ATTEMPT_CEILING.match(detail)
        if match:
            return _classify_edit_detail(match.group(1))
    if point == "failure_repeated":
        match = _REPEATED_FAILURE.match(detail)
        if match and match.group(1) == "invalid_edit":
            return "stale" if match.group(2).lstrip().startswith("stale_anchor:") else "invalid"
    return None


def _classify_any_detail(detail: str) -> str | None:
    kind = _classify_edit_detail(detail)
    if kind is not None:
        return kind
    repeated = _REPEATED_FAILURE.match(detail)
    if repeated and repeated.group(1) == "invalid_edit":
        return _classify_edit_detail(repeated.group(2))
    ceiling = _ATTEMPT_CEILING.match(detail)
    if ceiling:
        return _classify_edit_detail(ceiling.group(1))
    return None


def _classify_edit_detail(detail: str) -> str | None:
    text = detail.lstrip()
    if text.startswith("stale_anchor:"):
        return "stale"
    if any(text.startswith(f"{code}:") for code in _EDIT_ERROR_CODES):
        return "invalid"
    return None


def _sandbox_measurements(tasks: Sequence[CodingTask]) -> tuple[int, int]:
    duration = 0
    timeouts = 0
    for task in tasks:
        runs = task.payload.get("verifier")
        if not isinstance(runs, list):
            continue
        for run in runs:
            if not isinstance(run, Mapping):
                continue
            value = run.get("duration_ms")
            if isinstance(value, int) and not isinstance(value, bool):
                duration += max(0, value)
            if run.get("timed_out") is True:
                timeouts += 1
    return duration, timeouts


def _task_durations(tasks: Sequence[CodingTask]) -> tuple[int, ...]:
    values: list[int] = []
    for task in tasks:
        attempts = task.payload.get("attempts")
        if not isinstance(attempts, list):
            continue
        for attempt in attempts:
            if not isinstance(attempt, Mapping):
                continue
            started = _parse_time(attempt.get("started_at"))
            finished = _parse_time(attempt.get("finished_at"))
            if started is not None and finished is not None and finished >= started:
                values.append(int((finished - started).total_seconds() * 1000))
    return tuple(sorted(values))


def _approval_latencies(approvals: Sequence[CodingApproval]) -> tuple[int, ...]:
    values: list[int] = []
    for approval in approvals:
        created = _parse_time(approval.created_at)
        decided = _parse_time(approval.decided_at)
        if created is not None and decided is not None and decided >= created:
            values.append(int((decided - created).total_seconds() * 1000))
    return tuple(sorted(values))


def _latency_value(approval: CodingApproval) -> int | None:
    created = _parse_time(approval.created_at)
    decided = _parse_time(approval.decided_at)
    if created is None or decided is None or decided < created:
        return None
    return int((decided - created).total_seconds() * 1000)


def _latency_ms(approval: CodingApproval) -> str:
    value = _latency_value(approval)
    return "-" if value is None else f"{value} ms"


def _extract_run_state(data: _ReportData) -> tuple[str, str, str | None, str | None]:
    for task in reversed(data.tasks):
        state = task.payload.get("run")
        if isinstance(state, Mapping):
            return (
                str(state.get("diff") or ""),
                str(state.get("diff_stat") or ""),
                _str_or_none(state.get("head_sha")),
                _str_or_none(state.get("detail")),
            )
    for decision in reversed(data.decisions):
        if decision.point != "run_outcome":
            continue
        payload = _json_mapping(decision.outcome)
        if payload is None:
            continue
        return (
            str(payload.get("diff") or ""),
            str(payload.get("diff_stat") or ""),
            _str_or_none(payload.get("head_sha")),
            _str_or_none(payload.get("detail")),
        )
    return "", "", None, None


def _json_mapping(value: str) -> Mapping[str, Any] | None:
    try:
        data = json.loads(value)
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, Mapping) else None


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _str_or_none(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _cap_diff(text: str, limit: int) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[:limit] + _TRUNCATED_DIFF, True


def _redact_value(value: Any, redact: _Redactor) -> Any:
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, Mapping):
        return {str(key): _redact_value(item, redact) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact_value(item, redact) for item in value]
    return value


def _manifest_items(items: Sequence[Mapping[str, Any]], redact: _Redactor) -> str:
    labels: list[str] = []
    for item in items:
        path = str(item.get("path") or item.get("segment") or "")
        symbol = item.get("qualname") or item.get("symbol")
        reason = item.get("reason")
        label = f"{path}:{symbol}" if symbol else path
        if reason:
            label = f"{label} ({reason})"
        labels.append(redact(label))
    return ", ".join(label for label in labels if label)


def _cell(value: str) -> str:
    return value.replace("|", "\\|").replace("\n", " ")


def _clip(value: str, limit: int) -> str:
    return value if len(value) <= limit else value[:limit] + "..."


def _short(value: str | None) -> str:
    return value[:12] if value else "-"


def _format_counts(counts: Mapping[str, int]) -> str:
    return ", ".join(f"{role}={count}" for role, count in sorted(counts.items())) or "(none)"


def _format_latency(values: Sequence[int]) -> str:
    if not values:
        return "(none)"
    return (
        f"p50={_percentile(values, 0.50)} ms, p95={_percentile(values, 0.95)} ms, max={max(values)} ms, n={len(values)}"
    )


def _percentile(values: Sequence[int], fraction: float) -> int:
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round((len(ordered) - 1) * fraction)))
    return ordered[index]


def _now(clock: Callable[[], datetime]) -> str:
    value = clock()
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat()


def _chmod(path: Path, mode: int) -> None:
    try:
        path.chmod(mode)
    except OSError:
        pass


def _memory_gate_merge_applied(decision: CodingDecision) -> bool:
    if decision.point != "memory_gate":
        return False
    try:
        payload = json.loads(decision.outcome)
    except (TypeError, ValueError):
        return False
    return isinstance(payload, Mapping) and payload.get("action") == "merge" and not bool(payload.get("requires_human"))
