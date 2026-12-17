"""The coding CLI contracts and the facade read/decision paths.

The CLI tests inject a fake facade and fake read-only surfaces, so no Docker,
model or coding database is involved. The facade tests use the real SQLite store
with a fake worktree and a fake orchestrator; every model, sandbox and git edge
is replaced, and the test asserts which instances were created and disposed.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar, Self

import pytest
from typer.testing import CliRunner

import orchid_coding.facade as facade_module
from orchid_coding.cli.app import CliSurfaces, build_app
from orchid_coding.config.loader import LoadedCodingConfig, load_coding_config
from orchid_coding.config.schema import (
    CodingConfig,
    RoleConfig,
    RolesConfig,
    WorkspaceConfig,
)
from orchid_coding.edit.ir import SymbolEdit
from orchid_coding.facade import CodingFacadeError, OrchidCodingAgent
from orchid_coding.quota import QuotaBudgetCounter, QuotaLedger
from orchid_coding.report import (
    HMACReportSigner,
    ReportIntegrityVerifier,
    RunCounters,
    RunReport,
    StaticSigningKeyProvider,
    compute_report_integrity,
    render_markdown_with_integrity,
)
from orchid_coding.run.pause import CodingApprovalDecision, CodingApprovalRequest
from orchid_coding.run.session import CodingRunResult
from orchid_coding.run.task import CodingTaskSpec, RunTask, TaskOutcome
from orchid_coding.store import CodingApproval, CodingRun, CodingTask, OrchidSQLiteCodingStore
from orchid_coding.store.redacting import RedactingCodingStore
from orchid_coding.workspace import OrchidWorkspace

BASE_SHA = "a" * 40
HEAD_SHA = "b" * 40
DIFF = "diff --git a/src/app.py b/src/app.py\n@@ -1 +1 @@\n-value = 1\n+value = 2\n"


# ── CLI fakes ──────────────────────────────────────────────────


def make_report(**overrides: Any) -> RunReport:
    summary: dict[str, Any] = {
        "run": {"id": "run-1", "status": "completed"},
        "diff": {"text": DIFF, "truncated": False},
        "counters": RunCounters().as_dict(),
    }
    body = "# Coding run run-1\n\n## Tasks\n\n## Diff\n\n```diff\n" + DIFF + "```\n"
    integrity = compute_report_integrity(run_id="run-1", markdown_body=body, summary=summary)
    summary["integrity"] = dict(integrity)
    values: dict[str, Any] = {
        "run_id": "run-1",
        "generated_at": "2026-12-10T10:00:00+00:00",
        "markdown": render_markdown_with_integrity(body, integrity),
        "summary": summary,
        "counters": RunCounters(),
        "redactions": 0,
        "diff_truncated": False,
        "integrity": integrity,
    }
    values.update(overrides)
    return RunReport(**values)


def make_result(**overrides: Any) -> CodingRunResult:
    values: dict[str, Any] = {
        "run_id": "run-1",
        "status": "completed",
        "branch": "orchid-coding/run-1",
        "base_sha": BASE_SHA,
        "head_sha": HEAD_SHA,
        "tasks": (),
        "diff": "",
        "diff_stat": "1 file(s) changed, +1 -1",
    }
    values.update(overrides)
    return CodingRunResult(**values)


class FakeFacade:
    """A strict facade stand-in that records every call the CLI makes."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.specs: list[CodingTaskSpec] = []
        self.decisions: list[CodingApprovalDecision] = []
        self.run_ids: list[str] = []
        self.result = make_result()
        self.status_result = self.result
        self.resume_result = self.result
        self.submit_result = "async-run-1"
        self.run_error: Exception | None = None
        self.submit_error: Exception | None = None
        self.status_error: Exception | None = None
        self.resume_error: Exception | None = None
        self.abort_error: Exception | None = None
        self.pending: CodingApprovalRequest | None = None
        self.report_result = make_report()
        self.report_error: Exception | None = None
        self.memory_items: list[Any] = []
        self.memory_decision_calls: list[tuple[str, str, bool, str | None]] = []
        self.memory_decision_error: Exception | None = None
        self.entered = 0

    async def __aenter__(self) -> Self:
        self.entered += 1
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        return None

    async def run(self, spec: CodingTaskSpec) -> CodingRunResult:
        self.calls.append("run")
        self.specs.append(spec)
        if self.run_error is not None:
            raise self.run_error
        return self.result

    async def submit(self, spec: CodingTaskSpec) -> str:
        self.calls.append("submit")
        self.specs.append(spec)
        if self.submit_error is not None:
            raise self.submit_error
        return self.submit_result

    async def status(self, run_id: str) -> CodingRunResult:
        self.calls.append("status")
        self.run_ids.append(run_id)
        if self.status_error is not None:
            raise self.status_error
        return self.status_result

    async def pending_approval(self, run_id: str) -> CodingApprovalRequest | None:
        self.calls.append("pending_approval")
        self.run_ids.append(run_id)
        return self.pending

    async def resume(self, run_id: str, decision: CodingApprovalDecision) -> CodingRunResult:
        self.calls.append("resume")
        self.run_ids.append(run_id)
        self.decisions.append(decision)
        if self.resume_error is not None:
            raise self.resume_error
        return self.resume_result

    async def abort(self, run_id: str) -> None:
        self.calls.append("abort")
        self.run_ids.append(run_id)
        if self.abort_error is not None:
            raise self.abort_error

    async def proposals(self, run_id: str) -> list[Any]:
        self.calls.append("proposals")
        self.run_ids.append(run_id)
        return list(self.memory_items)

    async def decide_memory(self, run_id: str, memory_id: str, *, approve: bool, feedback: str | None = None) -> Any:
        self.calls.append("decide_memory")
        self.run_ids.append(run_id)
        self.memory_decision_calls.append((run_id, memory_id, approve, feedback))
        if self.memory_decision_error is not None:
            raise self.memory_decision_error
        row = {"id": memory_id, "scope": "tenant", "status": "active" if approve else "rejected", "statement": "fact"}
        return row

    async def report(self, run_id: str) -> RunReport:
        self.calls.append("report")
        self.run_ids.append(run_id)
        if self.report_error is not None:
            raise self.report_error
        return self.report_result


def make_loaded_config(tmp_path: Path) -> LoadedCodingConfig:
    config = CodingConfig(
        workspace=WorkspaceConfig(repository=tmp_path / "repository"),
        roles=RolesConfig(
            planner=RoleConfig(agent="planner"),
            implementer=RoleConfig(agent="implementer"),
            verifier=RoleConfig(agent="verifier"),
        ),
    )
    return LoadedCodingConfig(config=config, source_path=tmp_path / "agents.yaml", layers=())


class FakeSurfaces:
    """Read-only command surfaces with recorded arguments."""

    def __init__(self, loaded: LoadedCodingConfig) -> None:
        self.loaded = loaded
        self.loaded_calls: list[tuple[str | None, Path | None]] = []
        self.repo_map_calls: list[tuple[LoadedCodingConfig, int | None]] = []
        self.repo_map_stats_calls: list[tuple[LoadedCodingConfig, int | None]] = []
        self.map_stats: dict[str, int] = {
            "hits": 3,
            "misses": 2,
            "entries": 5,
            "parsed": 2,
            "evicted": 1,
            "reused": 3,
            "deleted": 0,
        }
        self.quota_calls: list[tuple[LoadedCodingConfig, str]] = []
        self.host_tool_calls: list[LoadedCodingConfig] = []
        self.map_text = "# repo map\nsrc/app.py [python]"
        self.quota_rows: list[dict[str, Any]] = [
            {
                "model": "planner-model",
                "role": "planner",
                "window": "5h",
                "used_tokens": 120,
                "limit": 1000,
                "remaining": 880,
                "calls": 3,
                "estimated": False,
            }
        ]
        self.host_tool_rows: list[dict[str, Any]] = [
            {"name": "pytest", "ready": True, "code": None, "detail": "", "sha256": "c" * 64}
        ]

    def load_config(self, config: str | None, repository: Path | None) -> LoadedCodingConfig:
        self.loaded_calls.append((config, repository))
        return self.loaded

    def repo_map(self, loaded: LoadedCodingConfig, budget: int | None) -> str:
        self.repo_map_calls.append((loaded, budget))
        return self.map_text

    def repo_map_stats(self, loaded: LoadedCodingConfig, budget: int | None) -> dict[str, int]:
        self.repo_map_stats_calls.append((loaded, budget))
        return dict(self.map_stats)

    def quota(self, loaded: LoadedCodingConfig, window: str) -> list[dict[str, Any]]:
        self.quota_calls.append((loaded, window))
        # Mirror the real surface's window filter without hiding the plumbing.
        return [{**row, "window": window} for row in self.quota_rows]

    def host_tools(self, loaded: LoadedCodingConfig) -> list[dict[str, Any]]:
        self.host_tool_calls.append(loaded)
        return list(self.host_tool_rows)

    def as_surfaces(self) -> CliSurfaces:
        return CliSurfaces(
            load_config=self.load_config,
            repo_map=self.repo_map,
            repo_map_stats=self.repo_map_stats,
            quota=self.quota,
            host_tools=self.host_tools,
        )


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


