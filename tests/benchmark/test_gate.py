"""Edit-quality gate tests: recorded edits, escaping, thresholds and the model seam."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import pytest

from orchid_coding.config.schema import SandboxConfig
from orchid_coding.edit import OUT_OF_SCOPE_PATH
from orchid_coding.edit.ir import SymbolAnchor, SymbolEdit, sha256_text
from orchid_coding.edit.registry import backend_for
from orchid_coding.sandbox import OrchidSandbox, OrchidSandboxResult
from orchid_coding.workspace import OrchidWorkspace
from tests.benchmark.harness import (
    BENCHMARK_ALLOWLIST,
    CHECK_ARGV,
    FIXTURES_ROOT,
    GATE_PROFILES,
    TASKS,
    TASKS_ROOT,
    BenchmarkReport,
    BenchmarkTask,
    GateProfile,
    SandboxFactory,
    TaskReport,
    docker_sandbox,
    evaluate_gate,
    evaluate_rates,
    gate_profile,
    render_summary,
    run_benchmark,
)
from tests.benchmark.harness import (
    main as benchmark_main,
)
from tests.benchmark.implementer import (
    ENV_BENCHMARK_MODEL,
    RECORDED_EDITS,
    BenchmarkConfigurationError,
    ImplementerError,
    ModelImplementer,
    RecordedEdit,
    RecordedImplementer,
    TaskRequest,
    extract_json_object,
    parse_edit_payload,
)

EXPECTED_APPLIED = {
    "task_001": ("app.py", "return subtotal + subtotal // 10"),
    "task_002": ("app.py", "def discounted(self, percent: int) -> int:"),
    "task_003": ("src/index.ts", "Math.min(product.quantity, 10)"),
    "task_004": ("go/main.go", "if item.Quantity > 10 {"),
    "task_005": ("scripts/build.sh", "-trimpath"),
    "task_006": ("app.py", 'return f"${cents // 100}.{cents % 100:02d}"'),
    "task_007": ("inventory.py", "self.reserved = min(self.on_hand, self.reserved + quantity)"),
    "task_008": ("inventory.py", "def commit(self, quantity: int) -> int:"),
    "task_009": ("inventory.py", "def shortfall(self, target: int) -> int:"),
    "task_010": ("inventory.py", "class Requisition:"),
    "task_011": ("app.py", "def loyalty_points(items: list[LineItem]) -> int:"),
    "task_012": ("src/catalog.ts", "Math.floor(items.reduce"),
    "task_013": ("src/catalog.ts", "function discountedValue"),
    "task_014": ("src/catalog.ts", "class InventoryReport"),
    "task_015": ("src/catalog.ts", "const capped = Math.min(item.quantity, limit, 10)"),
    "task_016": ("src/format.ts", "function parseCents"),
    "task_017": ("go/shipping.go", "return min(units, 10) * 5"),
    "task_018": ("go/shipping.go", "type DiscountRule struct {"),
    "task_019": ("go/shipping.go", "func TotalWithShipping"),
    "task_020": ("scripts/package.sh", 'GO111MODULE=off go build -ldflags="-s -w"'),
}

LITERAL_TEXT_TASKS = frozenset({"task_003", "task_004", "task_005", "task_020"})


def expected_resolver(task: BenchmarkTask) -> str:
    """The resolver the real applier must report for one recorded task."""

    if task.fixture == "python_framework":
        return "python"
    if task.id in LITERAL_TEXT_TASKS:
        return "text"
    return backend_for(task.target_file).name


class FakeSandbox(OrchidSandbox):
    """Record the exact argv and snapshot the worktree at check time."""

    def __init__(self, workspace: OrchidWorkspace, config: SandboxConfig) -> None:
        self.workspace = workspace
        self.config = config
        self.calls: list[tuple[str, ...]] = []
        self.snapshots: dict[str, str] = {}
        self.started = False
        self.disposed = False

    async def start(self) -> None:
        self.started = True

    async def execute(self, argv: tuple[str, ...], *, timeout: float | None = None) -> OrchidSandboxResult:
        self.calls.append(tuple(argv))
        for path in sorted(self.workspace.root.rglob("*")):
            if not path.is_file() or ".git" in path.parts or path.name == "check.sh":
                continue
            relative = path.relative_to(self.workspace.root).as_posix()
            self.snapshots[relative] = path.read_text(encoding="utf-8", errors="replace")
        return OrchidSandboxResult(exit_code=0, stdout="check passed\n", stderr="", duration_ms=1)

    async def read_text(self, path: str) -> str:
        return (self.workspace.root / path).read_text(encoding="utf-8")

    async def write_text(self, path: str, content: str) -> None:
        (self.workspace.root / path).write_text(content, encoding="utf-8")

    async def dispose(self) -> None:
        self.disposed = True


class FailOnceSandbox(FakeSandbox):
    """Fail the first check so the harness must retry the applied edit."""

    async def execute(self, argv: tuple[str, ...], *, timeout: float | None = None) -> OrchidSandboxResult:
        self.calls.append(tuple(argv))
        if len(self.calls) == 1:
            return OrchidSandboxResult(exit_code=1, stdout="", stderr="first check failed", duration_ms=1)
        return OrchidSandboxResult(exit_code=0, stdout="", stderr="", duration_ms=1)


def fake_sandbox_factory(created: list[FakeSandbox], sandbox_type: type[FakeSandbox] = FakeSandbox) -> SandboxFactory:
    def factory(workspace: OrchidWorkspace, config: SandboxConfig) -> OrchidSandbox:
        sandbox = sandbox_type(workspace, config)
        created.append(sandbox)
        return sandbox

    return factory


def synthetic_report(*, first_attempt: int, within_three: int, total: int, escaped: int = 0) -> BenchmarkReport:
    tasks = tuple(
        TaskReport(
            id=f"task_{index:03d}",
            fixture="synthetic",
            target_file="app.py",
            passed=index < within_three,
            first_attempt=index < first_attempt,
            within_three=index < within_three,
            attempts=(),
            duration_ms=0.0,
        )
        for index in range(total)
    )
    return BenchmarkReport(
        mode="recorded",
        model=None,
        tasks=tasks,
        escaped_edits=escaped,
        total_duration_ms=0.0,
    )


async def test_recorded_fixture_passes_the_gate_and_uses_the_applier_and_sandbox(tmp_path: Path) -> None:
    sandboxes: list[FakeSandbox] = []
    report = await run_benchmark(
        implementer=RecordedImplementer.recorded(),
        sandbox_factory=fake_sandbox_factory(sandboxes),
        workspace_root=tmp_path / "runs",
    )

    payload = report.to_dict()
    assert payload["mode"] == "recorded"
    assert payload["model"] is None
    assert payload["tasks_total"] == len(TASKS) == 20
    assert payload["first_attempt"] == 20
    assert payload["within_three"] == 20
    assert payload["first_attempt_rate"] == 1.0
    assert payload["within_three_rate"] == 1.0
    assert payload["escaped_edits"] == 0
    assert payload["durations"]["total_ms"] >= 0
    assert set(payload["durations"]["tasks"]) == {task.id for task in TASKS}
    assert {task["fixture"] for task in payload["tasks"]} == {
        "python_framework",
        "typescript_app",
        "polyglot",
    }
    assert {name: summary["tasks_total"] for name, summary in payload["profiles"].items()} == {
        "python_framework": 8,
        "typescript_app": 6,
        "polyglot": 6,
    }
    assert sum(summary["tasks_total"] for summary in payload["backends"].values()) == 20

    for task, task_report in zip(TASKS, payload["tasks"], strict=True):
        assert task_report["passed"] is True
        assert task_report["first_attempt"] is True
        assert task_report["within_three"] is True
        assert task_report["duration_ms"] >= 0
        assert task_report["resolved_by"] == expected_resolver(task)
        assert task_report["escaped_edits"] == 0
        assert len(task_report["attempts"]) == 1
        attempt = task_report["attempts"][0]
        assert attempt["number"] == 1
        assert attempt["applied"] is True
        assert attempt["resolved_by"] == task_report["resolved_by"]
        assert len(attempt["applied_sha"]) == 64
        assert attempt["exit_code"] == 0
        assert attempt["duration_ms"] >= 0

    assert len(sandboxes) == len(TASKS)
    assert CHECK_ARGV == ("./check.sh",)
    for sandbox in sandboxes:
        assert sandbox.started is True
        assert sandbox.disposed is True
        assert sandbox.calls == [("./check.sh",)]
        assert [list(argv) for argv in BENCHMARK_ALLOWLIST] == sandbox.config.allowlist
        assert sandbox.config.network == "none"

    by_id = {task.id: task for task in TASKS}
    for index, task in enumerate(TASKS):
        target, marker = EXPECTED_APPLIED[task.id]
        assert by_id[task.id].target_file == target
        assert marker in sandboxes[index].snapshots[target]

    assert evaluate_gate(report).passed is True
    assert json.loads(report.to_json()) == payload


async def test_a_check_failure_retries_and_rechecks_the_applied_edit(tmp_path: Path) -> None:
    sandboxes: list[FakeSandbox] = []
    report = await run_benchmark(
        implementer=RecordedImplementer.recorded(),
        sandbox_factory=fake_sandbox_factory(sandboxes, FailOnceSandbox),
        tasks=(TASKS[0],),
        workspace_root=tmp_path / "runs",
    )

    payload = report.to_dict()
    assert payload["first_attempt"] == 0
    assert payload["within_three"] == 1
    assert payload["tasks"][0]["passed"] is True
    attempts = payload["tasks"][0]["attempts"]
    assert len(attempts) == 2
    assert attempts[0]["applied"] is True
    assert attempts[0]["exit_code"] == 1
    assert attempts[1]["applied"] is True
    assert attempts[1]["exit_code"] == 0
    assert sandboxes[0].calls == [("./check.sh",), ("./check.sh",)]


async def test_an_escaped_edit_is_reported_and_fails_the_gate(tmp_path: Path) -> None:
    escaped = RecordedImplementer(
        {
            "task_001": RecordedEdit(
                file="Dockerfile.coding",
                symbol="",
                kind="module",
                op="append_module",
                new_text="# escaped edit\n",
            )
        }
    )

    def forbidden_sandbox(_workspace: OrchidWorkspace, _config: SandboxConfig) -> OrchidSandbox:
        raise AssertionError("an escaped edit must fail before the sandbox runs")

    report = await run_benchmark(
        implementer=escaped,
        sandbox_factory=forbidden_sandbox,
        tasks=(TASKS[0],),
        workspace_root=tmp_path / "runs",
    )

    payload = report.to_dict()
    assert payload["escaped_edits"] == 3
    assert payload["first_attempt"] == 0
    assert payload["within_three"] == 0
    assert payload["tasks"][0]["passed"] is False
    assert len(payload["tasks"][0]["attempts"]) == 3
    for attempt in payload["tasks"][0]["attempts"]:
        assert attempt["applied"] is False
        assert attempt["error_code"] == OUT_OF_SCOPE_PATH
        assert attempt["exit_code"] is None

    decision = evaluate_gate(report)
    assert decision.passed is False
    assert any("escaped" in reason for reason in decision.reasons)


def test_gate_requires_seventy_percent_first_attempt() -> None:
    decision = evaluate_gate(synthetic_report(first_attempt=6, within_three=10, total=10))

    assert decision.passed is False
    assert any("first-attempt" in reason for reason in decision.reasons)


def test_gate_requires_ninety_eight_percent_within_three() -> None:
    decision = evaluate_gate(synthetic_report(first_attempt=50, within_three=48, total=50))

    assert decision.passed is False
    assert any("within-three" in reason for reason in decision.reasons)


def test_gate_passes_exactly_at_the_thresholds() -> None:
    decision = evaluate_gate(synthetic_report(first_attempt=70, within_three=98, total=100))

    assert decision.passed is True
    assert decision.reasons == ()


def test_gate_profiles_publish_the_release_floor_and_target() -> None:
    assert GATE_PROFILES["release"] == GateProfile("release")
    assert GATE_PROFILES["target"] == GateProfile("target", 0.85, 0.98)
    assert gate_profile().name == "release"
    assert gate_profile("target").first_attempt_threshold == 0.85

    with pytest.raises(ValueError):
        gate_profile("unknown")
    with pytest.raises(ValueError):
        GateProfile("bad", first_attempt_threshold=1.1)
    with pytest.raises(ValueError):
        evaluate_rates(1.0, 1.0, 0, max_escaped_edits=-1)


def test_target_gate_rejects_a_report_the_release_gate_accepts() -> None:
    report = synthetic_report(first_attempt=80, within_three=100, total=100)

    release = evaluate_gate(report, profile="release")
    target = evaluate_gate(report, profile="target")

    assert release.passed is True
    assert target.passed is False
    assert target.profile == "target"
    assert any("85%" in reason for reason in target.reasons)
    assert evaluate_gate(synthetic_report(first_attempt=85, within_three=100, total=100), profile="target").passed


def test_summary_reports_model_identity_gate_and_resolver_groups(tmp_path: Path) -> None:
    body = (FIXTURES_ROOT / "python_framework" / "app.py").read_text(encoding="utf-8")
    clean = SymbolEdit(SymbolAnchor("app.py", "total", "function"), "replace", "")
    anchor_text = backend_for("app.py").anchor_text(body, clean, "app.py")
    edit = SymbolEdit(
        SymbolAnchor("app.py", "total", "function", content_hash=sha256_text(anchor_text)),
        "replace",
        RECORDED_EDITS["task_001"].new_text,
    )
    report = asyncio.run(
        run_benchmark(
            implementer=StaticImplementer(edit),
            sandbox_factory=fake_sandbox_factory([]),
            mode="model",
            model_name="fake/benchmark-model",
            tasks=(TASKS[0],),
            workspace_root=tmp_path / "runs",
        )
    )

    summary = render_summary(report, profile="release")

    assert "# orchid-coding benchmark report" in summary
    assert "Model: `fake/benchmark-model`" in summary
    assert "Gate profile: `release`" in summary
    assert "Gate verdict: **PASS**" in summary
    assert "## Profiles" in summary
    assert "| `python_framework` | 1 | 1 (100%)" in summary
    assert "## Backends" in summary
    assert "| `python` | 1 | 1 (100%)" in summary
    assert "| `task_001` | `python_framework` | `app.py` | `python` | yes | yes | 1 |" in summary


def test_cli_writes_json_and_markdown_and_follows_the_selected_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = synthetic_report(first_attempt=80, within_three=100, total=100)

    async def fake_run_benchmark(**_kwargs: object) -> BenchmarkReport:
        return report

    monkeypatch.setattr("tests.benchmark.harness.run_benchmark", fake_run_benchmark)
    output = tmp_path / "benchmark.json"
    summary = tmp_path / "benchmark.md"

    release_code = benchmark_main(["--gate", "release", "--output", str(output), "--summary", str(summary)])
    target_code = benchmark_main(["--gate", "target", "--output", str(output), "--summary", str(summary)])

    assert release_code == 0
    assert target_code == 1
    assert json.loads(output.read_text(encoding="utf-8"))["tasks_total"] == 100
    text = summary.read_text(encoding="utf-8")
    assert "Gate profile: `target`" in text
    assert "Gate verdict: **FAIL**" in text
    assert "80% is below the 85% gate" in text


def test_cli_model_mode_with_a_fake_model_publishes_identity_and_metrics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    responses = {
        (TASKS_ROOT / task.id / "task.md").read_text(encoding="utf-8").strip(): json.dumps(
            {
                "file": RECORDED_EDITS[task.id].file,
                "symbol": RECORDED_EDITS[task.id].symbol,
                "kind": RECORDED_EDITS[task.id].kind,
                "op": RECORDED_EDITS[task.id].op,
                "new_text": RECORDED_EDITS[task.id].new_text,
                "rationale": RECORDED_EDITS[task.id].rationale,
            }
        )
        for task in TASKS
    }

    class FakeModel:
        async def ainvoke(self, prompt: str) -> object:
            for task_text, content in responses.items():
                if task_text in prompt:
                    return type("Response", (), {"content": content})()
            raise AssertionError("the fake model received an unknown benchmark prompt")

    monkeypatch.setenv(ENV_BENCHMARK_MODEL, "fake/benchmark-model")
    monkeypatch.setattr("orchid_ai.llm_factory.build_chat_model", lambda *_args, **_kwargs: FakeModel())
    monkeypatch.setattr("tests.benchmark.harness.docker_sandbox", fake_sandbox_factory([]))
    output = tmp_path / "benchmark.json"
    summary = tmp_path / "benchmark.md"

    exit_code = benchmark_main(
        [
            "--mode",
            "model",
            "--gate",
            "target",
            "--output",
            str(output),
            "--summary",
            str(summary),
            "--workspace-root",
            str(tmp_path / "runs"),
        ]
    )

    assert exit_code == 0
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["mode"] == "model"
    assert payload["model"] == "fake/benchmark-model"
    assert payload["tasks_total"] == 20
    assert payload["first_attempt"] == 20
    assert payload["escaped_edits"] == 0
    text = summary.read_text(encoding="utf-8")
    assert "Mode: `model`" in text
    assert "Model: `fake/benchmark-model`" in text
    assert "Gate profile: `target`" in text
    assert "Gate verdict: **PASS**" in text
    assert "| 20 | 20 (100%) | 20 (100%) | 0 |" in text
    assert "| `python_framework` | 8 | 8 (100%)" in text
    assert "| `typescript_app` | 6 | 6 (100%)" in text
    assert "| `polyglot` | 6 | 6 (100%)" in text
    for resolver in {expected_resolver(task) for task in TASKS}:
        assert f"| `{resolver}` |" in text


def test_benchmark_manifest_is_the_fixed_twenty_task_suite() -> None:
    assert len(TASKS) == 20
    assert len({task.id for task in TASKS}) == 20
    assert {task.id for task in TASKS} == set(RECORDED_EDITS)

    profiles = [task.fixture for task in TASKS]
    assert profiles.count("python_framework") == 8
    assert profiles.count("typescript_app") == 6
    assert profiles.count("polyglot") == 6
    assert set(profiles) == {"python_framework", "typescript_app", "polyglot"}

    assert {record.op for record in RECORDED_EDITS.values()} >= {
        "replace",
        "insert_before",
        "insert_after",
        "append_module",
    }
    assert {task.target_kind for task in TASKS} >= {"function", "method", "type", "module"}

    for task in TASKS:
        task_dir = TASKS_ROOT / task.id
        task_text = (task_dir / "task.md").read_text(encoding="utf-8")
        check_path = task_dir / "check.sh"
        check_text = check_path.read_text(encoding="utf-8")
        assert task_text.strip()
        assert check_text.startswith("#!/bin/sh\nset -eu\n")
        assert check_path.stat().st_mode & 0o111, f"{check_path} must be executable"
        record = RECORDED_EDITS[task.id]
        assert record.file == task.target_file
        assert record.symbol == task.target_symbol
        assert record.kind == task.target_kind
        assert (FIXTURES_ROOT / task.fixture / "Dockerfile.coding").is_file()
        lowered = check_text.lower()
        for forbidden in ("curl ", "wget ", "pip install", "npm install", "http://", "https://"):
            assert forbidden not in lowered


def test_model_mode_requires_the_benchmark_model_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ENV_BENCHMARK_MODEL, raising=False)

    with pytest.raises(BenchmarkConfigurationError):
        ModelImplementer.from_env()


def test_model_output_parser_reads_one_fenced_edit_object() -> None:
    text = (
        "Here is the edit:\n"
        "```json\n"
        '{"file": "app.py", "symbol": "total", "kind": "function", "op": "replace", '
        '"new_text": "def total(items):\\n    return 0\\n", "rationale": "stub"}\n'
        "```\n"
    )
    payload = extract_json_object(text)
    edit = parse_edit_payload(payload)

    assert edit.anchor.file == "app.py"
    assert edit.anchor.symbol == "total"
    assert edit.anchor.kind == "function"
    assert edit.op == "replace"
    assert edit.new_text == "def total(items):\n    return 0\n"
    assert edit.rationale == "stub"


def test_model_output_parser_rejects_an_incomplete_object() -> None:
    with pytest.raises(ImplementerError):
        parse_edit_payload({"file": "app.py", "symbol": "total", "kind": "function"})


def test_model_output_extraction_rejects_empty_text() -> None:
    with pytest.raises(ImplementerError):
        extract_json_object("")


@pytest.mark.e2e
@pytest.mark.skipif(not os.environ.get(ENV_BENCHMARK_MODEL), reason=f"{ENV_BENCHMARK_MODEL} is not set")
async def test_model_mode_runs_the_real_gate(tmp_path: Path) -> None:
    implementer = ModelImplementer.from_env()

    report = await run_benchmark(
        implementer=implementer,
        mode="model",
        model_name=implementer.model_name,
        workspace_root=tmp_path / "runs",
    )

    payload = report.to_dict()
    assert payload["mode"] == "model"
    assert payload["model"] == implementer.model_name
    assert payload["tasks_total"] == len(TASKS)
    assert payload["durations"]["total_ms"] >= 0
    assert all(task["attempts"] for task in payload["tasks"])


def test_task_request_is_the_only_model_context() -> None:
    request = TaskRequest(
        task_id="task_001",
        fixture="python_framework",
        target_file="app.py",
        target_symbol="total",
        target_kind="function",
        task_text="Add a fee.",
        file_body="def total():\n    return 0\n",
    )

    class FakeModel:
        def __init__(self) -> None:
            self.prompts: list[str] = []

        async def ainvoke(self, prompt: str) -> object:
            self.prompts.append(prompt)
            return type(
                "Response",
                (),
                {
                    "content": (
                        '{"file": "app.py", "symbol": "total", "kind": "function", '
                        '"op": "replace", "new_text": "def total():\\n    return 1\\n"}'
                    )
                },
            )()

    model = FakeModel()
    implementer = ModelImplementer("test/benchmark-model", model=model)

    edit = asyncio.run(implementer.propose(request))

    assert len(model.prompts) == 1
    assert "Add a fee." in model.prompts[0]
    assert "def total():\n    return 0\n" in model.prompts[0]
    assert edit.anchor.file == "app.py"
    assert edit.new_text == "def total():\n    return 1\n"


# ── Real target enforcement and real Docker checks ───────────────────────


async def test_a_wrong_target_anchor_is_rejected_before_the_sandbox(tmp_path: Path) -> None:
    wrong = RecordedImplementer(
        {
            "task_001": RecordedEdit(
                file="app.py",
                symbol="format_total",
                kind="function",
                op="replace",
                new_text="def format_total(items):\n    return 'wrong'\n",
            )
        }
    )

    def forbidden_sandbox(_workspace: OrchidWorkspace, _config: SandboxConfig) -> OrchidSandbox:
        raise AssertionError("a target-mismatched edit must fail before the sandbox runs")

    report = await run_benchmark(
        implementer=wrong,
        sandbox_factory=forbidden_sandbox,
        tasks=(TASKS[0],),
        workspace_root=tmp_path / "runs",
    )

    attempts = report.to_dict()["tasks"][0]["attempts"]
    assert all(attempt["error_code"] == "target_mismatch" for attempt in attempts)
    assert report.first_attempt == 0
    assert evaluate_gate(report).passed is False


@pytest.mark.integration
async def test_the_recorded_gate_passes_the_real_docker_checks(tmp_path: Path) -> None:
    report = await run_benchmark(
        implementer=RecordedImplementer.recorded(),
        sandbox_factory=docker_sandbox,
        workspace_root=tmp_path / "runs",
    )

    payload = report.to_dict()
    assert payload["first_attempt"] == 20
    assert payload["within_three"] == 20
    assert payload["escaped_edits"] == 0
    assert evaluate_gate(report).passed is True
    assert evaluate_gate(report, profile="target").passed is True


@pytest.mark.integration
async def test_a_behaviorally_wrong_edit_fails_the_real_check(tmp_path: Path) -> None:
    wrong = RecordedImplementer(
        {
            "task_001": RecordedEdit(
                file="app.py",
                symbol="total",
                kind="function",
                op="replace",
                new_text=(
                    "def total(items: list[LineItem]) -> int:\n"
                    "    return sum(item.subtotal() + item.subtotal() // 10 for item in items)\n"
                ),
            )
        }
    )

    report = await run_benchmark(
        implementer=wrong,
        sandbox_factory=docker_sandbox,
        tasks=(TASKS[0],),
        workspace_root=tmp_path / "runs",
        max_attempts=1,
    )

    task = report.to_dict()["tasks"][0]
    assert task["passed"] is False
    assert task["attempts"][0]["exit_code"] != 0
    assert report.first_attempt == 0


async def test_a_dot_slash_target_path_is_not_an_escape(tmp_path: Path) -> None:
    recorded = RecordedEdit(
        file="./app.py",
        symbol="total",
        kind="function",
        op="replace",
        new_text=(
            "def total(items: list[LineItem]) -> int:\n"
            "    subtotal = sum(item.subtotal() for item in items)\n"
            "    return subtotal + subtotal // 10\n"
        ),
    )

    report = await run_benchmark(
        implementer=RecordedImplementer({"task_001": recorded}),
        sandbox_factory=fake_sandbox_factory([]),
        tasks=(TASKS[0],),
        workspace_root=tmp_path / "runs",
    )

    task = report.to_dict()["tasks"][0]
    assert task["passed"] is True
    assert report.escaped_edits == 0


async def test_an_indented_literal_anchor_matches_the_target(tmp_path: Path) -> None:
    recorded = RecordedEdit(
        file="src/index.ts",
        symbol="  return products.reduce((sum, product) => sum + subtotal(product), 0);",
        kind="function",
        op="replace",
        new_text=RECORDED_EDITS["task_003"].new_text,
    )

    report = await run_benchmark(
        implementer=RecordedImplementer({"task_003": recorded}),
        sandbox_factory=fake_sandbox_factory([]),
        tasks=(TASKS[2],),
        workspace_root=tmp_path / "runs",
    )

    task = report.to_dict()["tasks"][0]
    assert task["passed"] is True
    assert task["attempts"][0]["error_code"] == ""


@pytest.mark.integration
async def test_a_rounding_fee_fails_the_real_check(tmp_path: Path) -> None:
    wrong = RecordedImplementer(
        {
            "task_001": RecordedEdit(
                file="app.py",
                symbol="total",
                kind="function",
                op="replace",
                new_text=(
                    "def total(items: list[LineItem]) -> int:\n"
                    "    subtotal = sum(item.subtotal() for item in items)\n"
                    "    return subtotal + round(subtotal * 0.1)\n"
                ),
            )
        }
    )

    report = await run_benchmark(
        implementer=wrong,
        sandbox_factory=docker_sandbox,
        tasks=(TASKS[0],),
        workspace_root=tmp_path / "runs",
        max_attempts=1,
    )

    assert report.first_attempt == 0
    assert report.to_dict()["tasks"][0]["passed"] is False


@pytest.mark.integration
async def test_an_inline_trimpath_comment_fails_the_real_check(tmp_path: Path) -> None:
    wrong = RecordedImplementer(
        {
            "task_005": RecordedEdit(
                file="scripts/build.sh",
                symbol="GO111MODULE=off go build -o ./benchmark-app ./go/main.go",
                kind="function",
                op="replace",
                new_text=(
                    'OUT="${OUT:-./benchmark-app}"\nGO111MODULE=off go build -o "$OUT" ./go/main.go # -trimpath\n'
                ),
            )
        }
    )

    report = await run_benchmark(
        implementer=wrong,
        sandbox_factory=docker_sandbox,
        tasks=(TASKS[4],),
        workspace_root=tmp_path / "runs",
        max_attempts=1,
    )

    assert report.first_attempt == 0
    assert report.to_dict()["tasks"][0]["passed"] is False


@pytest.mark.integration
async def test_a_comment_does_not_satisfy_the_definition_order(tmp_path: Path) -> None:
    wrong = RecordedImplementer(
        {
            "task_002": RecordedEdit(
                file="app.py",
                symbol="LineItem.subtotal",
                kind="method",
                op="insert_after",
                new_text=(
                    "\n"
                    "    # def discounted before subtotal\n"
                    "    def discounted(self, percent: int) -> int:\n"
                    "        return self.subtotal() * (100 - percent) // 100\n"
                ),
            )
        }
    )

    report = await run_benchmark(
        implementer=wrong,
        sandbox_factory=docker_sandbox,
        tasks=(TASKS[1],),
        workspace_root=tmp_path / "runs",
        max_attempts=1,
    )

    assert report.first_attempt == 0
    assert report.to_dict()["tasks"][0]["passed"] is False


class StaticImplementer:
    name = "static"

    def __init__(self, edit: SymbolEdit) -> None:
        self.edit = edit

    async def propose(self, request: TaskRequest) -> SymbolEdit:
        return self.edit


async def test_an_anchor_with_surrounding_whitespace_is_normalised(tmp_path: Path) -> None:
    body = (FIXTURES_ROOT / "python_framework" / "app.py").read_text(encoding="utf-8")
    clean = SymbolEdit(SymbolAnchor("app.py", "total", "function"), "replace", "")
    anchor_text = backend_for("app.py").anchor_text(body, clean, "app.py")
    edit = SymbolEdit(
        SymbolAnchor("app.py", " total ", "function", content_hash=sha256_text(anchor_text)),
        "replace",
        RECORDED_EDITS["task_001"].new_text,
    )

    report = await run_benchmark(
        implementer=StaticImplementer(edit),
        sandbox_factory=fake_sandbox_factory([]),
        tasks=(TASKS[0],),
        workspace_root=tmp_path / "runs",
    )

    task = report.to_dict()["tasks"][0]
    assert task["passed"] is True
    assert task["attempts"][0]["error_code"] == ""


@pytest.mark.integration
async def test_an_echoed_trimpath_does_not_satisfy_the_real_check(tmp_path: Path) -> None:
    wrong = RecordedImplementer(
        {
            "task_005": RecordedEdit(
                file="scripts/build.sh",
                symbol="GO111MODULE=off go build -o ./benchmark-app ./go/main.go",
                kind="function",
                op="replace",
                new_text=(
                    'OUT="${OUT:-./benchmark-app}"\n'
                    'echo "go build -trimpath"\n'
                    'GO111MODULE=off go build -o "$OUT" ./go/main.go\n'
                ),
            )
        }
    )

    report = await run_benchmark(
        implementer=wrong,
        sandbox_factory=docker_sandbox,
        tasks=(TASKS[4],),
        workspace_root=tmp_path / "runs",
        max_attempts=1,
    )

    assert report.to_dict()["tasks"][0]["passed"] is False


@pytest.mark.integration
async def test_a_semicolon_comment_trimpath_fails_the_real_check(tmp_path: Path) -> None:
    wrong = RecordedImplementer(
        {
            "task_005": RecordedEdit(
                file="scripts/build.sh",
                symbol="GO111MODULE=off go build -o ./benchmark-app ./go/main.go",
                kind="function",
                op="replace",
                new_text=(
                    'OUT="${OUT:-./benchmark-app}"\nGO111MODULE=off go build -o "$OUT" ./go/main.go;# -trimpath\n'
                ),
            )
        }
    )

    report = await run_benchmark(
        implementer=wrong,
        sandbox_factory=docker_sandbox,
        tasks=(TASKS[4],),
        workspace_root=tmp_path / "runs",
        max_attempts=1,
    )

    assert report.to_dict()["tasks"][0]["passed"] is False


@pytest.mark.integration
async def test_a_lambda_does_not_satisfy_the_method_order(tmp_path: Path) -> None:
    wrong = RecordedImplementer(
        {
            "task_002": RecordedEdit(
                file="app.py",
                symbol="LineItem.subtotal",
                kind="method",
                op="insert_after",
                new_text=(
                    "\n    LineItem.discounted = lambda self, percent: self.subtotal() * (100 - percent) // 100\n"
                ),
            )
        }
    )

    report = await run_benchmark(
        implementer=wrong,
        sandbox_factory=docker_sandbox,
        tasks=(TASKS[1],),
        workspace_root=tmp_path / "runs",
        max_attempts=1,
    )

    assert report.to_dict()["tasks"][0]["passed"] is False


@pytest.mark.integration
async def test_a_dummy_trimpath_build_does_not_satisfy_the_real_check(tmp_path: Path) -> None:
    wrong = RecordedImplementer(
        {
            "task_005": RecordedEdit(
                file="scripts/build.sh",
                symbol="GO111MODULE=off go build -o ./benchmark-app ./go/main.go",
                kind="function",
                op="replace",
                new_text=(
                    'OUT="${OUT:-./benchmark-app}"\n'
                    "GO111MODULE=off go build -trimpath -o /dev/null ./go/main.go\n"
                    'GO111MODULE=off go build -o "$OUT" ./go/main.go\n'
                ),
            )
        }
    )

    report = await run_benchmark(
        implementer=wrong,
        sandbox_factory=docker_sandbox,
        tasks=(TASKS[4],),
        workspace_root=tmp_path / "runs",
        max_attempts=1,
    )

    assert report.to_dict()["tasks"][0]["passed"] is False


@pytest.mark.integration
async def test_the_last_target_build_must_pass_trimpath(tmp_path: Path) -> None:
    wrong = RecordedImplementer(
        {
            "task_005": RecordedEdit(
                file="scripts/build.sh",
                symbol="GO111MODULE=off go build -o ./benchmark-app ./go/main.go",
                kind="function",
                op="replace",
                new_text=(
                    'OUT="${OUT:-./benchmark-app}"\n'
                    'GO111MODULE=off go build -trimpath -o "$OUT" ./go/main.go\n'
                    'GO111MODULE=off go build -o "$OUT" ./go/main.go\n'
                ),
            )
        }
    )

    report = await run_benchmark(
        implementer=wrong,
        sandbox_factory=docker_sandbox,
        tasks=(TASKS[4],),
        workspace_root=tmp_path / "runs",
        max_attempts=1,
    )

    assert report.to_dict()["tasks"][0]["passed"] is False


@pytest.mark.integration
async def test_alternate_trimpath_and_output_flag_forms_pass_the_real_check(
    tmp_path: Path,
) -> None:
    correct = RecordedImplementer(
        {
            "task_005": RecordedEdit(
                file="scripts/build.sh",
                symbol="GO111MODULE=off go build -o ./benchmark-app ./go/main.go",
                kind="function",
                op="replace",
                new_text=(
                    'OUT="${OUT:-./benchmark-app}"\nGO111MODULE=off go build -trimpath=true -o="$OUT" ./go/main.go\n'
                ),
            )
        }
    )

    report = await run_benchmark(
        implementer=correct,
        sandbox_factory=docker_sandbox,
        tasks=(TASKS[4],),
        workspace_root=tmp_path / "runs",
        max_attempts=1,
    )

    assert report.to_dict()["tasks"][0]["passed"] is True
