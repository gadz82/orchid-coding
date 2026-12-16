"""Validate the checked-in live-model benchmark evidence and publication summary."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from tests.benchmark.harness import (
    TASKS,
    AttemptReport,
    BenchmarkReport,
    TaskReport,
    evaluate_gate,
    render_summary,
)

EVIDENCE_DIR = Path(__file__).resolve().parent / "evidence"
MODEL = "ollama_chat/qwen2.5-coder:7b"
BASENAME = "2026-12-16-qwen2.5-coder-7b"


def _report_from_payload(payload: dict[str, Any]) -> BenchmarkReport:
    tasks = tuple(
        TaskReport(
            id=task["id"],
            fixture=task["fixture"],
            target_file=task["target_file"],
            passed=task["passed"],
            first_attempt=task["first_attempt"],
            within_three=task["within_three"],
            attempts=tuple(
                AttemptReport(
                    number=attempt["number"],
                    applied=attempt["applied"],
                    duration_ms=attempt["duration_ms"],
                    resolved_by=attempt["resolved_by"],
                    applied_sha=attempt["applied_sha"],
                    error_code=attempt["error_code"],
                    error_detail=attempt["error_detail"],
                    exit_code=attempt["exit_code"],
                    timed_out=attempt["timed_out"],
                    output=attempt["output"],
                )
                for attempt in task["attempts"]
            ),
            duration_ms=task["duration_ms"],
            resolved_by=task["resolved_by"],
            escaped_edits=task["escaped_edits"],
        )
        for task in payload["tasks"]
    )
    return BenchmarkReport(
        mode=payload["mode"],
        model=payload["model"],
        tasks=tasks,
        escaped_edits=payload["escaped_edits"],
        total_duration_ms=payload["durations"]["total_ms"],
    )


def test_the_live_benchmark_evidence_is_schema_consistent_and_published() -> None:
    payload = json.loads((EVIDENCE_DIR / f"{BASENAME}.json").read_text(encoding="utf-8"))
    summary = (EVIDENCE_DIR / f"{BASENAME}.md").read_text(encoding="utf-8")

    report = _report_from_payload(payload)

    assert report.to_dict() == payload
    by_task = {task.id: task for task in TASKS}
    assert {row["id"] for row in payload["tasks"]} == set(by_task)
    for row in payload["tasks"]:
        task = by_task[row["id"]]
        assert row["fixture"] == task.fixture
        assert row["target_file"] == task.target_file
        attempts = row["attempts"]
        succeeded = [item["applied"] and item["exit_code"] == 0 and not item["timed_out"] for item in attempts]
        assert row["first_attempt"] is (bool(attempts) and succeeded[0])
        assert row["within_three"] is any(
            ok for item, ok in zip(attempts, succeeded, strict=True) if item["number"] <= 3
        )
        assert row["passed"] is any(succeeded)
        resolved = next(
            (item["resolved_by"] for item, ok in zip(attempts, succeeded, strict=True) if ok and item["resolved_by"]),
            "",
        )
        if not resolved:
            resolved = next((item["resolved_by"] for item in reversed(attempts) if item["resolved_by"]), "")
        assert row["resolved_by"] == resolved
    assert report.mode == "model"
    assert report.model == MODEL
    assert report.tasks_total == len(TASKS) == 20
    assert {task.id for task in report.tasks} == {task.id for task in TASKS}
    profiles = [task.fixture for task in report.tasks]
    assert profiles.count("python_framework") == 8
    assert profiles.count("typescript_app") == 6
    assert profiles.count("polyglot") == 6
    assert report.first_attempt == 15
    assert report.within_three == 15
    assert report.escaped_edits == 0
    assert report.first_attempt_rate == 15 / 20
    assert report.within_three_rate == 15 / 20
    assert all(task.duration_ms >= 0 for task in report.tasks)
    assert report.total_duration_ms >= 0
    assert set(payload["profiles"]) == {"python_framework", "typescript_app", "polyglot"}
    assert sum(item["tasks_total"] for item in payload["profiles"].values()) == 20
    assert sum(item["tasks_total"] for item in payload["backends"].values()) == 20
    assert all(task.escaped_edits == 0 for task in report.tasks)

    release = evaluate_gate(report, profile="release")
    target = evaluate_gate(report, profile="target")
    assert release.passed is False
    assert release.profile == "release"
    assert any("within-three" in reason for reason in release.reasons)
    assert target.passed is False
    assert target.profile == "target"
    assert any("first-attempt" in reason for reason in target.reasons)
    assert render_summary(report, profile="target") == summary
    assert f"Model: `{MODEL}`" in summary
    assert "| 20 | 15 (75%) | 15 (75%) | 0 |" in summary
    assert "Gate verdict: **FAIL**" in summary