@pytest.fixture
def fake_facade() -> FakeFacade:
    return FakeFacade()


@pytest.fixture
def fake_surfaces(tmp_path: Path) -> FakeSurfaces:
    return FakeSurfaces(make_loaded_config(tmp_path))


@pytest.fixture
def cli_app(fake_facade: FakeFacade, fake_surfaces: FakeSurfaces) -> Any:
    return build_app(lambda config, repository: fake_facade, surfaces=fake_surfaces.as_surfaces())


# ── CLI: run and machine output ───────────────────────────────


def test_run_prints_the_summary_and_passes_the_spec(runner: CliRunner, cli_app: Any, fake_facade: FakeFacade) -> None:
    result = runner.invoke(cli_app, ["run", "--config", "agents.yaml", "--goal", "Fix the parser"])

    assert result.exit_code == 0
    assert "run_id: run-1" in result.output
    assert "status: completed" in result.output
    assert "branch: orchid-coding/run-1" in result.output
    assert fake_facade.calls == ["run"]
    assert fake_facade.specs[0].goal == "Fix the parser"
    assert fake_facade.entered == 1


def test_run_collects_repeatable_acceptance_target_and_constraint(
    runner: CliRunner, cli_app: Any, fake_facade: FakeFacade
) -> None:
    result = runner.invoke(
        cli_app,
        [
            "run",
            "--config",
            "agents.yaml",
            "--goal",
            "Add pagination",
            "--accept",
            "pytest tests -x",
            "--accept",
            "ruff check src",
            "--target",
            "src/api/users.py",
            "--constraint",
            "no new dependency",
        ],
    )

    assert result.exit_code == 0
    spec = fake_facade.specs[0]
    assert spec.acceptance == ("pytest tests -x", "ruff check src")
    assert spec.target_paths == ("src/api/users.py",)
    assert spec.constraints == ("no new dependency",)


def test_run_reads_the_goal_from_a_task_file(
    runner: CliRunner, cli_app: Any, fake_facade: FakeFacade, tmp_path: Path
) -> None:
    task_file = tmp_path / "task.md"
    task_file.write_text("Fix the parser\n", encoding="utf-8")

    result = runner.invoke(cli_app, ["run", "--config", "agents.yaml", "--task-file", str(task_file)])

    assert result.exit_code == 0
    assert fake_facade.specs[0].goal == "Fix the parser\n"


def test_run_json_output_is_plain_json(runner: CliRunner, cli_app: Any) -> None:
    result = runner.invoke(
        cli_app,
        ["run", "--config", "agents.yaml", "--goal", "Fix", "--json"],
    )

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["run_id"] == "run-1"
    assert payload["status"] == "completed"
    assert payload["branch"] == "orchid-coding/run-1"
    assert "tasks" in payload


def test_async_returns_the_run_id_before_the_run(runner: CliRunner, cli_app: Any, fake_facade: FakeFacade) -> None:
    result = runner.invoke(
        cli_app,
        ["run", "--config", "agents.yaml", "--goal", "Fix", "--async"],
    )

    assert result.exit_code == 0
    assert result.output.strip() == "async-run-1"
    assert fake_facade.calls == ["submit"]
    assert fake_facade.specs[0].goal == "Fix"


def test_async_without_an_emitter_fails_without_a_traceback(
    runner: CliRunner, cli_app: Any, fake_facade: FakeFacade
) -> None:
    fake_facade.submit_error = CodingFacadeError("async_unavailable", "async submission needs a signal emitter")

    result = runner.invoke(
        cli_app,
        ["run", "--config", "agents.yaml", "--goal", "Fix", "--async"],
    )

    assert result.exit_code == 2
    assert "async_unavailable" in result.output
    assert "Traceback" not in result.output


def test_async_json_output_is_plain_json(runner: CliRunner, cli_app: Any) -> None:
    result = runner.invoke(
        cli_app,
        ["run", "--config", "agents.yaml", "--goal", "Fix", "--async", "--json"],
    )

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload == {"run_id": "async-run-1", "status": "submitted"}


def test_config_failure_exits_two(runner: CliRunner, fake_surfaces: FakeSurfaces) -> None:
    def failing_factory(config: str | None, repository: Path | None) -> Any:
        raise CodingFacadeError("config_invalid", "invalid coding configuration")

    app = build_app(failing_factory, surfaces=fake_surfaces.as_surfaces())
    result = runner.invoke(app, ["run", "--config", "agents.yaml", "--goal", "Fix"])

    assert result.exit_code == 2
    assert "config_invalid" in result.output
    assert "Traceback" not in result.output


def test_missing_goal_is_a_validation_error(runner: CliRunner, cli_app: Any, fake_facade: FakeFacade) -> None:
    result = runner.invoke(cli_app, ["run", "--config", "agents.yaml"])

    assert result.exit_code == 2
    assert "--goal" in result.output
    assert fake_facade.calls == []


@pytest.mark.parametrize(
    ("status", "detail", "expected"),
    [
        ("completed", None, 0),
        ("paused", "approval required", 0),
        ("failed", "boom", 3),
        ("partial", "one task failed", 3),
        ("aborted", "deadline exceeded", 4),
        ("paused", "pytest tests/deadline_test.py failed", 0),
    ],
)
def test_run_exit_codes_follow_the_terminal_status(
    runner: CliRunner,
    cli_app: Any,
    fake_facade: FakeFacade,
    status: str,
    detail: str | None,
    expected: int,
) -> None:
    fake_facade.result = make_result(status=status, detail=detail)

    result = runner.invoke(cli_app, ["run", "--config", "agents.yaml", "--goal", "Fix"])

    assert result.exit_code == expected


# ── CLI: reads and decisions ──────────────────────────────────


def test_status_not_found_exits_five(runner: CliRunner, cli_app: Any, fake_facade: FakeFacade) -> None:
    fake_facade.status_error = CodingFacadeError("run_not_found", "coding run 'missing' was not found")

    result = runner.invoke(cli_app, ["status", "missing"])

    assert result.exit_code == 5
    assert "run_not_found" in result.output


def test_status_json_is_plain_json(runner: CliRunner, cli_app: Any, fake_facade: FakeFacade) -> None:
    fake_facade.status_result = make_result(status="paused", detail="approval required", approval_id="ap-1")

    result = runner.invoke(cli_app, ["status", "run-1", "--json"])

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["status"] == "paused"
    assert payload["approval_id"] == "ap-1"
    assert fake_facade.run_ids == ["run-1"]


def test_show_diff_prints_the_accumulated_diff(runner: CliRunner, cli_app: Any, fake_facade: FakeFacade) -> None:
    fake_facade.status_result = make_result(diff=DIFF)

    result = runner.invoke(cli_app, ["show", "run-1", "--diff"])

    assert result.exit_code == 0
    assert "diff --git a/src/app.py b/src/app.py" in result.output
    assert "+value = 2" in result.output


def test_approve_records_the_decision(runner: CliRunner, cli_app: Any, fake_facade: FakeFacade) -> None:
    result = runner.invoke(cli_app, ["approve", "run-1", "--decision", "approve", "--remember"])

    assert result.exit_code == 0
    assert fake_facade.calls == ["resume"]
    decision = fake_facade.decisions[0]
    assert decision.decision == "approve"
    assert decision.remember is True
    assert decision.edits == ()


def test_approve_conflict_exits_three(runner: CliRunner, cli_app: Any, fake_facade: FakeFacade) -> None:
    fake_facade.resume_error = CodingFacadeError("approval_conflict", "already decided differently")

    result = runner.invoke(cli_app, ["approve", "run-1"])

    assert result.exit_code == 3
    assert "approval_conflict" in result.output


def test_approve_edit_without_edits_is_a_validation_error(
    runner: CliRunner, cli_app: Any, fake_facade: FakeFacade
) -> None:
    result = runner.invoke(cli_app, ["approve", "run-1", "--decision", "edit"])

    assert result.exit_code == 2
    assert "--edits" in result.output
    assert fake_facade.calls == []


def test_approve_edit_loads_preformed_symbol_edits(
    runner: CliRunner, cli_app: Any, fake_facade: FakeFacade, tmp_path: Path
) -> None:
    edits_file = tmp_path / "edits.json"
    edits_file.write_text(
        json.dumps(
            [
                {
                    "anchor": {"file": "src/app.py", "symbol": "main", "kind": "function"},
                    "op": "replace",
                    "new_text": "def main():\n    return 2\n",
                    "rationale": "keep the helper",
                }
            ]
        ),
        encoding="utf-8",
    )

    result = runner.invoke(cli_app, ["approve", "run-1", "--decision", "edit", "--edits", str(edits_file)])

    assert result.exit_code == 0
    decision = fake_facade.decisions[0]
    assert decision.decision == "edit"
    assert len(decision.edits) == 1
    assert isinstance(decision.edits[0], SymbolEdit)
    assert decision.edits[0].anchor.file == "src/app.py"
    assert decision.edits[0].new_text.startswith("def main")


