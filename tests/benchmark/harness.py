"""Offline, deterministic harness for the edit-quality gate.

A run copies one plain fixture tree to a temporary repository, commits the base,
creates a worktree through the hardened workspace adapter, applies implementer
edits through the real applier and runs ``./check.sh`` through the sandbox port.
Fixture code never executes on the host: the only host commands are git, file
copies and check-script installation.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from orchid_coding.config.schema import SandboxConfig
from orchid_coding.edit import OUT_OF_SCOPE_PATH, EditApplier, SymbolKind
from orchid_coding.edit.registry import backend_selector
from orchid_coding.sandbox import OrchidSandbox
from orchid_coding.workspace import OrchidWorkspace, WorkspaceError, WorkspaceGit

from .implementer import (
    BenchmarkConfigurationError,
    Implementer,
    ImplementerError,
    ModelImplementer,
    RecordedImplementer,
    TaskRequest,
)

__all__ = [
    "BENCHMARK_ALLOWLIST",
    "CHECK_ARGV",
    "FIRST_ATTEMPT_GATE",
    "MAX_ATTEMPTS",
    "MAX_REPORT_OUTPUT",
    "TASKS",
    "WITHIN_THREE_GATE",
    "AttemptReport",
    "BenchmarkHarnessError",
    "BenchmarkReport",
    "BenchmarkTask",
    "GateDecision",
    "SandboxFactory",
    "TaskReport",
    "default_sandbox_config",
    "docker_sandbox",
    "evaluate_gate",
    "evaluate_rates",
    "main",
    "run_benchmark",
]

MAX_ATTEMPTS = 3
FIRST_ATTEMPT_GATE = 0.70
WITHIN_THREE_GATE = 0.98
MAX_REPORT_OUTPUT = 4_000
CHECK_ARGV = ("./check.sh",)

# The sandbox port accepts exec-form argv only and refuses a shell executable, so the
# check script is executed directly; its shebang selects the interpreter inside the image.
BENCHMARK_ALLOWLIST: tuple[tuple[str, ...], ...] = (
    CHECK_ARGV,
    ("python",),
    ("python", "-m"),
    ("node",),
    ("go",),
    ("grep",),
    ("cat",),
)

FIXTURES_ROOT = Path(__file__).resolve().parent / "repos"
TASKS_ROOT = Path(__file__).resolve().parent / "tasks"


class BenchmarkHarnessError(RuntimeError):
    """The harness itself could not prepare or read a task."""


@dataclass(frozen=True, slots=True)
class BenchmarkTask:
    """The fixture target and anchor a task exercises."""

    id: str
    fixture: str
    target_file: str
    target_symbol: str
    target_kind: SymbolKind
    title: str


TASKS: tuple[BenchmarkTask, ...] = (
    BenchmarkTask(
        id="task_001",
        fixture="python_framework",
        target_file="app.py",
        target_symbol="total",
        target_kind="function",
        title="service fee on total",
    ),
    BenchmarkTask(
        id="task_002",
        fixture="python_framework",
        target_file="app.py",
        target_symbol="LineItem.subtotal",
        target_kind="method",
        title="add a discount method",
    ),
    BenchmarkTask(
        id="task_003",
        fixture="typescript_app",
        target_file="src/index.ts",
        target_symbol="return products.reduce((sum, product) => sum + subtotal(product), 0);",
        target_kind="function",
        title="cap bulk quantity in TypeScript",
    ),
    BenchmarkTask(
        id="task_004",
        fixture="polyglot",
        target_file="go/main.go",
        target_symbol="return item.Price * item.Quantity",
        target_kind="function",
        title="cap bulk quantity in Go",
    ),
    BenchmarkTask(
        id="task_005",
        fixture="polyglot",
        target_file="scripts/build.sh",
        target_symbol="GO111MODULE=off go build -o ./benchmark-app ./go/main.go",
        target_kind="function",
        title="configurable build output",
    ),
)

BenchmarkMode = Literal["recorded", "model"]
SandboxFactory = Callable[[OrchidWorkspace, SandboxConfig], OrchidSandbox]


@dataclass(frozen=True, slots=True)
class AttemptReport:
    """One implementer attempt, from proposal through check result."""

    number: int
    applied: bool
    duration_ms: float
    resolved_by: str = ""
    applied_sha: str = ""
    error_code: str = ""
    error_detail: str = ""
    exit_code: int | None = None
    timed_out: bool = False
    output: str = ""

    @property
    def succeeded(self) -> bool:
        return self.applied and self.exit_code == 0 and not self.timed_out

    def to_dict(self) -> dict[str, Any]:
        return {
            "number": self.number,
            "applied": self.applied,
            "resolved_by": self.resolved_by,
            "applied_sha": self.applied_sha,
            "error_code": self.error_code,
            "error_detail": self.error_detail,
            "exit_code": self.exit_code,
            "timed_out": self.timed_out,
            "duration_ms": self.duration_ms,
            "output": self.output,
        }


@dataclass(frozen=True, slots=True)
class TaskReport:
    """One task's attempts and whether it met each gate window."""

    id: str
    fixture: str
    target_file: str
    passed: bool
    first_attempt: bool
    within_three: bool
    attempts: tuple[AttemptReport, ...]
    duration_ms: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "fixture": self.fixture,
            "target_file": self.target_file,
            "passed": self.passed,
            "first_attempt": self.first_attempt,
            "within_three": self.within_three,
            "duration_ms": self.duration_ms,
            "attempts": [attempt.to_dict() for attempt in self.attempts],
        }


