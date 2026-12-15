"""The run counters: edit outcomes, calls, latency, sandbox and host activity."""

from __future__ import annotations

import json
from typing import Any

import pytest

from orchid_coding.report import ReportBuilder
from orchid_coding.store.base import (
    CodingApproval,
    CodingDecision,
    CodingEdit,
    CodingMemory,
    CodingSkillActivation,
    HostToolInvocation,
    UsageWindow,
)
from tests.test_report import (
    HEAD_SHA,
    LATER,
    NOW,
    RUN_ID,
    TASK_ID,
    FakeStore,
    make_run,
    make_task,
)


def _usage(kind: str, role: str, calls: int) -> UsageWindow:
    return UsageWindow(
        window_key=f"{kind}:2026-12-10",
        model="model-a",
        role=role,
        prompt_tokens=100 * calls,
        completion_tokens=50 * calls,
        calls=calls,
        estimated_tokens=0,
        estimated_calls=0,
    )


def _decision(
    decision_id: str,
    *,
    point: str = "verify_retry",
    outcome: str = "{}",
    fallback: bool = False,
) -> CodingDecision:
    return CodingDecision(
        id=decision_id,
        run_id=RUN_ID,
        task_id=TASK_ID,
        point=point,
        provider="(rule)",
        outcome=outcome,
        created_at=NOW,
        fallback=fallback,
    )


def make_observable_store() -> FakeStore:
    task = make_task(
        payload={
            "attempts": [
                {
                    "number": 1,
                    "status": "failed",
                    "started_at": NOW,
                    "finished_at": "2026-12-10T10:00:30+00:00",
                },
                {
                    "number": 2,
                    "status": "committed",
                    "started_at": "2026-12-10T10:00:30+00:00",
                    "finished_at": "2026-12-10T10:01:00+00:00",
                },
            ],
            "verifier": [
                {"command": "pytest", "duration_ms": 1200, "timed_out": False},
                {"command": "ruff", "duration_ms": 300, "timed_out": True},
                {"command": "ignored", "duration_ms": "not-a-number", "timed_out": False},
            ],
            "run": {"diff": "", "diff_stat": "", "head_sha": HEAD_SHA},
        }
    )
    return FakeStore(
        run=make_run(),
        tasks=(task,),
        edits=(
            CodingEdit(
                id="edit-1",
                run_id=RUN_ID,
                task_id=TASK_ID,
                path="src/app.py",
                anchor={"file": "src/app.py", "symbol": "main"},
                op="replace",
                author="agent",
                applied_at=NOW,
            ),
            CodingEdit(
                id="edit-2",
                run_id=RUN_ID,
                task_id=TASK_ID,
                path="src/app.py",
                anchor={"file": "src/app.py", "symbol": "main"},
                op="replace",
                author="human",
                applied_at=LATER,
            ),
        ),
        approvals=(
            CodingApproval(
                id="approval-1",
                run_id=RUN_ID,
                kind="command",
                request={},
                created_at=NOW,
                decided_at="2026-12-10T10:00:01+00:00",
                decision="approve",
            ),
            CodingApproval(
                id="approval-2",
                run_id=RUN_ID,
                kind="edit",
                request={},
                created_at=NOW,
                decided_at="2026-12-10T10:00:03+00:00",
                decision="edit",
            ),
            CodingApproval(id="approval-3", run_id=RUN_ID, kind="command", request={}, created_at=NOW),
        ),
        usage=(
            _usage("5h", "implementer", 4),
            _usage("5h", "verifier", 2),
            _usage("week", "implementer", 4),
            _usage("week", "verifier", 2),
            _usage("month", "implementer", 4),
            _usage("month", "verifier", 2),
        ),
        host_tools=(
            HostToolInvocation(
                id="host-1",
                run_id=RUN_ID,
                tool="git",
                argv=("git", "status"),
                cwd="/repo",
                invoked_at=NOW,
                exit_code=0,
                duration_ms=100,
            ),
            HostToolInvocation(
                id="host-2",
                run_id=RUN_ID,
                tool="pytest",
                argv=("pytest", "-q"),
                cwd="/repo",
                invoked_at=NOW,
                exit_code=1,
                duration_ms=200,
            ),
        ),
        decisions=(
            _decision(
                "decision-1",
                outcome=json.dumps({"failure_class": "invalid_edit", "detail": "stale_anchor: moved"}),
            ),
            _decision(
                "decision-2",
                outcome=json.dumps({"failure_class": "invalid_edit", "detail": "invalid_edit: syntax"}),
            ),
            _decision(
                "decision-3",
                outcome=json.dumps({"failure_class": "model_error", "detail": "transport"}),
            ),
            _decision("decision-4", point="quota_downgrade", outcome="model-a->model-b", fallback=True),
        ),
        heartbeat=None,
    )