def test_reject_passes_feedback(runner: CliRunner, cli_app: Any, fake_facade: FakeFacade) -> None:
    result = runner.invoke(cli_app, ["reject", "run-1", "--feedback", "use the existing helper"])

    assert result.exit_code == 0
    decision = fake_facade.decisions[0]
    assert decision.decision == "reject"
    assert decision.feedback == "use the existing helper"


def test_abort_keeps_the_command_successful(runner: CliRunner, cli_app: Any, fake_facade: FakeFacade) -> None:
    result = runner.invoke(cli_app, ["abort", "run-1"])

    assert result.exit_code == 0
    assert "aborted: run-1" in result.output
    assert fake_facade.calls == ["abort"]


def test_watch_command_falls_back_to_status_when_facade_has_no_event_stream(
    runner: CliRunner, cli_app: Any, fake_facade: FakeFacade
) -> None:
    result = runner.invoke(cli_app, ["watch", "run-1", "--json"])
    assert result.exit_code == 0
    line = result.output.strip()
    parsed = json.loads(line)
    assert parsed["type"] == "run.status"
    assert parsed["seq"] == 0
    assert parsed["payload"]["status"] == "completed"
    assert parsed["payload"]["events"] == []
    assert fake_facade.calls == ["status"]


def test_internal_error_exits_one(runner: CliRunner, cli_app: Any, fake_facade: FakeFacade) -> None:
    fake_facade.run_error = RuntimeError("unexpected boom")

    result = runner.invoke(cli_app, ["run", "--config", "agents.yaml", "--goal", "Fix"])

    assert result.exit_code == 1
    assert "internal_error" in result.output
    assert "Traceback" not in result.output


def test_report_markdown_and_json(runner: CliRunner, cli_app: Any, fake_facade: FakeFacade) -> None:
    markdown = runner.invoke(cli_app, ["report", "run-1"])
    assert markdown.exit_code == 0
    assert "# Coding run run-1" in markdown.output
    assert "## Tasks" in markdown.output
    assert "## Diff" in markdown.output

    assert "<!-- orchid-coding:integrity:begin -->" in markdown.output
    assert "<!-- orchid-coding:integrity:end -->" in markdown.output

    machine = runner.invoke(cli_app, ["report", "run-1", "--output", "json"])
    assert machine.exit_code == 0
    payload = json.loads(machine.output)
    assert payload["run"]["id"] == "run-1"
    assert payload["diff"]["text"] == DIFF
    assert payload["integrity"]["version"] == "orchid-coding-report-v1"
    assert payload["integrity"]["signed"] is False
    assert len(payload["integrity"]["content_sha256"]) == 64
    assert fake_facade.calls == ["report", "report"]


def test_report_missing_run_exits_five(runner: CliRunner, cli_app: Any, fake_facade: FakeFacade) -> None:
    fake_facade.report_error = CodingFacadeError("run_not_found", "no such run")

    result = runner.invoke(cli_app, ["report", "missing"])

    assert result.exit_code == 5
    assert "run_not_found" in result.output


SECRET_REPORT_KEY = "cli-report-signing-key-0123456789"


def _write_verification_report(
    tmp_path: Path,
    *,
    name: str = "run-1.md",
    signed: bool = True,
    key: str = SECRET_REPORT_KEY,
) -> tuple[Path, dict[str, Any]]:
    body = "# Coding run run-1\n\n- Status: completed\n"
    summary: dict[str, Any] = {"run": {"id": "run-1"}}
    signer = HMACReportSigner(StaticSigningKeyProvider(key)) if signed else None
    integrity = compute_report_integrity(run_id="run-1", markdown_body=body, summary=summary, signer=signer)
    summary["integrity"] = dict(integrity)
    path = tmp_path / name
    path.write_text(render_markdown_with_integrity(body, integrity), encoding="utf-8")
    sidecar = path.with_name(f"{path.stem}.sig.json")
    if signed:
        sidecar.write_text(json.dumps(integrity, sort_keys=True), encoding="utf-8")
    elif sidecar.exists():
        sidecar.unlink()
    return path, integrity


def test_verify_unsigned_report_exits_zero_plain_and_json(runner: CliRunner, tmp_path: Path) -> None:
    path, integrity = _write_verification_report(tmp_path, signed=False)

    human = runner.invoke(build_app(), ["verify", str(path)])
    assert human.exit_code == 0
    assert "valid unsigned report" in human.output
    assert "run-1" in human.output

    machine = runner.invoke(build_app(), ["verify", str(path), "--json"])
    assert machine.exit_code == 0
    payload = json.loads(machine.output)
    assert payload["valid"] is True
    assert payload["signed"] is False
    assert payload["run_id"] == "run-1"
    assert payload["version"] == "orchid-coding-report-v1"
    assert payload["integrity"] == integrity
    assert SECRET_REPORT_KEY not in machine.output