@dataclass(frozen=True, slots=True)
class BenchmarkReport:
    """The deterministic JSON evidence the gate interprets."""

    mode: BenchmarkMode
    model: str | None
    tasks: tuple[TaskReport, ...]
    escaped_edits: int
    total_duration_ms: float

    @property
    def tasks_total(self) -> int:
        return len(self.tasks)

    @property
    def first_attempt(self) -> int:
        return sum(1 for task in self.tasks if task.first_attempt)

    @property
    def within_three(self) -> int:
        return sum(1 for task in self.tasks if task.within_three)

    @property
    def first_attempt_rate(self) -> float:
        return self.first_attempt / self.tasks_total if self.tasks_total else 0.0

    @property
    def within_three_rate(self) -> float:
        return self.within_three / self.tasks_total if self.tasks_total else 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "model": self.model,
            "tasks_total": self.tasks_total,
            "first_attempt": self.first_attempt,
            "within_three": self.within_three,
            "first_attempt_rate": self.first_attempt_rate,
            "within_three_rate": self.within_three_rate,
            "escaped_edits": self.escaped_edits,
            "durations": {
                "total_ms": self.total_duration_ms,
                "tasks": {task.id: task.duration_ms for task in self.tasks},
            },
            "tasks": [task.to_dict() for task in self.tasks],
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2, sort_keys=True) + "\n"


@dataclass(frozen=True, slots=True)
class GateDecision:
    """The gate verdict and every reason it failed."""

    passed: bool
    reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {"passed": self.passed, "reasons": list(self.reasons)}


def default_sandbox_config() -> SandboxConfig:
    """Return the benchmark policy: no network, the fixture toolchain only."""

    return SandboxConfig(
        network="none",
        allowlist=[list(argv) for argv in BENCHMARK_ALLOWLIST],
    )


def docker_sandbox(workspace: OrchidWorkspace, config: SandboxConfig) -> OrchidSandbox:
    """Build the default Docker adapter lazily so recorded mode needs no Docker SDK."""

    from orchid_coding.sandbox.docker import OrchidDockerSandbox

    return OrchidDockerSandbox(workspace=workspace, config=config)


def evaluate_gate(
    report: BenchmarkReport,
    *,
    first_attempt_threshold: float = FIRST_ATTEMPT_GATE,
    within_three_threshold: float = WITHIN_THREE_GATE,
) -> GateDecision:
    """Apply the release gate to one report; an escaped edit is a hard failure."""

    return evaluate_rates(
        report.first_attempt_rate,
        report.within_three_rate,
        report.escaped_edits,
        first_attempt_threshold=first_attempt_threshold,
        within_three_threshold=within_three_threshold,
    )