@pytest.mark.asyncio
async def test_the_counters_answer_the_observability_questions() -> None:
    from orchid_coding.store.base import CodingHeartbeat

    store = make_observable_store()
    store.heartbeat = CodingHeartbeat(run_id=RUN_ID, beat_at=LATER, host="host", pid=7)

    report = await ReportBuilder().build(store, RUN_ID)
    counters = report.counters

    assert counters.edits_applied == 2
    assert counters.edits_stale == 1
    assert counters.edits_invalid == 1
    assert counters.calls_per_role == {"implementer": 4, "verifier": 2}
    assert counters.heartbeats == 1
    assert counters.approval_latency_ms == (1000, 3000)
    assert counters.sandbox_duration_ms == 1500
    assert counters.sandbox_timeouts == 1
    assert counters.task_durations_ms == (30_000, 30_000)
    assert counters.host_executions == 2
    assert counters.framework_initiated_calls == 0
    assert counters.downgrades == 1

    assert "edits applied: 2" in report.markdown
    assert "edits stale: 1" in report.markdown
    assert "edits invalid: 1" in report.markdown
    assert "implementer=4, verifier=2" in report.markdown
    assert "framework-initiated calls: 0 (expected 0)" in report.markdown
    assert "sandbox duration: 1500 ms" in report.markdown
    assert "sandbox timeouts: 1" in report.markdown
    assert "host executions: 2" in report.markdown
    assert "downgrades: 1" in report.markdown


@pytest.mark.asyncio
async def test_an_empty_run_reports_zero_counters() -> None:
    report = await ReportBuilder().build(FakeStore(run=make_run()), RUN_ID)

    assert report.counters.edits_applied == 0
    assert report.counters.edits_stale == 0
    assert report.counters.edits_invalid == 0
    assert report.counters.calls_per_role == {}
    assert report.counters.heartbeats == 0
    assert report.counters.approval_latency_ms == ()
    assert report.counters.sandbox_duration_ms == 0
    assert report.counters.host_executions == 0
    assert report.counters.framework_initiated_calls == 0
    assert report.counters.downgrades == 0


@pytest.mark.asyncio
async def test_a_framework_role_is_visible_as_a_non_zero_gauge() -> None:
    store = FakeStore(
        run=make_run(),
        usage=(
            _usage("5h", "implementer", 1),
            _usage("5h", "framework", 3),
        ),
    )

    report = await ReportBuilder().build(store, RUN_ID)

    assert report.counters.framework_initiated_calls == 3
    assert "framework-initiated calls: 3 (expected 0)" in report.markdown


@pytest.mark.asyncio
async def test_the_call_count_is_read_from_one_horizon() -> None:
    store = FakeStore(
        run=make_run(),
        usage=(
            _usage("5h", "implementer", 2),
            _usage("week", "implementer", 20),
            _usage("month", "implementer", 200),
        ),
    )

    report = await ReportBuilder().build(store, RUN_ID)

    assert report.counters.calls_per_role == {"implementer": 2}