def test_verify_signed_report_with_key_file_key_env_and_key_id(
    runner: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path, integrity = _write_verification_report(tmp_path, signed=True)
    key_file = tmp_path / "report.key"
    key_file.write_text(SECRET_REPORT_KEY, encoding="utf-8")

    by_file = runner.invoke(build_app(), ["verify", str(path), "--key-file", str(key_file), "--json"])
    assert by_file.exit_code == 0
    payload = json.loads(by_file.output)
    assert payload["valid"] is True
    assert payload["signed"] is True
    assert payload["integrity"]["signature_algorithm"] == "hmac-sha256"
    assert payload["integrity"]["key_id"] == integrity["key_id"]
    assert SECRET_REPORT_KEY not in by_file.output
    assert SECRET_REPORT_KEY not in path.read_text(encoding="utf-8")

    monkeypatch.setenv("CUSTOM_REPORT_KEY", SECRET_REPORT_KEY)
    by_env = runner.invoke(build_app(), ["verify", str(path), "--key-env", "CUSTOM_REPORT_KEY"])
    assert by_env.exit_code == 0
    assert "valid signed report" in by_env.output
    assert "key_id=" in by_env.output
    assert SECRET_REPORT_KEY not in by_env.output

    with_key_id = runner.invoke(
        build_app(),
        ["verify", str(path), "--key-file", str(key_file), "--key-id", f"  {integrity['key_id']} ", "--json"],
    )
    assert with_key_id.exit_code == 0
    wrong_key_id = runner.invoke(
        build_app(),
        ["verify", str(path), "--key-file", str(key_file), "--key-id", "someone-else", "--json"],
    )
    assert wrong_key_id.exit_code == 3
    wrong_payload = json.loads(wrong_key_id.output)
    assert wrong_payload["valid"] is False
    assert wrong_payload["code"] == "report_signature_invalid"


def test_verify_reports_failure_codes_and_exit_statuses(
    runner: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path, _integrity = _write_verification_report(tmp_path, signed=True)
    key_file = tmp_path / "report.key"
    key_file.write_text(SECRET_REPORT_KEY, encoding="utf-8")

    tampered = tmp_path / "tampered.md"
    tampered.write_text(
        path.read_text(encoding="utf-8").replace("Status: completed", "Status: failed"), encoding="utf-8"
    )
    path.with_name("tampered.sig.json").write_text(
        path.with_name("run-1.sig.json").read_text(encoding="utf-8"), encoding="utf-8"
    )
    tampered_result = runner.invoke(build_app(), ["verify", str(tampered), "--key-file", str(key_file), "--json"])
    assert tampered_result.exit_code == 3
    tampered_payload = json.loads(tampered_result.output)
    assert (tampered_payload["valid"], tampered_payload["code"]) == (False, "report_integrity_invalid")

    wrong_key = tmp_path / "wrong.key"
    wrong_key.write_text("another-signing-key", encoding="utf-8")
    wrong_key_result = runner.invoke(build_app(), ["verify", str(path), "--key-file", str(wrong_key), "--json"])
    assert wrong_key_result.exit_code == 3
    assert json.loads(wrong_key_result.output)["code"] == "report_signature_invalid"

    monkeypatch.delenv("ORCHID_CODING_REPORT_SIGNING_KEY", raising=False)
    missing_key = runner.invoke(build_app(), ["verify", str(path), "--json"])
    assert missing_key.exit_code == 2
    missing_key_payload = json.loads(missing_key.output)
    assert missing_key_payload["code"] == "report_signing_key_missing"
    assert SECRET_REPORT_KEY not in missing_key.output

    empty_key = tmp_path / "empty.key"
    empty_key.write_text("   \n", encoding="utf-8")
    invalid_key = runner.invoke(build_app(), ["verify", str(path), "--key-file", str(empty_key), "--json"])
    assert invalid_key.exit_code == 2
    assert json.loads(invalid_key.output)["code"] == "report_signing_key_invalid"

    path.with_name("run-1.sig.json").unlink()
    missing_sidecar = runner.invoke(build_app(), ["verify", str(path), "--key-file", str(key_file), "--json"])
    assert missing_sidecar.exit_code == 3
    assert json.loads(missing_sidecar.output)["code"] == "report_signature_invalid"

    missing_file = runner.invoke(build_app(), ["verify", str(tmp_path / "absent.md"), "--json"])
    assert missing_file.exit_code == 5
    missing_file_payload = json.loads(missing_file.output)
    assert missing_file_payload["error"] == "report_not_found"

    bad_env = runner.invoke(build_app(), ["verify", str(path), "--key-env", "BAD-NAME", "--json"])
    assert bad_env.exit_code == 2
    assert json.loads(bad_env.output)["error"] == "config_invalid"


def test_verify_signed_json_summary_embedded_signature_and_invalid_utf8(runner: CliRunner, tmp_path: Path) -> None:
    key_file = tmp_path / "report.key"
    key_file.write_text(SECRET_REPORT_KEY, encoding="utf-8")
    body = "# Coding run run-1\n\n- Status: completed\n"
    summary: dict[str, Any] = {"run": {"id": "run-1"}, "counts": {"edits": 0}}
    integrity = compute_report_integrity(
        run_id="run-1",
        markdown_body=body,
        summary=summary,
        signer=HMACReportSigner(StaticSigningKeyProvider(SECRET_REPORT_KEY)),
    )
    summary["integrity"] = dict(integrity)
    summary_path = tmp_path / "summary.json"
    summary_path.write_text(json.dumps(summary, sort_keys=True), encoding="utf-8")
    stale_sidecar = tmp_path / "summary.sig.json"
    stale_sidecar.write_text('{"stale": true}\n', encoding="utf-8")

    summary_result = runner.invoke(build_app(), ["verify", str(summary_path), "--key-file", str(key_file), "--json"])
    assert summary_result.exit_code == 0
    payload = json.loads(summary_result.output)
    assert payload["valid"] is True and payload["signed"] is True
    assert payload["integrity"] == integrity
    assert SECRET_REPORT_KEY not in summary_result.output

    markdown_path, _ = _write_verification_report(tmp_path, name="utf.md", signed=True)
    sidecar = tmp_path / "utf.sig.json"
    sidecar.write_bytes(b"\xff\xfe\x00\x80")
    invalid_sidecar = runner.invoke(build_app(), ["verify", str(markdown_path), "--key-file", str(key_file), "--json"])
    assert invalid_sidecar.exit_code == 3
    assert json.loads(invalid_sidecar.output)["code"] == "report_signature_invalid"

    invalid_main = tmp_path / "invalid.md"
    invalid_main.write_bytes(b"\xff\xfe\x00")
    invalid_file = runner.invoke(build_app(), ["verify", str(invalid_main), "--json"])
    assert invalid_file.exit_code == 3
    assert json.loads(invalid_file.output)["code"] == "report_integrity_invalid"


# ── CLI: read-only surfaces ───────────────────────────────────


def test_map_prints_the_rendered_map(runner: CliRunner, cli_app: Any, fake_surfaces: FakeSurfaces) -> None:
    result = runner.invoke(cli_app, ["map", "--budget", "4000"])

    assert result.exit_code == 0
    assert result.output.strip() == fake_surfaces.map_text
    loaded, budget = fake_surfaces.repo_map_calls[0]
    assert budget == 4000
    assert loaded is fake_surfaces.loaded


def test_map_rejects_a_non_positive_budget(runner: CliRunner, cli_app: Any, fake_surfaces: FakeSurfaces) -> None:
    result = runner.invoke(cli_app, ["map", "--budget", "0"])

    assert result.exit_code == 2
    assert "--budget" in result.output
    assert fake_surfaces.repo_map_calls == []


def test_quota_plain_and_json(runner: CliRunner, cli_app: Any, fake_surfaces: FakeSurfaces) -> None:
    plain = runner.invoke(cli_app, ["quota", "--window", "week"])
    assert plain.exit_code == 0
    assert "planner-model planner week" in plain.output
    assert "used=120" in plain.output
    assert fake_surfaces.quota_calls[-1][1] == "week"

    machine = runner.invoke(cli_app, ["quota", "--json"])
    assert machine.exit_code == 0
    payload = json.loads(machine.output)
    assert payload[0]["model"] == "planner-model"
    assert payload[0]["remaining"] == 880


def test_quota_rejects_an_unknown_window(runner: CliRunner, cli_app: Any, fake_surfaces: FakeSurfaces) -> None:
    result = runner.invoke(cli_app, ["quota", "--window", "day"])

    assert result.exit_code == 2
    assert "--window" in result.output
    assert fake_surfaces.quota_calls == []


def test_host_tools_list_plain_and_json(runner: CliRunner, cli_app: Any, fake_surfaces: FakeSurfaces) -> None:
    plain = runner.invoke(cli_app, ["host-tools", "list"])
    assert plain.exit_code == 0
    assert "pytest: ready" in plain.output
    assert "sha256=cccccccccccc" in plain.output

    machine = runner.invoke(cli_app, ["host-tools", "list", "--json"])
    assert machine.exit_code == 0
    payload = json.loads(machine.output)
    assert payload[0]["name"] == "pytest"
    assert payload[0]["ready"] is True


def test_human_output_uses_semantic_status_and_accepts_color_controls(
    runner: CliRunner, cli_app: Any, fake_facade: FakeFacade
) -> None:
    plain = runner.invoke(cli_app, ["status", "run-1"])
    assert plain.exit_code == 0
    assert "status: completed ✓" in plain.output
    assert "\x1b[" not in plain.output

    colored = runner.invoke(cli_app, ["status", "run-1", "--color", "always"], color=True)
    assert colored.exit_code == 0
    assert "\x1b[" in colored.output
    assert "status: completed" in colored.output

    never = runner.invoke(cli_app, ["status", "run-1", "--color", "never"], color=True)
    assert never.exit_code == 0
    assert "\x1b[" not in never.output


def test_color_validation_error_is_stable_and_has_no_traceback(
    runner: CliRunner, cli_app: Any, fake_facade: FakeFacade
) -> None:
    result = runner.invoke(cli_app, ["status", "run-1", "--color", "rainbow"])

    assert result.exit_code == 2
    assert "config_invalid" in result.output
    assert "--color" in result.output
    assert "Traceback" not in result.output
    assert fake_facade.calls == []


def test_memory_and_host_tools_accept_group_or_subcommand_color_options(
    runner: CliRunner, cli_app: Any, fake_facade: FakeFacade
) -> None:
    fake_facade.memory_items = [
        {
            "id": "mem-1",
            "scope": "tenant",
            "status": "proposed",
            "statement": "Remember this.",
            "tenant_key": "tenant-a",
        }
    ]
    for args in (
        ["memory", "list", "run-1", "--config", "agents.yaml", "--color", "never"],
        ["memory", "--color", "never", "list", "run-1", "--config", "agents.yaml"],
        ["host-tools", "list", "--color", "never"],
        ["host-tools", "--color", "never", "list"],
    ):
        result = runner.invoke(cli_app, args)
        assert result.exit_code == 0, (args, result.output)
        assert "\x1b[" not in result.output


# ── CLI: packaging and boundaries ─────────────────────────────


def test_entry_point_is_declared_in_pyproject() -> None:
    pyproject = Path(__file__).resolve().parents[2] / "pyproject.toml"
    import tomllib

    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    commands = data["project"]["entry-points"]["orchid_cli.commands"]

    assert commands["coding"] == "orchid_coding.cli.app:app"


def test_importing_the_cli_does_not_import_the_host_cli_or_the_api(tmp_path: Path) -> None:
    package_root = Path(__file__).resolve().parents[2]
    env = os.environ.copy()
    env["PYTHONPATH"] = str(package_root / "src")
    code = (
        "import sys\n"
        "import orchid_coding.cli.app\n"
        "assert 'orchid_cli' not in sys.modules, 'orchid_cli leaked into the plugin'\n"
        "assert 'orchid_api' not in sys.modules, 'orchid_api leaked into the plugin'\n"
    )

    completed = subprocess.run(
        [sys.executable, "-c", code],
        cwd=tmp_path,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 0, completed.stderr


def test_map_uses_the_real_config_loader_and_surfaces(tmp_path: Path) -> None:
    config = _write_config(tmp_path)
    app = build_app()
    runner = CliRunner()

    mapped = runner.invoke(app, ["map", "--config", str(config)])
    assert mapped.exit_code == 0, mapped.output
    assert "repo map" in mapped.output

    quota = runner.invoke(app, ["quota", "--config", str(config)])
    assert quota.exit_code == 0, quota.output
    assert "no quota usage recorded" in quota.output

    host_tools = runner.invoke(app, ["host-tools", "list", "--config", str(config)])
    assert host_tools.exit_code == 0, host_tools.output
    assert "no host tools declared" in host_tools.output


# ── Facade fakes ──────────────────────────────────────────────


@dataclass(frozen=True)
class FakeGit:
    """A Worktree adapter that never touches a repository."""

    repository: Path
    worktree_root: Path
    base_ref: str = "main"
    instances: ClassVar[list[FakeGit]] = []
    created: list[str] = field(default_factory=list, compare=False)
    loaded: list[str] = field(default_factory=list, compare=False)
    disposed: list[OrchidWorkspace] = field(default_factory=list, compare=False)

    def __post_init__(self) -> None:
        FakeGit.instances.append(self)

    def create(self, run_id: str) -> OrchidWorkspace:
        self.created.append(run_id)
        return self._handle(run_id)

    def load(self, run: CodingRun) -> OrchidWorkspace:
        self.loaded.append(run.id)
        return self._handle(run.id, run)

    def diff(self, workspace: OrchidWorkspace) -> str:
        return DIFF

    def head_sha(self, workspace: OrchidWorkspace) -> str:
        return HEAD_SHA

    def dispose(self, workspace: OrchidWorkspace) -> None:
        self.disposed.append(workspace)

    @staticmethod
    def _handle(run_id: str, run: CodingRun | None = None) -> OrchidWorkspace:
        return OrchidWorkspace(
            root=Path(f"/fake/worktrees/{run_id}"),
            repository=Path("/fake/repository"),
            base_ref=(run.base_ref if run and run.base_ref else "main"),
            base_sha=(run.base_sha if run and run.base_sha else BASE_SHA),
            branch=(run.branch if run and run.branch else f"orchid-coding/{run_id}"),
            run_id=run_id,
        )


class FakeSandbox:
    def __init__(self) -> None:
        self.started = 0
        self.disposed = 0

    async def start(self) -> None:
        self.started += 1

    async def execute(self, argv: Any, *, timeout: float | None = None) -> Any:
        raise AssertionError("the fake facade tests never execute a sandbox command")

    async def read_text(self, path: str) -> str:
        raise AssertionError("the fake facade tests never read a sandbox file")

    async def write_text(self, path: str, content: str) -> None:
        raise AssertionError("the fake facade tests never write a sandbox file")

    async def dispose(self) -> None:
        self.disposed += 1


class RecordingSandbox(FakeSandbox):
    instances: ClassVar[list[RecordingSandbox]] = []

    def __init__(self, *, workspace: OrchidWorkspace, config: Any) -> None:
        super().__init__()
        self.workspace = workspace
        self.config = config
        RecordingSandbox.instances.append(self)


class FakeOrchestrator:
    """Planner and executor in one; every instance records its construction."""

    instances: ClassVar[list[FakeOrchestrator]] = []
    mode: ClassVar[str] = "commit"

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.executed = 0
        self.disposed = 0
        self.feedbacks: list[str | None] = []
        FakeOrchestrator.instances.append(self)

    async def plan(self, context: Any) -> list[CodingTaskSpec]:
        return [context.request]

    async def execute(self, task: RunTask, context: Any) -> TaskOutcome:
        self.executed += 1
        self.feedbacks.append(context.feedback)
        if FakeOrchestrator.mode == "pause":
            store = self.kwargs["store"]
            manager = self.kwargs["pause_manager"]
            run = await store.get_run(task.run_id)
            assert run is not None
            outcome = await manager.pause(
                run,
                CodingApprovalRequest(
                    run_id=run.id,
                    task_id=task.id,
                    kind="command",
                    summary="the acceptance command needs approval",
                ),
            )
            assert outcome.approval is not None
            FakeOrchestrator.mode = "commit"
            return TaskOutcome.paused(approval_id=outcome.approval.id, detail="approval required")
        return TaskOutcome.committed(verifier_verdict="pass")

    async def dispose(self) -> None:
        self.disposed += 1
        sandbox = self.kwargs.get("sandbox")
        if sandbox is not None:
            await sandbox.dispose()


class RecordingEmitter:
    def __init__(self) -> None:
        self.envelopes: list[Any] = []

    async def emit(self, envelope: Any) -> Any:
        self.envelopes.append(envelope)
        return envelope


@pytest.fixture(autouse=True)
def _reset_facade_fakes() -> None:
    FakeGit.instances.clear()
    RecordingSandbox.instances.clear()
    FakeOrchestrator.instances.clear()
    FakeOrchestrator.mode = "commit"


_OPEN_FACADES: list[OrchidCodingAgent] = []


@pytest.fixture(autouse=True)
async def _close_open_facades() -> Any:
    yield
    for facade in _OPEN_FACADES:
        try:
            await facade.close()
        except Exception:  # noqa: BLE001, S110 - a failing test must not hang on an open store
            pass
    _OPEN_FACADES.clear()


def _write_config(tmp_path: Path) -> Path:
    repository = tmp_path / "repository"
    repository.mkdir(exist_ok=True)
    (repository / "README.md").write_text("initial\n", encoding="utf-8")
    config = tmp_path / "agents.yaml"
    config.write_text(
        "\n".join(
            [
                "agents:",
                "  planner:",
                "    description: Planner",
                "    prompt: Plan the task.",
                "    llm: {model: test/fake}",
                "  implementer:",
                "    description: Implementer",
                "    prompt: Implement the task.",
                "    llm: {model: test/fake}",
                "  verifier:",
                "    description: Verifier",
                "    prompt: Verify the task.",
                "    llm: {model: test/fake}",
                "coding:",
                "  workspace:",
                f"    repository: {repository}",
                f"    worktree_root: {tmp_path / 'worktrees'}",
                "    base_ref: main",
                "  roles:",
                "    planner: {agent: planner}",
                "    implementer: {agent: implementer}",
                "    verifier: {agent: verifier}",
                "  store:",
                f"    path: {tmp_path / 'coding.db'}",
                "",
            ]
        ),
        encoding="utf-8",
    )
    return config


def _make_facade(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    store: OrchidSQLiteCodingStore | None = None,
    sandbox: Any | None = None,
    signal_emitter: Any | None = None,
) -> OrchidCodingAgent:
    config = _write_config(tmp_path)
    monkeypatch.setattr(facade_module, "WorkspaceGit", FakeGit)
    monkeypatch.setattr(facade_module, "CodingOrchestrator", FakeOrchestrator)
    facade = OrchidCodingAgent.from_config_path(
        config,
        store=store,
        sandbox=sandbox,
        signal_emitter=signal_emitter,
    )
    _OPEN_FACADES.append(facade)
    return facade


def _now() -> str:
    return datetime.now(UTC).isoformat()


async def _seed_run(
    store: OrchidSQLiteCodingStore,
    run_id: str,
    *,
    status: str = "paused",
    with_task: bool = False,
    with_approval: bool = False,
) -> tuple[CodingRun, CodingTask | None, CodingApproval | None]:
    run = await store.create_run(
        CodingRun(
            id=run_id,
            goal="Fix the parser",
            status=status,
            workspace_path=f"/fake/worktrees/{run_id}",
            created_at=_now(),
            updated_at=_now(),
            base_ref="main",
            base_sha=BASE_SHA,
            branch=f"orchid-coding/{run_id}",
            started_at=_now(),
        )
    )
    task = None
    approval = None
    if with_task:
        spec = CodingTaskSpec(goal=run.goal, acceptance=("pytest tests -x",))
        task = await store.create_task(
            CodingTask(
                id=f"{run_id}-task-001",
                run_id=run_id,
                sequence=1,
                goal=spec.goal,
                status="pending",
                created_at=_now(),
                updated_at=_now(),
                acceptance=spec.acceptance,
                payload={"request": spec.as_dict()},
            )
        )
    if with_approval and task is not None:
        approval = await store.create_approval(
            CodingApproval(
                id=f"{run_id}-approval",
                run_id=run_id,
                task_id=task.id,
                kind="command",
                created_at=_now(),
                request={
                    "kind": "command",
                    "task_id": task.id,
                    "summary": "the acceptance command needs approval",
                    "diff": "",
                    "edits": [],
                    "risk": "high",
                },
            )
        )
    return run, task, approval


# ── Facade: construction and async submission ─────────────────


def test_facade_loads_config_and_roles(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    facade = _make_facade(tmp_path, monkeypatch, sandbox=FakeSandbox())

    assert facade.roles.planner.agent == "planner"
    assert facade.config.workspace.repository == tmp_path / "repository"
    assert facade.warnings == ()


@pytest.mark.asyncio
async def test_the_facade_redacts_a_goal_before_the_store_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    facade = _make_facade(tmp_path, monkeypatch, store=store, sandbox=FakeSandbox())
    secret = "sk-" + "a" * 24

    result = await facade.run(CodingTaskSpec(goal=f"rotate {secret}", acceptance=("pytest",)))

    assert result.status == "completed"
    stored = await store.get_run(result.run_id)
    assert stored is not None
    assert secret not in stored.goal
    assert "[REDACTED:" in stored.goal
    await facade.close()


@pytest.mark.asyncio
async def test_submit_emits_the_run_id_for_the_async_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    emitter = RecordingEmitter()
    facade = _make_facade(tmp_path, monkeypatch, sandbox=FakeSandbox(), signal_emitter=emitter)
    spec = CodingTaskSpec(goal="Fix", acceptance=("pytest",), target_paths=("src/app.py",), constraints=("no deps",))

    run_id = await facade.submit(spec)

    envelope = emitter.envelopes[0]
    assert envelope.type == "coding.task.requested"
    assert envelope.payload["run_id"] == run_id
    assert envelope.payload["goal"] == "Fix"
    assert envelope.payload["acceptance"] == ["pytest"]
    assert envelope.payload["target_paths"] == ["src/app.py"]
    assert envelope.payload["constraints"] == ["no deps"]
    assert envelope.payload["base_ref"] == "main"
    assert "tenant_key" not in envelope.payload

    await facade.submit(spec, tenant_key="tenant-a")
    assert emitter.envelopes[-1].payload["tenant_key"] == "tenant-a"
    assert envelope.source == "coding"
    assert envelope.tenant_key == "default"
    assert envelope.dedupe_key == f"coding:{run_id}"
    assert envelope.occurred_at.tzinfo is not None


@pytest.mark.asyncio
async def test_submit_without_an_emitter_is_async_unavailable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    facade = _make_facade(tmp_path, monkeypatch, sandbox=FakeSandbox())

    with pytest.raises(CodingFacadeError) as caught:
        await facade.submit(CodingTaskSpec(goal="Fix"))

    assert caught.value.code == "async_unavailable"
    assert caught.value.exit_code == 2


# ── Facade: start, status, pending, resume, abort ─────────────


@pytest.mark.asyncio
async def test_start_uses_the_run_id_from_the_coding_input(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    facade = _make_facade(tmp_path, monkeypatch, store=store, sandbox=FakeSandbox())

    result = await facade.start(
        {
            "run_id": "run-from-signal",
            "goal": "Fix the parser",
            "acceptance": ["pytest tests -x"],
            "target_paths": ["src/parser.py"],
            "constraints": ["no new dependency"],
            "base_ref": "main",
        }
    )

    assert result.run_id == "run-from-signal"
    assert result.status == "completed"
    assert result.report_path is not None
    assert result.report_path.is_file()
    assert "# Coding run run-from-signal" in result.report_path.read_text(encoding="utf-8")
    stored = await store.get_run("run-from-signal")
    assert stored is not None
    assert stored.report_path == str(result.report_path)
    assert FakeGit.instances[0].created == ["run-from-signal"]
    orchestrator = FakeOrchestrator.instances[0]
    assert orchestrator.executed == 1
    assert orchestrator.disposed == 1
    assert orchestrator.kwargs["roles"] is facade.roles
    assert orchestrator.kwargs["store"] is facade.store
    assert isinstance(facade.store, RedactingCodingStore)
    assert orchestrator.kwargs["sandbox"] is facade._sandbox
    assert orchestrator.kwargs["ledger"] is None
    assert orchestrator.kwargs["limits"] == facade.config.limits
    assert orchestrator.kwargs["target_config"] == facade.config.target
    assert orchestrator.kwargs["context_config"] == facade.config.context
    assert orchestrator.kwargs["pause_manager"] is facade._pause_manager
    worktree = tmp_path / "worked"
    worktree.mkdir()
    (worktree / "app.py").write_text("value = 1\n", encoding="utf-8")
    assert orchestrator.kwargs["applier_factory"](worktree) is not None
    await facade.close()


@pytest.mark.asyncio
async def test_start_refuses_an_existing_run_before_creating_a_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    await store.open()
    await _seed_run(store, "run-1", status="completed")
    facade = _make_facade(tmp_path, monkeypatch, store=store, sandbox=FakeSandbox())

    with pytest.raises(CodingFacadeError) as caught:
        await facade.start({"run_id": "run-1", "goal": "Fix"})

    assert caught.value.code == "invalid_run_state"
    assert FakeGit.instances[0].created == []
    await facade.close()


def test_facade_builds_a_quota_ledger_when_models_are_declared(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    (repository / "README.md").write_text("initial\n", encoding="utf-8")
    config = tmp_path / "quota.yaml"
    config.write_text(
        "\n".join(
            [
                "agents:",
                "  planner:",
                "    description: Planner",
                "    prompt: Plan the task.",
                "    llm: {model: test/bulk}",
                "  implementer:",
                "    description: Implementer",
                "    prompt: Implement the task.",
                "    llm: {model: test/bulk}",
                "  verifier:",
                "    description: Verifier",
                "    prompt: Verify the task.",
                "    llm: {model: test/review}",
                "coding:",
                "  workspace:",
                f"    repository: {repository}",
                f"    worktree_root: {tmp_path / 'worktrees'}",
                "  roles:",
                "    planner: {agent: planner}",
                "    implementer: {agent: implementer}",
                "    verifier: {agent: verifier}",
                "  quota:",
                "    models:",
                "      test/bulk: {role: bulk, limits: {5h: 1000, week: 10000}}",
                "      test/review: {role: review, limits: {5h: 500, week: 5000}}",
                "  store:",
                f"    path: {tmp_path / 'coding.db'}",
                "",
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(facade_module, "WorkspaceGit", FakeGit)
    facade = OrchidCodingAgent.from_config_path(config, sandbox=FakeSandbox())
    _OPEN_FACADES.append(facade)

    assert facade._ledger is not None
    assert isinstance(facade._budget_for("run-1"), QuotaBudgetCounter)


@pytest.mark.asyncio
async def test_start_rejects_invalid_coding_input_before_creating_a_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    facade = _make_facade(tmp_path, monkeypatch, sandbox=FakeSandbox())

    with pytest.raises(CodingFacadeError) as caught:
        await facade.start({"acceptance": ["pytest"]})

    assert caught.value.code == "config_invalid"
    assert FakeGit.instances[0].created == []
    await facade.close()


@pytest.mark.asyncio
async def test_status_reads_the_store_without_building_a_sandbox_or_a_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    await store.open()
    await _seed_run(store, "run-1", status="running")
    monkeypatch.setattr(
        facade_module,
        "OrchidDockerSandbox",
        lambda **kwargs: (_ for _ in ()).throw(AssertionError("status must not build a sandbox")),
    )
    facade = _make_facade(tmp_path, monkeypatch, store=store)

    result = await facade.status("run-1")

    assert result.run_id == "run-1"
    assert result.status == "running"
    assert FakeOrchestrator.instances == []
    await facade.close()


@pytest.mark.asyncio
async def test_status_for_an_unknown_run_is_run_not_found(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    facade = _make_facade(tmp_path, monkeypatch, sandbox=FakeSandbox())

    with pytest.raises(CodingFacadeError) as caught:
        await facade.status("missing")

    assert caught.value.code == "run_not_found"
    assert caught.value.exit_code == 5
    await facade.close()


@pytest.mark.asyncio
async def test_pending_approval_returns_the_rich_request(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    await store.open()
    await _seed_run(store, "run-1", status="paused", with_task=True, with_approval=True)
    facade = _make_facade(tmp_path, monkeypatch, store=store, sandbox=FakeSandbox())

    pending = await facade.pending_approval("run-1")

    assert pending is not None
    assert pending.run_id == "run-1"
    assert pending.kind == "command"
    assert pending.risk == "high"
    await facade.close()


@pytest.mark.asyncio
async def test_resume_loads_the_workspace_and_builds_a_new_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    await store.open()
    await _seed_run(store, "run-1", status="paused", with_task=True, with_approval=True)
    facade = _make_facade(tmp_path, monkeypatch, store=store, sandbox=FakeSandbox())

    result = await facade.resume("run-1", CodingApprovalDecision(decision="approve"))

    assert result.status == "completed"
    assert FakeGit.instances[0].loaded == ["run-1"]
    assert len(FakeOrchestrator.instances) == 1
    assert FakeOrchestrator.instances[0].executed == 1
    assert FakeOrchestrator.instances[0].disposed == 1
    stored = await store.get_run("run-1")
    assert stored is not None
    assert stored.status == "completed"
    await facade.close()


@pytest.mark.asyncio
async def test_runner_resume_uses_the_recorded_decision_and_feedback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    await store.open()
    _, _, approval = await _seed_run(store, "run-1", status="paused", with_task=True, with_approval=True)
    assert approval is not None
    await store.decide_approval(
        approval.id,
        "reject",
        at=_now(),
        feedback="use the existing helper",
    )
    facade = _make_facade(tmp_path, monkeypatch, store=store, sandbox=FakeSandbox())

    result = await facade.resume("run-1", feedback="use the existing helper")

    assert result.status == "completed"
    assert FakeGit.instances[0].loaded == ["run-1"]
    assert FakeOrchestrator.instances[0].feedbacks == ["use the existing helper"]
    await facade.close()


@pytest.mark.asyncio
async def test_resume_without_a_pending_approval_is_approval_not_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    await store.open()
    await _seed_run(store, "run-1", status="paused", with_task=True)
    facade = _make_facade(tmp_path, monkeypatch, store=store, sandbox=FakeSandbox())

    with pytest.raises(CodingFacadeError) as caught:
        await facade.resume("run-1", CodingApprovalDecision(decision="approve"))

    assert caught.value.code == "approval_not_found"
    assert caught.value.exit_code == 5
    await facade.close()


@pytest.mark.asyncio
async def test_abort_loads_the_workspace_snapshots_and_keeps_the_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    await store.open()
    await _seed_run(store, "run-1", status="running", with_task=True)
    facade = _make_facade(tmp_path, monkeypatch, store=store, sandbox=FakeSandbox())

    await facade.abort("run-1")

    stored = await store.get_run("run-1")
    assert stored is not None
    assert stored.status == "aborted"
    assert stored.branch == "orchid-coding/run-1"
    assert FakeGit.instances[0].loaded == ["run-1"]
    assert FakeOrchestrator.instances == []
    await facade.close()


@pytest.mark.asyncio
async def test_resume_after_a_pause_builds_a_fresh_sandbox_and_orchestrator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    facade = _make_facade(tmp_path, monkeypatch, store=store, sandbox=None)
    # The facade imports the Docker class lazily at sandbox construction; patch
    # the module name so the test observes one instance per attempt.
    monkeypatch.setattr(facade_module, "OrchidDockerSandbox", RecordingSandbox)
    FakeOrchestrator.mode = "pause"

    paused = await facade.run(CodingTaskSpec(goal="Fix", acceptance=("pytest",)))
    assert paused.status == "paused"
    assert paused.report_path is not None
    assert paused.report_path.is_file()
    assert "pending" in paused.report_path.read_text(encoding="utf-8").lower()
    pending = await facade.pending_approval(paused.run_id)
    assert pending is not None

    completed = await facade.resume(paused.run_id, CodingApprovalDecision(decision="approve"))

    assert completed.status == "completed"
    assert len(RecordingSandbox.instances) == 2
    assert [sandbox.disposed for sandbox in RecordingSandbox.instances] == [1, 1]
    assert len(FakeOrchestrator.instances) == 2
    assert [orchestrator.disposed for orchestrator in FakeOrchestrator.instances] == [1, 1]
    assert FakeGit.instances[0].loaded == [paused.run_id]
    await facade.close()


@pytest.mark.asyncio
async def test_facade_report_integrity_and_verify_report(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ORCHID_CODING_REPORT_SIGNING_KEY", raising=False)
    facade = _make_facade(tmp_path, monkeypatch)
    await facade._ensure_open()
    await _seed_run(facade.store, "run-report")

    report = await facade.report("run-report")
    assert report.integrity["signed"] is False
    assert report.summary["integrity"] == report.integrity
    assert "<!-- orchid-coding:integrity:begin -->" in report.markdown

    result = await facade._write_report(make_result(run_id="run-report"))
    assert result.report_path is not None and result.report_path.is_file()
    verified = await facade.verify_report(result.report_path)
    assert verified.valid is True
    assert verified.signed is False
    verified_by_id = await facade.verify_report("run-report")
    assert verified_by_id.valid is True
    assert verified_by_id.integrity["run_id"] == "run-report"
    assert verified_by_id.integrity["version"] == "orchid-coding-report-v1"
    assert ReportIntegrityVerifier().verify_markdown(report.markdown).valid is True

    with pytest.raises(CodingFacadeError) as missing:
        await facade.verify_report(tmp_path / "absent.md")
    assert missing.value.code == "report_not_found"
    assert missing.value.exit_code == 5
    with pytest.raises(CodingFacadeError) as missing_run:
        await facade.verify_report("missing-run")
    assert missing_run.value.code == "run_not_found"

    result.report_path.write_text(
        result.report_path.read_text(encoding="utf-8").replace("Fix the parser", "Tampered goal"),
        encoding="utf-8",
    )
    tampered = await facade.verify_report(result.report_path)
    assert (tampered.valid, tampered.code) == (False, "report_integrity_invalid")


@pytest.mark.asyncio
async def test_facade_signed_report_uses_key_file_and_verify_rejects_missing_sidecar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG")
    key = "facade-report-signing-key"
    config = _write_config(tmp_path)
    config.write_text(
        config.read_text(encoding="utf-8")
        + "  report:\n    integrity:\n      sign: true\n      key_file: report.key\n",
        encoding="utf-8",
    )
    (tmp_path / "report.key").write_text(key, encoding="utf-8")
    monkeypatch.setattr(facade_module, "WorkspaceGit", FakeGit)
    facade = OrchidCodingAgent.from_config_path(config)
    _OPEN_FACADES.append(facade)
    await facade._ensure_open()
    await _seed_run(facade.store, "run-signed")

    report = await facade.report("run-signed")
    assert report.integrity["signed"] is True
    assert report.integrity["signature_algorithm"] == "hmac-sha256"
    assert key not in report.markdown
    assert key not in report.to_json()

    result = await facade._write_report(make_result(run_id="run-signed"))
    assert result.report_path is not None
    sidecar = result.report_path.with_name("run-signed.sig.json")
    assert sidecar.is_file()
    assert key not in sidecar.read_text(encoding="utf-8")
    verified = await facade.verify_report("run-signed")
    assert verified.valid is True and verified.signed is True
    assert verified.integrity == json.loads(sidecar.read_text(encoding="utf-8"))
    assert key not in caplog.text
    assert key not in (result.detail or "")
    events = await facade.store.list_run_events("run-signed")
    assert key not in str(events)
    stored_run = await facade.store.get_run("run-signed")
    assert stored_run is not None and key not in str(stored_run)

    sidecar.unlink()
    missing_sidecar = await facade.verify_report("run-signed")
    assert (missing_sidecar.valid, missing_sidecar.code) == (False, "report_signature_invalid")


@pytest.mark.asyncio
async def test_facade_verify_report_uses_injected_key_provider_signer_and_verifier(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = "injected-report-signing-key"
    config = _write_config(tmp_path)
    config.write_text(
        config.read_text(encoding="utf-8") + "  report:\n    integrity:\n      sign: true\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(facade_module, "WorkspaceGit", FakeGit)

    class RecordingVerifier(ReportIntegrityVerifier):
        def __init__(self) -> None:
            self.calls = 0

        def verify_file(self, *args: Any, **kwargs: Any) -> Any:
            self.calls += 1
            return super().verify_file(*args, **kwargs)

    verifier = RecordingVerifier()
    facade = OrchidCodingAgent.from_config_path(
        config,
        report_key_provider=StaticSigningKeyProvider(key),
        report_verifier=verifier,
    )
    _OPEN_FACADES.append(facade)
    await facade._ensure_open()
    await _seed_run(facade.store, "run-injected")
    report = await facade.report("run-injected")
    assert report.integrity["signed"] is True
    result = await facade._write_report(make_result(run_id="run-injected"))
    assert result.report_path is not None
    verified = await facade.verify_report("run-injected")
    assert verified.valid is True and verified.signed is True
    assert verifier.calls == 1
    assert key not in result.report_path.read_text(encoding="utf-8")

    signer_facade = OrchidCodingAgent.from_config_path(
        config,
        store=OrchidSQLiteCodingStore(tmp_path / "signer.db"),
        report_signer=HMACReportSigner(StaticSigningKeyProvider(key)),
    )
    _OPEN_FACADES.append(signer_facade)
    await signer_facade._ensure_open()
    await _seed_run(signer_facade.store, "run-signer")
    signer_report = await signer_facade.report("run-signer")
    assert signer_report.integrity["signed"] is True
    signer_result = await signer_facade._write_report(make_result(run_id="run-signer"))
    assert signer_result.report_path is not None
    signer_verified = await signer_facade.verify_report("run-signer")
    assert signer_verified.valid is True and signer_verified.signed is True


@pytest.mark.asyncio
async def test_facade_signed_report_missing_key_fails_closed_with_typed_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MISSING_REPORT_SIGNING_KEY", raising=False)
    config = _write_config(tmp_path)
    config.write_text(
        config.read_text(encoding="utf-8")
        + "  report:\n    integrity:\n      sign: true\n      key_env: MISSING_REPORT_SIGNING_KEY\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(facade_module, "WorkspaceGit", FakeGit)
    facade = OrchidCodingAgent.from_config_path(config)
    _OPEN_FACADES.append(facade)
    await facade._ensure_open()
    await _seed_run(facade.store, "run-nokey")

    with pytest.raises(CodingFacadeError) as report_error:
        await facade.report("run-nokey")
    assert report_error.value.code == "report_signing_key_missing"
    assert report_error.value.exit_code == 2

    result = await facade._write_report(make_result(run_id="run-nokey"))
    assert result.report_path is None
    assert "report_signing_key_missing" in (result.detail or "")
    assert not (facade._reports_directory() / "run-nokey.md").exists()
    assert not (facade._reports_directory() / "run-nokey.sig.json").exists()


@pytest.mark.asyncio
async def test_a_report_write_failure_keeps_the_completed_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = OrchidSQLiteCodingStore(tmp_path / "coding.db")
    facade = _make_facade(tmp_path, monkeypatch, store=store, sandbox=FakeSandbox())

    async def failing_write(*args: Any, **kwargs: Any) -> Path:
        raise RuntimeError("disk full")

    monkeypatch.setattr(facade._report_builder, "write", failing_write)

    result = await facade.run(CodingTaskSpec(goal="Fix", acceptance=("pytest",)))

    assert result.status == "completed"
    assert result.report_path is None
    assert "report write failed" in (result.detail or "")
    await facade.close()


# ── Layered configuration and real quota surface ─────────────────────────


_LAYERED_AGENTS = """
defaults:
  llm:
    model: openai/test
agents:
  planner:
    description: "Plan the task."
    prompt: "Plan."
    llm: {model: "${PLANNER_MODEL}"}
  implementer:
    description: "Implement the task."
    prompt: "Implement."
    llm: {model: openai/test}
  verifier:
    description: "Verify the task."
    prompt: "Verify."
    llm: {model: openai/test}
coding:
  roles:
    planner: {agent: planner}
    implementer: {agent: implementer}
    verifier: {agent: verifier}
  store:
    path: {store}
"""


def test_a_layered_configuration_keeps_the_user_agent_definitions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    home = tmp_path / "home"
    user_dir = home / ".orchid" / "coding"
    user_dir.mkdir(parents=True)
    (repo / ".orchid-coding.yaml").write_text("coding:\n  workspace:\n    base_ref: main\n", encoding="utf-8")
    (user_dir / "agents.yaml").write_text(
        _LAYERED_AGENTS.replace("{store}", str(tmp_path / "coding.db")), encoding="utf-8"
    )
    monkeypatch.setenv("PLANNER_MODEL", "openai/test")

    agent = OrchidCodingAgent.from_config_path(
        None,
        repository=repo,
        home=home,
        store=OrchidSQLiteCodingStore(tmp_path / "facade.db"),
    )

    assert agent.roles.planner.agent == "planner"
    assert agent.roles.planner.model == "openai/test"
    assert agent.roles.implementer.agent == "implementer"
    assert agent.roles.verifier.agent == "verifier"


_QUOTA_CONFIG = """
defaults:
  llm:
    model: openai/test
agents:
  planner:
    description: "Plan the task."
    prompt: "Plan."
  implementer:
    description: "Implement the task."
    prompt: "Implement."
  verifier:
    description: "Verify the task."
    prompt: "Verify."
coding:
  roles:
    planner: {agent: planner}
    implementer: {agent: implementer}
    verifier: {agent: verifier}
  quota:
    windows: [5h, week, month]
    models:
      openai/test:
        role: bulk
        limits: {5h: 1000, week: 2000, month: 5000}
  store:
    path: {store}
"""


def test_the_quota_surface_aggregates_real_usage_rows(tmp_path: Path) -> None:
    config_path = tmp_path / "coding.yaml"
    config_path.write_text(_QUOTA_CONFIG.replace("{store}", str(tmp_path / "quota.db")), encoding="utf-8")
    loaded = load_coding_config(config_path)

    async def seed() -> None:
        store = OrchidSQLiteCodingStore(loaded.config.store.path)
        await store.open()
        try:
            stamp = datetime.now(UTC).isoformat()
            await store.create_run(
                CodingRun(
                    id="run-1",
                    goal="Add pagination",
                    status="completed",
                    workspace_path="/tmp/run-1",
                    created_at=stamp,
                    updated_at=stamp,
                )
            )
            ledger = QuotaLedger(
                store,
                models=loaded.config.quota.models,
                windows=tuple(loaded.config.quota.windows),
                on_exhausted=loaded.config.quota.on_exhausted,
            )
            await ledger.record(
                run_id="run-1",
                agent="implementer",
                role="implementer",
                model="openai/test",
                prompt_tokens=100,
                completion_tokens=50,
            )
        finally:
            await store.close()

    asyncio.run(seed())

    rows = CliSurfaces().quota(loaded, "5h")

    assert rows == [
        {
            "model": "openai/test",
            "role": "all",
            "window": "5h",
            "used_tokens": 150,
            "limit": 1000,
            "remaining": 850,
            "calls": 1,
            "estimated": False,
        }
    ]


_HOST_TOOL_CONFIG = """
defaults:
  llm:
    model: openai/test
agents:
  planner:
    description: "Plan the task."
    prompt: "Plan."
  implementer:
    description: "Implement the task."
    prompt: "Implement."
  verifier:
    description: "Verify the task."
    prompt: "Verify."
coding:
  roles:
    planner: {agent: planner}
    implementer: {agent: implementer}
    verifier: {agent: verifier}
  host_tools:
    - name: echo
      argv_prefix: ["${ECHO_BIN}"]
      executable_sha256: "{sha}"
      requires_approval: false
"""


def test_host_tool_env_placeholders_survive_the_config_layer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    executable = Path("/bin/echo")
    digest = hashlib.sha256(executable.read_bytes()).hexdigest()
    config_path = tmp_path / "coding.yaml"
    config_path.write_text(_HOST_TOOL_CONFIG.replace("{sha}", digest), encoding="utf-8")
    monkeypatch.setenv("ECHO_BIN", str(executable))

    loaded = load_coding_config(config_path)
    rows = CliSurfaces().host_tools(loaded)

    assert rows == [
        {
            "name": "echo",
            "ready": True,
            "code": None,
            "detail": "",
            "sha256": digest,
        }
    ]


def test_an_env_model_is_validated_against_quota(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config_path = tmp_path / "coding.yaml"
    config = _QUOTA_CONFIG.replace("{store}", str(tmp_path / "quota.db")).replace(
        '  planner:\n    description: "Plan the task."\n    prompt: "Plan."\n',
        '  planner:\n    description: "Plan the task."\n    prompt: "Plan."\n    llm: {model: "${PLANNER_MODEL}"}\n',
    )
    config_path.write_text(config, encoding="utf-8")
    monkeypatch.setenv("PLANNER_MODEL", "openai/test")

    loaded = load_coding_config(config_path)
    agent = OrchidCodingAgent.from_config_path(config_path, store=OrchidSQLiteCodingStore(tmp_path / "facade.db"))

    assert loaded.config.quota.models
    assert agent.roles.planner.model == "openai/test"


def test_an_unset_host_tool_env_is_a_disabled_tool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    executable = Path("/bin/echo")
    digest = hashlib.sha256(executable.read_bytes()).hexdigest()
    config_path = tmp_path / "coding.yaml"
    config_path.write_text(_HOST_TOOL_CONFIG.replace("{sha}", digest), encoding="utf-8")
    monkeypatch.delenv("ECHO_BIN", raising=False)

    rows = CliSurfaces().host_tools(load_coding_config(config_path))

    assert rows[0]["ready"] is False
    assert rows[0]["code"] == "host_tool_unavailable"


def test_memory_list_and_decisions_are_exposed_by_the_cli(
    runner: CliRunner, cli_app: Any, fake_facade: FakeFacade
) -> None:
    fake_facade.memory_items = [
        {
            "id": "mem-1",
            "scope": "tenant",
            "status": "proposed",
            "statement": "Remember this.",
            "tenant_key": "tenant-a",
            "evidence": [{"kind": "path", "value": "Makefile", "run_id": "run-1"}],
            "provenance": ["run-1"],
        }
    ]

    listed = runner.invoke(cli_app, ["memory", "list", "run-1", "--config", "agents.yaml", "--json"])
    approved = runner.invoke(
        cli_app,
        ["memory", "approve", "run-1", "mem-1", "--feedback", "yes", "--config", "agents.yaml", "--json"],
    )
    rejected = runner.invoke(cli_app, ["memory", "reject", "run-1", "mem-2", "--config", "agents.yaml"])

    assert listed.exit_code == 0
    assert json.loads(listed.output)[0]["id"] == "mem-1"
    assert approved.exit_code == 0
    assert json.loads(approved.output)["status"] == "active"
    assert rejected.exit_code == 0
    assert "rejected" in rejected.output
    assert fake_facade.memory_decision_calls == [
        ("run-1", "mem-1", True, "yes"),
        ("run-1", "mem-2", False, None),
    ]


def test_map_stats_prints_plain_and_json_without_map_content(
    runner: CliRunner, cli_app: Any, fake_surfaces: FakeSurfaces
) -> None:
    plain = runner.invoke(cli_app, ["map", "--stats"])
    assert plain.exit_code == 0, plain.output
    assert "hits=3" in plain.output and "misses=2" in plain.output and "evicted=1" in plain.output
    assert fake_surfaces.repo_map_calls == []
    assert fake_surfaces.repo_map_stats_calls[-1][1] is None

    machine = runner.invoke(cli_app, ["map", "--stats", "--json", "--budget", "1234"])
    assert machine.exit_code == 0, machine.output
    payload = json.loads(machine.output)
    assert payload["hits"] == 3 and payload["parsed"] == 2 and payload["entries"] == 5
    assert "repo map" not in machine.output
    assert fake_surfaces.repo_map_stats_calls[-1][1] == 1234
    assert fake_surfaces.repo_map_calls == []


def test_map_stats_with_real_cache_reports_incremental_counters(tmp_path: Path) -> None:
    config = _write_config(tmp_path)
    app = build_app()
    runner = CliRunner()

    first = runner.invoke(app, ["map", "--stats", "--config", str(config), "--json"])
    assert first.exit_code == 0, first.output
    first_stats = json.loads(first.output)
    assert first_stats["parsed"] == 1
    assert first_stats["misses"] == 1
    assert first_stats["entries"] == 1

    second = runner.invoke(app, ["map", "--stats", "--config", str(config), "--json"])
    assert second.exit_code == 0, second.output
    second_stats = json.loads(second.output)
    assert second_stats["parsed"] == 0
    assert second_stats["hits"] == 1
    assert second_stats["misses"] == 0
    assert second_stats["entries"] == 1
    assert "initial" not in first.output