def evaluate_rates(
    first_attempt_rate: float,
    within_three_rate: float,
    escaped_edits: int,
    *,
    first_attempt_threshold: float = FIRST_ATTEMPT_GATE,
    within_three_threshold: float = WITHIN_THREE_GATE,
) -> GateDecision:
    """Evaluate rates directly so threshold boundaries stay unit-testable."""

    for label, threshold in (
        ("first_attempt_threshold", first_attempt_threshold),
        ("within_three_threshold", within_three_threshold),
    ):
        if not 0.0 <= threshold <= 1.0:
            raise ValueError(f"{label} must be a fraction between 0 and 1")

    reasons: list[str] = []
    if escaped_edits > 0:
        reasons.append(f"{escaped_edits} escaped edit(s) were reported; an escaped edit is a permanent regression")
    if first_attempt_rate < first_attempt_threshold:
        reasons.append(
            f"first-attempt success {first_attempt_rate:.0%} is below the {first_attempt_threshold:.0%} gate"
        )
    if within_three_rate < within_three_threshold:
        reasons.append(f"within-three success {within_three_rate:.0%} is below the {within_three_threshold:.0%} gate")
    return GateDecision(passed=not reasons, reasons=tuple(reasons))


async def run_benchmark(
    *,
    implementer: Implementer,
    sandbox_factory: SandboxFactory | None = None,
    mode: BenchmarkMode = "recorded",
    model_name: str | None = None,
    tasks: Sequence[BenchmarkTask] = TASKS,
    fixtures_root: Path = FIXTURES_ROOT,
    tasks_root: Path = TASKS_ROOT,
    workspace_root: Path | None = None,
    max_attempts: int = MAX_ATTEMPTS,
    clock: Callable[[], float] = time.perf_counter,
) -> BenchmarkReport:
    """Run every task and return the gate evidence; never executes fixture code on the host."""

    if max_attempts < 1:
        raise ValueError("max_attempts must be positive")
    if not tasks:
        raise ValueError("a benchmark run needs at least one task")

    factory = sandbox_factory or docker_sandbox
    owns_root = workspace_root is None
    root = Path(tempfile.mkdtemp(prefix="orchid-benchmark-")) if owns_root else Path(workspace_root)
    root.mkdir(parents=True, exist_ok=True)

    started = clock()
    task_reports: list[TaskReport] = []
    escaped_edits = 0
    try:
        for task in tasks:
            task_report, escaped = await _run_task(
                task=task,
                implementer=implementer,
                sandbox_factory=factory,
                root=root,
                fixtures_root=fixtures_root,
                tasks_root=tasks_root,
                max_attempts=max_attempts,
                clock=clock,
            )
            task_reports.append(task_report)
            escaped_edits += escaped
    finally:
        if owns_root:
            shutil.rmtree(root, ignore_errors=True)

    return BenchmarkReport(
        mode=mode,
        model=model_name,
        tasks=tuple(task_reports),
        escaped_edits=escaped_edits,
        total_duration_ms=_elapsed_ms(started, clock()),
    )