@pytest.mark.asyncio
async def test_a_malformed_usage_duration_does_not_break_the_report() -> None:
    store = make_observable_store()
    task = store.tasks[0]
    payload: dict[str, Any] = dict(task.payload)
    payload["verifier"] = [{"command": "x", "duration_ms": None, "timed_out": "yes"}]
    store.tasks = (make_task(payload=payload),)

    report = await ReportBuilder().build(store, RUN_ID)

    assert report.counters.sandbox_duration_ms == 0
    assert report.counters.sandbox_timeouts == 0


@pytest.mark.asyncio
async def test_terminal_failure_shapes_are_counted_without_double_counting() -> None:
    task = make_task(
        payload={
            "failure_class": "failure_repeated",
            "attempts": [
                {"number": 1, "status": "paused", "detail": "stale_anchor: moved"},
                {
                    "number": 2,
                    "status": "paused",
                    "detail": "failure class 'invalid_edit' repeated on attempt 2: stale_anchor: moved",
                },
            ],
            "verifier": [],
        }
    )
    store = FakeStore(
        run=make_run(),
        tasks=(task,),
        decisions=(
            _decision(
                "decision-1",
                outcome=json.dumps({"failure_class": "invalid_edit", "detail": "stale_anchor: moved"}),
            ),
            _decision(
                "decision-2",
                point="failure_repeated",
                outcome=json.dumps(
                    {
                        "attempts": 2,
                        "detail": "failure class 'invalid_edit' repeated on attempt 2: stale_anchor: moved",
                    }
                ),
            ),
        ),
    )

    report = await ReportBuilder().build(store, RUN_ID)

    assert report.counters.edits_stale == 2
    assert report.counters.edits_invalid == 0


@pytest.mark.asyncio
async def test_attempts_exhausted_counts_the_first_invalid_edit() -> None:
    store = FakeStore(
        run=make_run(),
        decisions=(
            _decision(
                "decision-1",
                point="attempts_exhausted",
                outcome=json.dumps(
                    {
                        "attempts": 1,
                        "detail": "attempt ceiling reached after 1 attempt(s): invalid_edit: syntax",
                    }
                ),
            ),
        ),
    )

    report = await ReportBuilder().build(store, RUN_ID)

    assert report.counters.edits_invalid == 1
    assert report.counters.edits_stale == 0


@pytest.mark.asyncio
async def test_a_non_edit_terminal_failure_is_not_counted_as_an_edit() -> None:
    store = FakeStore(
        run=make_run(),
        decisions=(
            _decision(
                "decision-1",
                point="attempts_exhausted",
                outcome=json.dumps(
                    {
                        "attempts": 1,
                        "detail": "attempt ceiling reached after 1 attempt(s): acceptance command 'pytest' exited with 1",
                    }
                ),
            ),
        ),
    )

    report = await ReportBuilder().build(store, RUN_ID)

    assert report.counters.edits_invalid == 0
    assert report.counters.edits_stale == 0


@pytest.mark.asyncio
async def test_a_task_only_failure_payload_is_a_fallback() -> None:
    task = make_task(
        payload={
            "failure_class": "failure_repeated",
            "attempts": [{"number": 1, "status": "paused", "detail": "stale_anchor: moved"}],
            "verifier": [],
        }
    )

    report = await ReportBuilder().build(FakeStore(run=make_run(), tasks=(task,)), RUN_ID)

    assert report.counters.edits_stale == 1
    assert report.counters.edits_invalid == 0


@pytest.mark.parametrize(
    "code",
    [
        "invalid_json",
        "not_an_object",
        "missing_edits",
        "invalid_edits",
        "empty_edits",
        "invalid_anchor",
        "invalid_value",
        "invalid_op",
        "unsupported_file_type",
        "unsupported_encoding",
    ],
)
@pytest.mark.asyncio
async def test_a_parsed_edit_error_is_counted_as_invalid(code: str) -> None:
    store = FakeStore(
        run=make_run(),
        decisions=(
            _decision(
                "decision-1",
                outcome=json.dumps({"failure_class": "invalid_edit", "detail": f"{code}: detail"}),
            ),
        ),
    )

    report = await ReportBuilder().build(store, RUN_ID)

    assert report.counters.edits_invalid == 1
    assert report.counters.edits_stale == 0


