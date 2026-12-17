"""The audit report: completeness, redaction, diff cap and the JSON summary."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from orchid_coding.report import (
    INTEGRITY_BEGIN,
    INTEGRITY_END,
    ReportBuilder,
    ReportError,
    ReportIntegrityVerifier,
    extract_integrity,
)
from orchid_coding.store.base import (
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
    UsageWindow,
)

RUN_ID = "run-1"
TASK_ID = f"{RUN_ID}-task-001"
NOW = "2026-12-10T10:00:00+00:00"
LATER = "2026-12-10T10:02:00+00:00"
BASE_SHA = "a" * 40
HEAD_SHA = "b" * 40
DIFF = (
    "diff --git a/src/parser.py b/src/parser.py\n"
    "--- a/src/parser.py\n"
    "+++ b/src/parser.py\n"
    "@@ -1 +1 @@\n"
    "-old = 1\n"
    "+new = 2\n"
)


class FakeStore:
    """Only the reads the report needs; the write records the run update."""

    def __init__(
        self,
        *,
        run: CodingRun | None = None,
        tasks: tuple[CodingTask, ...] = (),
        edits: tuple[CodingEdit, ...] = (),
        approvals: tuple[CodingApproval, ...] = (),
        usage: tuple[UsageWindow, ...] = (),
        manifests: tuple[CodingContextManifest, ...] = (),
        host_tools: tuple[HostToolInvocation, ...] = (),
        decisions: tuple[CodingDecision, ...] = (),
        activations: tuple[CodingSkillActivation, ...] = (),
        memory: tuple[CodingMemory, ...] = (),
        heartbeat: CodingHeartbeat | None = None,
    ) -> None:
        self.run = run
        self.tasks = tasks
        self.edits = edits
        self.approvals = approvals
        self.usage = usage
        self.manifests = manifests
        self.host_tools = host_tools
        self.decisions = decisions
        self.activations = activations
        self.memory = memory
        self.heartbeat = heartbeat
        self.updates: list[tuple[str, str, dict[str, Any]]] = []

    async def get_run(self, run_id: str) -> CodingRun | None:
        return self.run if self.run is not None and self.run.id == run_id else None

    async def list_tasks(self, run_id: str) -> list[CodingTask]:
        return [task for task in self.tasks if task.run_id == run_id]

    async def list_edits(self, run_id: str) -> list[CodingEdit]:
        return [edit for edit in self.edits if edit.run_id == run_id]

    async def list_approvals(self, run_id: str) -> list[CodingApproval]:
        return [approval for approval in self.approvals if approval.run_id == run_id]

    async def usage_windows(self, *, run_id: str | None = None) -> list[UsageWindow]:
        return list(self.usage)

    async def list_context_manifests(self, run_id: str) -> list[CodingContextManifest]:
        return [manifest for manifest in self.manifests if manifest.run_id == run_id]

    async def list_host_tool_invocations(self, run_id: str) -> list[HostToolInvocation]:
        return [invocation for invocation in self.host_tools if invocation.run_id == run_id]

    async def list_decisions(self, run_id: str) -> list[CodingDecision]:
        return [decision for decision in self.decisions if decision.run_id == run_id]

    async def list_skill_activations(self, run_id: str) -> list[CodingSkillActivation]:
        return [activation for activation in self.activations if activation.run_id == run_id]

    async def list_memory(self, *, scope: str | None = None, status: str | None = None) -> list[CodingMemory]:
        return [
            item
            for item in self.memory
            if (scope is None or item.scope == scope) and (status is None or item.status == status)
        ]

    async def latest_heartbeat(self, run_id: str) -> CodingHeartbeat | None:
        return self.heartbeat if self.heartbeat is not None and self.heartbeat.run_id == run_id else None

    async def update_run(self, run_id: str, *, at: str, **changes: Any) -> CodingRun:
        self.updates.append((run_id, at, changes))
        assert self.run is not None
        self.run = replace(self.run, updated_at=at, **changes)
        return self.run


def make_run(**overrides: Any) -> CodingRun:
    values: dict[str, Any] = {
        "id": RUN_ID,
        "goal": "Fix the parser",
        "status": "completed",
        "workspace_path": "/worktrees/run-1",
        "created_at": NOW,
        "updated_at": LATER,
        "base_ref": "main",
        "base_sha": BASE_SHA,
        "head_sha": HEAD_SHA,
        "branch": "orchid-coding/run-1",
        "config_hash": "c" * 64,
        "started_at": NOW,
        "finished_at": LATER,
    }
    values.update(overrides)
    return CodingRun(**values)


def make_task(**overrides: Any) -> CodingTask:
    values: dict[str, Any] = {
        "id": TASK_ID,
        "run_id": RUN_ID,
        "sequence": 1,
        "goal": "Update the parser",
        "status": "committed",
        "created_at": NOW,
        "updated_at": LATER,
        "acceptance": ("pytest -q",),
        "target_paths": ("src/parser.py",),
        "attempts": 2,
        "verifier_verdict": "pass",
        "payload": {
            "attempts": [
                {
                    "number": 1,
                    "status": "failed",
                    "started_at": NOW,
                    "finished_at": "2026-12-10T10:00:30+00:00",
                    "verifier_verdict": "fail",
                    "detail": "assertion failed",
                },
                {
                    "number": 2,
                    "status": "committed",
                    "started_at": "2026-12-10T10:00:30+00:00",
                    "finished_at": "2026-12-10T10:01:00+00:00",
                    "verifier_verdict": "pass",
                    "detail": None,
                },
            ],
            "verifier": [{"command": "pytest -q", "duration_ms": 1200, "timed_out": False}],
            "run": {"diff": DIFF, "diff_stat": "1 file changed, +1 -1", "head_sha": HEAD_SHA, "detail": "done"},
        },
    }
    values.update(overrides)
    return CodingTask(**values)


def make_store(**overrides: Any) -> FakeStore:
    values: dict[str, Any] = {
        "run": make_run(),
        "tasks": (make_task(),),
        "edits": (
            CodingEdit(
                id="edit-1",
                run_id=RUN_ID,
                task_id=TASK_ID,
                path="src/parser.py",
                anchor={"file": "src/parser.py", "symbol": "parse"},
                op="replace",
                author="agent",
                applied_at=NOW,
                before_hash="1" * 64,
                after_hash="2" * 64,
                rationale="fix the parse",
            ),
            CodingEdit(
                id="edit-2",
                run_id=RUN_ID,
                task_id=TASK_ID,
                path="src/parser.py",
                anchor={"file": "src/parser.py", "symbol": "parse"},
                op="replace",
                author="human",
                applied_at=LATER,
                before_hash="2" * 64,
                after_hash="3" * 64,
                rationale="operator correction",
            ),
        ),
        "approvals": (
            CodingApproval(
                id="approval-1",
                run_id=RUN_ID,
                task_id=TASK_ID,
                kind="command",
                request={"summary": "run pytest", "risk": "high", "diff": "", "edits": []},
                created_at=NOW,
                decided_at="2026-12-10T10:00:02+00:00",
                decision="approve",
                feedback="looks good",
                remember=True,
            ),
        ),
        "usage": (
            UsageWindow(
                window_key="5h:2026-12-10",
                model="gpt-large",
                role="implementer",
                prompt_tokens=100,
                completion_tokens=50,
                calls=3,
                estimated_tokens=0,
                estimated_calls=0,
            ),
        ),
        "manifests": (
            CodingContextManifest(
                id="manifest-1",
                run_id=RUN_ID,
                task_id=TASK_ID,
                created_at=NOW,
                included=({"path": "src/parser.py", "symbol": "parse"},),
                dropped=(),
                segment_tokens={"instructions": 10, "task": 20, "symbols": 30},
            ),
        ),
        "host_tools": (
            HostToolInvocation(
                id="host-1",
                run_id=RUN_ID,
                tool="pytest",
                argv=("pytest", "-q"),
                cwd="/worktrees/run-1",
                invoked_at=NOW,
                exit_code=0,
                duration_ms=500,
                approver="operator",
            ),
        ),
        "decisions": (
            CodingDecision(
                id="decision-1",
                run_id=RUN_ID,
                task_id=TASK_ID,
                point="quota_downgrade",
                provider="(ledger)",
                outcome="gpt-large->gpt-mini",
                created_at=NOW,
                model="gpt-mini",
                latency_ms=0,
                fallback=True,
            ),
        ),
        "heartbeat": CodingHeartbeat(run_id=RUN_ID, beat_at=LATER, host="host", pid=42),
    }
    values.update(overrides)
    return FakeStore(**values)


def fixed_clock() -> datetime:
    return datetime(2026, 12, 10, 12, 0, tzinfo=UTC)


@pytest.mark.asyncio
async def test_the_report_carries_the_audit_answers() -> None:
    report = await ReportBuilder(clock=fixed_clock).build(make_store(), RUN_ID)

    assert f"# Coding run {RUN_ID}" in report.markdown
    assert BASE_SHA in report.markdown
    assert HEAD_SHA in report.markdown
    assert "Update the parser" in report.markdown
    assert "attempt 2: committed" in report.markdown
    assert "verdict=pass" in report.markdown
    assert "| human |" in report.markdown
    assert "2026-12-10T10:00:00+00:00" in report.markdown
    assert "2000 ms" in report.markdown
    assert "gpt-large" in report.markdown
    assert "gpt-large->gpt-mini" in report.markdown
    assert TASK_ID in report.markdown
    assert "included [src/parser.py:parse]; dropped []" in report.markdown
    assert "1 file changed, +1 -1" in report.markdown
    assert INTEGRITY_BEGIN in report.markdown and INTEGRITY_END in report.markdown
    assert report.summary["integrity"] == report.integrity
    assert report.integrity["version"] == "orchid-coding-report-v1"
    assert report.integrity["signed"] is False
    assert extract_integrity(report.markdown) == report.integrity
    assert ReportIntegrityVerifier().verify_markdown(report.markdown).valid is True


@pytest.mark.asyncio
async def test_memory_status_and_counter_are_visible() -> None:
    store = make_store(
        memory=(
            CodingMemory(
                id="memory-1",
                scope="tenant",
                statement="Use make -C workspace-py.",
                created_at=NOW,
                status="active",
                expires_at="2027-03-14T10:00:00+00:00",
            ),
        )
    )

    report = await ReportBuilder(clock=fixed_clock).build(store, RUN_ID)

    assert "## Memory" in report.markdown
    assert "Use make -C workspace-py." in report.markdown
    assert report.summary["memory"][0]["status"] == "active"
    assert report.counters.memory_promoted == 1


@pytest.mark.asyncio
async def test_memory_lifecycle_counters_cover_every_status() -> None:
    statuses = ("proposed", "merged", "conflicted", "active", "rejected", "stale")
    store = make_store(
        memory=tuple(
            CodingMemory(
                id=f"memory-{status}",
                scope="tenant",
                statement=f"{status} statement",
                created_at=NOW,
                status=status,
            )
            for status in statuses
        )
    )

    report = await ReportBuilder(clock=fixed_clock).build(store, RUN_ID)

    assert report.counters.memory_proposed == 1
    assert report.counters.memory_merged == 1
    assert report.counters.memory_conflicted == 1
    assert report.counters.memory_promoted == 1
    assert report.counters.memory_rejected == 1
    assert report.counters.memory_stale == 1
    assert "memory proposed: 1" in report.markdown


@pytest.mark.asyncio
async def test_the_json_summary_is_machine_readable() -> None:
    report = await ReportBuilder(clock=fixed_clock).build(make_store(), RUN_ID)
    summary = json.loads(report.to_json())

    assert summary["run"]["id"] == RUN_ID
    assert summary["run"]["base_sha"] == BASE_SHA
    assert summary["run"]["head_sha"] == HEAD_SHA
    assert summary["tasks"][0]["attempt_records"][0]["detail"] == "assertion failed"
    assert summary["edits"][1]["author"] == "human"
    assert summary["approvals"][0]["latency_ms"] == 2000
    assert summary["usage"][0]["calls"] == 3
    assert summary["context_manifests"][0]["segment_tokens"]["symbols"] == 30
    assert summary["host_tools"][0]["argv"] == ["pytest", "-q"]
    assert summary["decisions"][0]["fallback"] is True
    assert summary["counters"]["edits"]["applied"] == 2
    assert summary["diff"]["truncated"] is False
    assert summary["integrity"]["version"] == "orchid-coding-report-v1"
    assert summary["integrity"]["run_id"] == RUN_ID
    assert summary["integrity"]["signed"] is False
    assert len(summary["integrity"]["content_sha256"]) == 64
    assert ReportIntegrityVerifier().verify_summary(summary, markdown=report.markdown).valid is True


@pytest.mark.asyncio
async def test_secret_material_is_redacted_and_counted() -> None:
    secret = "sk-" + "a" * 24
    token = "ghp_" + "b" * 24
    store = make_store(
        run=make_run(goal=f"rotate {secret}"),
        tasks=(
            make_task(
                payload={
                    "run": {"diff": f"+TOKEN={token}\n", "diff_stat": "", "head_sha": HEAD_SHA},
                    "attempts": [],
                }
            ),
        ),
    )

    report = await ReportBuilder(clock=fixed_clock).build(store, RUN_ID)

    assert secret not in report.markdown
    assert token not in report.markdown
    assert secret not in report.to_json()
    assert token not in report.to_json()
    assert report.redactions >= 2
    assert "redaction operation(s)" in report.markdown
    assert report.summary["redactions"] == report.redactions
    assert secret not in json.dumps(dict(report.integrity))
    # Integrity is computed over the redacted canonical body/summary.
    assert ReportIntegrityVerifier().verify_markdown(report.markdown).valid is True
    assert ReportIntegrityVerifier().verify_summary(report.summary, markdown=report.markdown).valid is True


@pytest.mark.asyncio
async def test_the_diff_is_capped_and_the_cap_is_visible() -> None:
    store = make_store(
        tasks=(
            make_task(
                payload={
                    "run": {"diff": "x" * 500, "diff_stat": "", "head_sha": HEAD_SHA},
                    "attempts": [],
                }
            ),
        )
    )

    report = await ReportBuilder(clock=fixed_clock, max_diff_chars=50).build(store, RUN_ID)

    assert report.diff_truncated is True
    assert "diff truncated" in report.markdown
    assert report.summary["diff"]["truncated"] is True
    assert len(report.summary["diff"]["text"]) <= 50 + len("\n... [diff truncated] ...\n")


@pytest.mark.asyncio
async def test_write_creates_the_file_and_records_the_path(tmp_path: Path) -> None:
    store = make_store()
    builder = ReportBuilder(clock=fixed_clock)
    expected = await builder.build(store, RUN_ID)

    path = await builder.write(store, RUN_ID, directory=tmp_path / "reports")

    assert path == tmp_path / "reports" / f"{RUN_ID}.md"
    assert path.read_text(encoding="utf-8") == expected.markdown
    assert store.updates == [(RUN_ID, expected.generated_at, {"report_path": str(path)})]
    assert not (tmp_path / "reports" / f"{RUN_ID}.sig.json").exists()
    assert ReportIntegrityVerifier().verify_file(path).valid is True


@pytest.mark.asyncio
async def test_a_missing_run_is_a_typed_error() -> None:
    with pytest.raises(ReportError) as caught:
        await ReportBuilder(clock=fixed_clock).build(make_store(), "missing")

    assert caught.value.code == "run_not_found"


@pytest.mark.asyncio
async def test_an_empty_run_renders_without_failing() -> None:
    store = FakeStore(run=make_run())

    report = await ReportBuilder(clock=fixed_clock).build(store, RUN_ID)

    assert "(no tasks recorded)" in report.markdown
    assert "(no edits recorded)" in report.markdown
    assert "(no approvals recorded)" in report.markdown
    assert "(no model usage recorded)" in report.markdown
    assert report.counters.edits_applied == 0
    assert report.counters.framework_initiated_calls == 0


@pytest.mark.asyncio
async def test_the_same_inputs_render_the_same_markdown() -> None:
    builder = ReportBuilder(clock=fixed_clock)
    first = await builder.build(make_store(), RUN_ID)
    second = await builder.build(make_store(), RUN_ID)

    assert first.markdown == second.markdown
    assert first.to_json() == second.to_json()
    assert first.integrity == second.integrity
    assert first.integrity["content_sha256"] == second.integrity["content_sha256"]


@pytest.mark.asyncio
async def test_report_renders_council_summary_and_redacts_rationale() -> None:
    base = make_task()
    council = {
        "enabled": True,
        "selected": True,
        "outcome": "selected",
        "invocation": {"value": True, "source": "rule", "rule": "always", "fallback": False},
        "proposers": [
            {"index": 0, "agent": "council_a", "model": "council-a", "usage": {"total_tokens": 10}},
            {"index": 1, "agent": "council_b", "model": "council-b", "usage": {"total_tokens": 12}},
        ],
        "judge": {
            "agent": "council_judge",
            "model": "council-judge",
            "label": "proposal_1",
            "confidence": 0.9,
            "rationale": "approved api_key=sk-secret1234567890abcdef",
            "usage": {"total_tokens": 5},
        },
        "usage": {"calls": 3, "prompt_tokens": 20, "completion_tokens": 7, "total_tokens": 27},
        "fallbacks": 0,
        "failures": [],
    }
    task = replace(base, payload={**base.payload, "council": council})
    store = make_store(tasks=(task,))

    report = await ReportBuilder(clock=fixed_clock).build(store, RUN_ID)

    assert "## Council" in report.markdown
    assert "council-a" in report.markdown
    assert "council-b" in report.markdown
    assert "proposal_1" in report.markdown
    assert "calls=3, tokens=27" in report.markdown
    assert "sk-secret" not in report.markdown
    assert report.summary["council"][0]["task_id"] == TASK_ID
    assert report.summary["council"][0]["outcome"] == "selected"
    assert report.summary["council"][0]["judge"]["label"] == "proposal_1"
    assert "sk-secret" not in json.dumps(report.summary)
    assert report.summary["council"][0]["usage"]["calls"] == 3


@pytest.mark.asyncio
async def test_report_renders_reviewer_pool_risk_fields_and_redacts() -> None:
    base = make_task()
    review = {
        "attempt": 1,
        "model": "reviewer-high-model",
        "reviewer_agent": "reviewer_high",
        "risk": "high",
        "risk_source": "model",
        "fallback": True,
        "decision": "approve",
        "rationale": "approved api_key=sk-secret1234567890abcdef",
        "retry_count": 0,
    }
    task = replace(base, payload={**base.payload, "review": [review]})
    store = make_store(tasks=(task,))

    report = await ReportBuilder(clock=fixed_clock).build(store, RUN_ID)

    assert "## Reviews" in report.markdown
    assert "reviewer_high" in report.markdown
    assert "reviewer-high-model" in report.markdown
    assert "| high |" in report.markdown
    assert "| model |" in report.markdown
    assert "| yes |" in report.markdown
    assert "sk-secret" not in report.markdown
    summary_review = report.summary["reviews"][0]
    assert summary_review["reviewer_agent"] == "reviewer_high"
    assert summary_review["risk"] == "high"
    assert summary_review["risk_source"] == "model"
    assert summary_review["fallback"] is True
    assert "sk-secret" not in json.dumps(report.summary)