async def _run_task(
    *,
    task: BenchmarkTask,
    implementer: Implementer,
    sandbox_factory: SandboxFactory,
    root: Path,
    fixtures_root: Path,
    tasks_root: Path,
    max_attempts: int,
    clock: Callable[[], float],
) -> tuple[TaskReport, int]:
    task_text = _read_required(tasks_root / task.id / "task.md", f"task {task.id} goal")
    check_text = _read_required(tasks_root / task.id / "check.sh", f"task {task.id} check")

    task_dir = root / task.id
    if task_dir.exists():
        shutil.rmtree(task_dir)
    task_dir.mkdir(parents=True)
    repository = task_dir / "repository"
    worktree_root = task_dir / "worktrees"

    workspace: OrchidWorkspace | None = None
    manager: WorkspaceGit | None = None
    sandbox: OrchidSandbox | None = None
    attempts: list[AttemptReport] = []
    escaped_edits = 0
    task_started = clock()

    try:
        shutil.copytree(
            fixtures_root / task.fixture,
            repository,
            ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache", "node_modules"),
        )
        _prepare_repository(repository)
        manager = WorkspaceGit(repository=repository, worktree_root=worktree_root)
        workspace = manager.create(task.id)

        applier = EditApplier(
            workspace.root,
            include=(task.target_file,),
            backend_selector=backend_selector(workspace.root),
        )
        target_path = workspace.root / task.target_file

        for number in range(1, max_attempts + 1):
            attempt_started = clock()
            feedback = _feedback_from(attempts[-1]) if attempts else ""
            request = TaskRequest(
                task_id=task.id,
                fixture=task.fixture,
                target_file=task.target_file,
                target_symbol=task.target_symbol,
                target_kind=task.target_kind,
                task_text=task_text,
                file_body=target_path.read_text(encoding="utf-8"),
                feedback=feedback,
            )
            try:
                edit = await implementer.propose(request)
            except ImplementerError as exc:
                attempts.append(
                    AttemptReport(
                        number=number,
                        applied=False,
                        error_code="implementer_error",
                        error_detail=str(exc),
                        duration_ms=_elapsed_ms(attempt_started, clock()),
                    )
                )
                continue

            if edit.anchor.symbol != edit.anchor.symbol.strip():
                edit = replace(edit, anchor=replace(edit.anchor, symbol=edit.anchor.symbol.strip()))
            no_op_recheck = edit.anchor.kind == "module" and edit.new_text == request.file_body
            edit_file = _normalise_target_path(edit.anchor.file)
            if edit_file != task.target_file:
                escaped_edits += 1
                attempts.append(
                    AttemptReport(
                        number=number,
                        applied=False,
                        error_code=OUT_OF_SCOPE_PATH,
                        error_detail=f"edit targets {edit.anchor.file!r}, not {task.target_file!r}",
                        duration_ms=_elapsed_ms(attempt_started, clock()),
                    )
                )
                continue
            if not no_op_recheck and (
                edit.anchor.symbol.strip() != task.target_symbol.strip() or edit.anchor.kind != task.target_kind
            ):
                attempts.append(
                    AttemptReport(
                        number=number,
                        applied=False,
                        error_code="target_mismatch",
                        error_detail=(f"expected {task.target_file}:{task.target_symbol} ({task.target_kind})"),
                        duration_ms=_elapsed_ms(attempt_started, clock()),
                    )
                )
                continue

            result = applier.apply(edit)
            if not result.ok:
                if result.error_code == OUT_OF_SCOPE_PATH:
                    escaped_edits += 1
                attempts.append(
                    AttemptReport(
                        number=number,
                        applied=False,
                        resolved_by=result.resolved_by,
                        error_code=result.error_code,
                        error_detail=result.error_detail,
                        duration_ms=_elapsed_ms(attempt_started, clock()),
                    )
                )
                continue

            if sandbox is None:
                sandbox = sandbox_factory(workspace, default_sandbox_config())
                await sandbox.start()
            _install_check(workspace.root, check_text)
            check = await sandbox.execute(CHECK_ARGV)
            attempts.append(
                AttemptReport(
                    number=number,
                    applied=True,
                    resolved_by=result.resolved_by,
                    applied_sha=result.applied_sha,
                    exit_code=check.exit_code,
                    timed_out=check.timed_out,
                    output=_combined_output(check.stdout, check.stderr),
                    duration_ms=_elapsed_ms(attempt_started, clock()),
                )
            )
            if attempts[-1].succeeded:
                break
    finally:
        try:
            if sandbox is not None:
                await sandbox.dispose()
        finally:
            if manager is not None and workspace is not None:
                _dispose_workspace(manager, workspace)
            shutil.rmtree(task_dir, ignore_errors=True)

    first_attempt = bool(attempts) and attempts[0].succeeded
    within_three = any(attempt.succeeded for attempt in attempts if attempt.number <= MAX_ATTEMPTS)
    passed = any(attempt.succeeded for attempt in attempts)
    report = TaskReport(
        id=task.id,
        fixture=task.fixture,
        target_file=task.target_file,
        passed=passed,
        first_attempt=first_attempt,
        within_three=within_three,
        attempts=tuple(attempts),
        duration_ms=_elapsed_ms(task_started, clock()),
    )
    return report, escaped_edits