@pytest.mark.asyncio
async def test_terminal_parse_errors_are_counted_once_each() -> None:
    store = FakeStore(
        run=make_run(),
        decisions=(
            _decision(
                "decision-1",
                outcome=json.dumps({"failure_class": "invalid_edit", "detail": "invalid_json: no object"}),
            ),
            _decision(
                "decision-2",
                point="failure_repeated",
                outcome=json.dumps(
                    {
                        "attempts": 2,
                        "detail": "failure class 'invalid_edit' repeated on attempt 2: invalid_json: no object",
                    }
                ),
            ),
            _decision(
                "decision-3",
                point="attempts_exhausted",
                outcome=json.dumps(
                    {
                        "attempts": 1,
                        "detail": "attempt ceiling reached after 1 attempt(s): empty_edits: no edits",
                    }
                ),
            ),
        ),
    )

    report = await ReportBuilder().build(store, RUN_ID)

    assert report.counters.edits_invalid == 3
    assert report.counters.edits_stale == 0


@pytest.mark.asyncio
async def test_a_terminal_unsupported_file_type_is_counted_as_invalid() -> None:
    store = FakeStore(
        run=make_run(),
        decisions=(
            _decision(
                "decision-1",
                point="attempts_exhausted",
                outcome=json.dumps(
                    {
                        "attempts": 1,
                        "detail": "attempt ceiling reached after 1 attempt(s): unsupported_file_type: binary",
                    }
                ),
            ),
        ),
    )

    report = await ReportBuilder().build(store, RUN_ID)

    assert report.counters.edits_invalid == 1
    assert report.counters.edits_stale == 0


@pytest.mark.asyncio
async def test_v1_feature_counters_are_visible_in_the_report() -> None:
    store = FakeStore(
        run=make_run(),
        tasks=(make_task(),),
        edits=(
            CodingEdit(
                id="context-1",
                run_id=RUN_ID,
                task_id=TASK_ID,
                path="AGENTS.md",
                anchor={"managed_block": True},
                op="context_write",
                author="agent",
                applied_at=NOW,
            ),
        ),
        activations=(
            CodingSkillActivation(
                id="activation-1",
                run_id=RUN_ID,
                task_id=TASK_ID,
                skill="build",
                source_path="skills/build/SKILL.md",
                outcome="activated",
                activated_at=NOW,
            ),
            CodingSkillActivation(
                id="activation-2",
                run_id=RUN_ID,
                task_id=TASK_ID,
                skill="denied",
                outcome="refused",
                activated_at=NOW,
            ),
        ),
        memory=(
            CodingMemory(id="memory-1", scope="tenant", statement="active", created_at=NOW, status="active"),
            CodingMemory(id="memory-2", scope="tenant", statement="proposed", created_at=NOW, status="proposed"),
            CodingMemory(id="memory-3", scope="tenant", statement="stale", created_at=NOW, status="stale"),
        ),
    )

    report = await ReportBuilder().build(store, RUN_ID)
    counters = report.counters
    summary = json.loads(report.to_json())["counters"]

    assert counters.skills_activated == 1
    assert counters.context_writes == 1
    assert counters.memory_proposed == 1
    assert counters.memory_promoted == 1
    assert counters.memory_stale == 1
    assert counters.memory_merged == 0
    assert counters.memory_conflicted == 0
    assert counters.memory_rejected == 0
    assert summary["skills_activated"] == 1
    assert summary["context_writes"] == 1
    assert summary["memory_proposed"] == 1
    assert summary["memory_promoted"] == 1
    assert summary["memory_stale"] == 1
    assert "skill activations: 1" in report.markdown
    assert "context writes: 1" in report.markdown
    assert "memory proposed: 1" in report.markdown
    assert "memory promoted: 1" in report.markdown
    assert "memory stale: 1" in report.markdown