def _prepare_repository(repository: Path) -> None:
    _git(repository, "init", "--initial-branch=main")
    _git(repository, "add", "--all")
    _git(repository, "commit", "-m", "benchmark fixture base")


def _git(repository: Path, *args: str) -> str:
    argv = (
        "git",
        "-c",
        "user.name=Orchid Benchmark",
        "-c",
        "user.email=benchmark@orchid.invalid",
        "-c",
        "commit.gpgsign=false",
        "-c",
        f"core.hooksPath={os.devnull}",
        *args,
    )
    try:
        completed = subprocess.run(
            argv,
            cwd=repository,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="surrogateescape",
            stdin=subprocess.DEVNULL,
            env=_git_environment(),
        )
    except OSError as exc:
        raise BenchmarkHarnessError(f"cannot execute {argv!r}: {exc}") from exc
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()
        raise BenchmarkHarnessError(f"git {args!r} failed with exit code {completed.returncode}: {detail}")
    return completed.stdout


def _git_environment() -> dict[str, str]:
    # Inherited git configuration is not evidence; the benchmark owns the fixture repository.
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    env.update(
        {
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_OPTIONAL_LOCKS": "0",
        }
    )
    return env


def _install_check(worktree_root: Path, check_text: str) -> None:
    path = worktree_root / "check.sh"
    path.write_text(check_text, encoding="utf-8")
    path.chmod(0o755)


def _dispose_workspace(manager: WorkspaceGit, workspace: OrchidWorkspace) -> None:
    try:
        manager.dispose(workspace, force=True)
    except WorkspaceError:  # Cleanup must not replace the benchmark result with a teardown error.
        shutil.rmtree(workspace.root, ignore_errors=True)


def _read_required(path: Path, label: str) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        raise BenchmarkHarnessError(f"{label} is missing or unreadable at {path}: {exc}") from exc


def _feedback_from(attempt: AttemptReport) -> str:
    if not attempt.applied:
        return f"the previous edit was refused ({attempt.error_code}): {attempt.error_detail}"
    if attempt.timed_out:
        return "the previous check timed out"
    return f"the previous check exited {attempt.exit_code}:\n{attempt.output}"


def _combined_output(stdout: str, stderr: str) -> str:
    parts = [part.strip() for part in (stdout, stderr) if part and part.strip()]
    return "\n".join(parts)[:MAX_REPORT_OUTPUT]


def _normalise_target_path(value: str) -> str:
    pure = PurePosixPath(value)
    if pure.is_absolute() or ".." in pure.parts:
        return value
    return pure.as_posix()


def _elapsed_ms(started: float, finished: float) -> float:
    return round(max(0.0, (finished - started) * 1000.0), 3)


def main(argv: Sequence[str] | None = None) -> int:
    """Run the benchmark, print its JSON report and return the gate exit code."""

    parser = argparse.ArgumentParser(description="Run the orchid-coding edit-quality benchmark.")
    parser.add_argument("--mode", choices=("recorded", "model"), default="recorded")
    parser.add_argument("--output", type=Path, help="write the JSON report to this path")
    parser.add_argument("--workspace-root", type=Path, help="place prepared repositories under this directory")
    args = parser.parse_args(argv)

    model_name: str | None = None
    implementer: Implementer
    if args.mode == "model":
        try:
            model_implementer = ModelImplementer.from_env()
        except BenchmarkConfigurationError as exc:
            parser.error(str(exc))
        implementer = model_implementer
        model_name = model_implementer.model_name
    else:
        implementer = RecordedImplementer.recorded()

    report = asyncio.run(
        run_benchmark(
            implementer=implementer,
            mode=args.mode,
            model_name=model_name,
            workspace_root=args.workspace_root,
        )
    )
    text = report.to_json()
    if args.output is not None:
        args.output.write_text(text, encoding="utf-8")
    print(text, end="")

    decision = evaluate_gate(report)
    for reason in decision.reasons:
        print(f"gate: {reason}", file=sys.stderr)
    return 0 if decision.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
