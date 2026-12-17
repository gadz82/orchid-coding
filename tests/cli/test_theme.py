"""Semantic CLI theme, colour controls and approval rendering tests."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from orchid_coding.cli.app import CliSurfaces, build_app
from orchid_coding.cli.approvals import InlineApprovals, render_request
from orchid_coding.cli.render import (
    render_diff,
    render_error,
    render_heading,
    render_markdown,
    render_metadata,
    render_prompt,
    render_repo_map,
    render_risk,
    render_status,
    render_success,
    render_warning,
)
from orchid_coding.cli.theme import RESET, TOKENS, paint, resolve_color_mode
from orchid_coding.edit.ir import SymbolAnchor, SymbolEdit
from orchid_coding.run.pause import CodingApprovalDecision, CodingApprovalRequest
from tests.cli.test_commands import (
    DIFF,
    FakeFacade,
    FakeSurfaces,
    make_loaded_config,
    make_report,
    make_result,
)

ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
RUNNER = CliRunner()


@pytest.fixture
def fake_facade() -> FakeFacade:
    return FakeFacade()


@pytest.fixture
def fake_surfaces(tmp_path: Path) -> FakeSurfaces:
    return FakeSurfaces(make_loaded_config(tmp_path))


EXPECTED_TOKENS = {
    "heading",
    "status_completed",
    "status_paused",
    "status_failed",
    "status_aborted",
    "warning",
    "error",
    "risk_low",
    "risk_medium",
    "risk_high",
    "diff_add",
    "diff_remove",
    "diff_context",
    "metadata",
    "prompt",
    "success",
}


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text)


class TTYStream:
    def __init__(self, tty: bool = True) -> None:
        self.tty = tty

    def isatty(self) -> bool:
        return self.tty


class BrokenStream:
    def isatty(self) -> bool:
        raise RuntimeError("stream unavailable")


class ColorFacade(FakeFacade):
    def __init__(self) -> None:
        super().__init__()
        self.feedback: list[tuple[str, str, str | None]] = []

    async def send_feedback(self, run_id: str, message: str, *, idempotency_key: str | None = None) -> None:
        self.feedback.append((run_id, message, idempotency_key))


def _surfaces(
    fake_surfaces: FakeSurfaces,
    *,
    stream: Any | None = None,
    env: dict[str, str] | None = None,
) -> CliSurfaces:
    return CliSurfaces(
        load_config=fake_surfaces.load_config,
        repo_map=fake_surfaces.repo_map,
        quota=fake_surfaces.quota,
        host_tools=fake_surfaces.host_tools,
        stream=lambda: stream if stream is not None else TTYStream(True),
        env=lambda: env or {},
    )


def _app(facade: FakeFacade, surfaces: CliSurfaces) -> Any:
    return build_app(lambda _config, _repository: facade, surfaces=surfaces)


# ── Token registry and theme ──────────────────────────────────


def test_token_registry_is_complete_accessible_and_non_colour_cued() -> None:
    assert set(TOKENS) == EXPECTED_TOKENS
    labels = set()
    for name, token in TOKENS.items():
        assert token.name == name
        assert token.ansi.startswith("\x1b[") and token.ansi.endswith("m")
        assert token.style == token.ansi
        params = [int(part) for part in token.ansi[2:-1].split(";") if part]
        assert params
        assert set(params) <= {1, 31, 32, 33, 34, 35, 36}
        assert any(code in {31, 32, 33, 34, 35, 36} for code in params)
        assert not any(code in {30, 37, 90, 91, 92, 93, 94, 95, 96, 97} for code in params)
        assert token.label.strip()
        assert token.symbol.strip()
        labels.add(token.label)

    assert {"completed", "paused", "failed", "aborted", "warning", "error", "low", "medium", "high"} <= labels
    assert {TOKENS[name].symbol for name in ("diff_add", "diff_remove", "diff_context")} == {"+", "-", "│"}
    assert TOKENS["status_completed"].label == "completed"
    assert TOKENS["risk_high"].symbol == "!!!"


def test_paint_preserves_plain_text_and_resets_each_line() -> None:
    assert paint("plain text", "heading", mode="plain") == "plain text"
    painted = paint("line one\n\nline two", "heading", mode="color")
    assert painted.startswith("\x1b[")
    assert painted.endswith(RESET)
    assert strip_ansi(painted) == "line one\n\nline two"
    assert "\n\n" in painted
    assert painted.count("\n") == 2
    with pytest.raises(ValueError):
        paint("x", "heading", mode="invalid")  # type: ignore[arg-type]
    with pytest.raises(KeyError):
        paint("x", "missing", mode="color")


@pytest.mark.parametrize(
    ("explicit", "stream", "env", "expected"),
    [
        ("always", TTYStream(False), {"NO_COLOR": "1"}, "color"),
        ("never", TTYStream(True), {}, "plain"),
        ("auto", TTYStream(True), {}, "color"),
        ("auto", TTYStream(True), {"NO_COLOR": "1"}, "plain"),
        ("auto", TTYStream(True), {"NO_COLOR": "anything"}, "plain"),
        ("auto", TTYStream(True), {"NO_COLOR": ""}, "color"),
        ("auto", TTYStream(False), {}, "plain"),
        ("auto", None, {}, "plain"),
        ("auto", object(), {}, "plain"),
        ("auto", BrokenStream(), {}, "plain"),
        ("AUTO", TTYStream(True), {}, "color"),
    ],
)
def test_resolve_color_mode_is_deterministic(explicit: str, stream: Any, env: dict[str, str], expected: str) -> None:
    assert resolve_color_mode(explicit, stream=stream, env=env) == expected


def test_resolve_color_mode_rejects_unknown_values() -> None:
    with pytest.raises(ValueError):
        resolve_color_mode("sometimes", stream=TTYStream(True), env={})


# ── Render helpers ────────────────────────────────────────────


def test_render_helpers_preserve_plain_information_and_add_colour() -> None:
    assert render_heading("Heading", mode="plain") == "Heading"
    assert strip_ansi(render_heading("Heading", mode="color")) == "Heading"
    assert "\x1b[" in render_heading("Heading", mode="color")

    status_plain = render_status("completed", mode="plain")
    assert status_plain == "status: completed ✓"
    assert strip_ansi(render_status("completed", mode="color")) == status_plain
    assert "\x1b[" in render_status("completed", mode="color")
    assert render_status("paused", mode="plain").startswith("status: paused")
    assert render_status("failed", mode="plain").startswith("status: failed")
    assert render_status("aborted", mode="plain").startswith("status: aborted")

    risk_plain = render_risk("high", mode="plain")
    assert risk_plain == "risk: high !!!"
    assert strip_ansi(render_risk("high", mode="color")) == risk_plain
    assert render_risk("low", mode="plain").startswith("risk: low")
    assert render_risk("medium", mode="plain").startswith("risk: medium")

    assert render_warning("careful", mode="plain") == "warning: careful"
    assert render_error("config_invalid", "bad", mode="plain") == "config_invalid: bad"
    assert render_metadata("key: value", mode="plain") == "key: value"
    assert render_prompt("[ask] ", mode="plain") == "[ask] "
    assert render_success("done", mode="plain") == "done"
    for rendered in (
        render_warning("careful", mode="color"),
        render_error("config_invalid", "bad", mode="color"),
        render_metadata("key: value", mode="color"),
        render_prompt("[ask] ", mode="color"),
        render_success("done", mode="color"),
    ):
        assert "\x1b[" in rendered
        assert strip_ansi(rendered) in {
            "warning: careful",
            "config_invalid: bad",
            "key: value",
            "[ask] ",
            "done",
        }


def test_diff_and_markdown_rendering_preserves_exact_lines_and_semantic_tokens() -> None:
    plain_diff = DIFF.rstrip()
    assert render_diff(plain_diff, mode="plain") == plain_diff
    colored = render_diff(plain_diff, mode="color")
    assert strip_ansi(colored) == plain_diff
    lines = colored.splitlines()
    assert lines[0].startswith("\x1b[") and "-value = 1" in lines[2]
    assert lines[3].startswith("\x1b[32m+value = 2")
    assert lines[2].startswith("\x1b[31m-value = 1")
    assert lines[1].startswith("\x1b[36m@@")  # context token

    edge = (
        "diff --git a/src/app.py b/src/app.py\n"
        "--- a/src/app.py\n"
        "+++ b/src/app.py\n"
        "@@ -1,2 +1,2 @@\n"
        "--- decrement\n"
        "+++ increment\n"
        " context"
    )
    assert render_diff(edge, mode="plain") == edge
    edge_lines = render_diff(edge, mode="color").splitlines()
    assert edge_lines[1].startswith("\x1b[36m--- a/src/app.py")
    assert edge_lines[2].startswith("\x1b[36m+++ b/src/app.py")
    assert edge_lines[4].startswith("\x1b[31m--- decrement")
    assert edge_lines[5].startswith("\x1b[32m+++ increment")
    assert strip_ansi("\n".join(edge_lines)) == edge

    markdown = make_report().markdown
    assert render_markdown(markdown, mode="plain") == markdown
    colored_markdown = render_markdown(markdown, mode="color")
    assert strip_ansi(colored_markdown) == markdown
    assert "\x1b[1;36m# Coding run run-1" in colored_markdown
    assert "\x1b[32m+value = 2" in colored_markdown

    repo_map = "# repo map\nsrc/app.py [python]"
    assert render_repo_map(repo_map, mode="plain") == repo_map
    colored_map = render_repo_map(repo_map, mode="color")
    assert strip_ansi(colored_map) == repo_map
    assert "\x1b[1;36m# repo map" in colored_map


# ── CLI colour controls, snapshots and JSON contracts ──────────


def test_cli_honours_color_auto_always_never_no_color_and_non_tty(
    tmp_path: Path, fake_facade: FakeFacade, fake_surfaces: FakeSurfaces
) -> None:
    tty_app = _app(fake_facade, _surfaces(fake_surfaces, stream=TTYStream(True), env={}))
    auto = RUNNER.invoke(tty_app, ["status", "run-1", "--color", "auto"], color=True)
    assert auto.exit_code == 0
    assert "\x1b[" in auto.output

    no_color_app = _app(
        fake_facade,
        _surfaces(fake_surfaces, stream=TTYStream(True), env={"NO_COLOR": "1"}),
    )
    no_color = RUNNER.invoke(no_color_app, ["status", "run-1", "--color", "auto"], color=True)
    assert no_color.exit_code == 0
    assert "\x1b[" not in no_color.output

    empty_no_color_app = _app(
        fake_facade,
        _surfaces(fake_surfaces, stream=TTYStream(True), env={"NO_COLOR": ""}),
    )
    assert "\x1b[" in RUNNER.invoke(empty_no_color_app, ["status", "run-1", "--color", "auto"], color=True).output

    non_tty_app = _app(fake_facade, _surfaces(fake_surfaces, stream=TTYStream(False), env={}))
    non_tty = RUNNER.invoke(non_tty_app, ["status", "run-1", "--color", "auto"], color=True)
    assert non_tty.exit_code == 0
    assert "\x1b[" not in non_tty.output

    never = RUNNER.invoke(tty_app, ["status", "run-1", "--color", "never"], color=True)
    assert "\x1b[" not in never.output

    always = RUNNER.invoke(
        _app(fake_facade, _surfaces(fake_surfaces, stream=TTYStream(False), env={"NO_COLOR": "1"})),
        ["status", "run-1", "--color", "always"],
        color=True,
    )
    assert "\x1b[" in always.output

    root_before = RUNNER.invoke(
        non_tty_app,
        ["--color", "always", "status", "run-1"],
        color=True,
    )
    assert root_before.exit_code == 0
    assert "\x1b[" in root_before.output


def test_cli_plain_snapshots_for_status_show_report_and_run_error(
    tmp_path: Path, fake_facade: FakeFacade, fake_surfaces: FakeSurfaces
) -> None:
    app = _app(fake_facade, _surfaces(fake_surfaces, stream=TTYStream(False), env={}))

    status = RUNNER.invoke(app, ["status", "run-1"])
    expected_status = "\n".join(
        [
            "run_id: run-1",
            "status: completed ✓",
            "branch: orchid-coding/run-1",
            f"base_sha: {'a' * 40}",
            f"head_sha: {'b' * 40}",
            "diff_stat: 1 file(s) changed, +1 -1",
        ]
    )
    assert status.exit_code == 0
    assert status.output.rstrip("\n") == expected_status

    fake_facade.status_result = make_result(diff=DIFF)
    shown = RUNNER.invoke(app, ["show", "run-1", "--diff"])
    assert shown.exit_code == 0
    assert shown.output.rstrip("\n") == expected_status + "\n" + DIFF.rstrip()

    report = RUNNER.invoke(app, ["report", "run-1"])
    assert report.exit_code == 0
    assert report.output.rstrip("\n") == make_report().markdown.rstrip("\n")

    missing_goal = RUNNER.invoke(app, ["run", "--config", "agents.yaml", "--color", "never"])
    assert missing_goal.exit_code == 2
    assert missing_goal.output.strip() == "config_invalid: run needs --goal or a non-empty --task-file"
    assert "\x1b[" not in missing_goal.output


def test_cli_color_always_on_status_show_report_and_errors_is_ansi_and_info_preserving(
    tmp_path: Path, fake_facade: FakeFacade, fake_surfaces: FakeSurfaces
) -> None:
    app = _app(fake_facade, _surfaces(fake_surfaces, stream=TTYStream(False), env={}))
    plain_status = RUNNER.invoke(app, ["status", "run-1"]).output
    colored_status = RUNNER.invoke(app, ["status", "run-1", "--color", "always"], color=True)
    assert colored_status.exit_code == 0
    assert "\x1b[" in colored_status.output
    assert strip_ansi(colored_status.output) == plain_status

    fake_facade.status_result = make_result(diff=DIFF)
    plain_show = RUNNER.invoke(app, ["show", "run-1", "--diff"]).output
    colored_show = RUNNER.invoke(app, ["show", "run-1", "--diff", "--color", "always"], color=True)
    assert colored_show.exit_code == 0
    assert "\x1b[" in colored_show.output
    assert strip_ansi(colored_show.output) == plain_show

    plain_report = RUNNER.invoke(app, ["report", "run-1"]).output
    colored_report = RUNNER.invoke(app, ["report", "run-1", "--color", "always"], color=True)
    assert colored_report.exit_code == 0
    assert "\x1b[" in colored_report.output
    assert strip_ansi(colored_report.output) == plain_report

    plain_error = RUNNER.invoke(app, ["run", "--config", "agents.yaml"]).output
    colored_error = RUNNER.invoke(app, ["run", "--config", "agents.yaml", "--color", "always"], color=True)
    assert colored_error.exit_code == 2
    assert colored_error.output.rstrip("\n").startswith("\x1b[")
    assert strip_ansi(colored_error.output) == plain_error
    assert "Traceback" not in colored_error.output


def test_cli_color_option_is_accepted_by_every_human_command(tmp_path: Path, fake_surfaces: FakeSurfaces) -> None:
    commands: list[list[str]] = [
        ["run", "--config", "agents.yaml", "--goal", "Fix"],
        ["status", "run-1"],
        ["show", "run-1", "--diff"],
        ["report", "run-1"],
        ["approve", "run-1"],
        ["reject", "run-1", "--feedback", "change it"],
        ["abort", "run-1"],
        ["feedback", "run-1", "steer"],
        ["map"],
        ["quota", "--window", "week"],
        ["memory", "list", "run-1", "--config", "agents.yaml"],
        ["memory", "approve", "run-1", "mem-1", "--config", "agents.yaml"],
        ["memory", "reject", "run-1", "mem-1", "--config", "agents.yaml"],
        ["memory", "--color", "always", "list", "run-1", "--config", "agents.yaml"],
        ["--color", "always", "memory", "list", "run-1", "--config", "agents.yaml"],
        ["host-tools", "list"],
        ["--color", "always", "host-tools", "list"],
        ["host-tools", "--color", "always", "list"],
    ]
    for command in commands:
        facade = ColorFacade()
        facade.memory_items = [
            {
                "id": "mem-1",
                "scope": "tenant",
                "status": "proposed",
                "statement": "Remember this.",
                "tenant_key": "tenant-a",
            }
        ]
        surfaces = _surfaces(fake_surfaces, stream=TTYStream(False), env={})
        always_args = command if "--color" in command else [*command, "--color", "always"]
        colored = RUNNER.invoke(_app(facade, surfaces), always_args, color=True)
        assert colored.exit_code == 0, (command, colored.output)
        assert "\x1b[" in colored.output, command

        never_args = [*command, "--color", "never"]
        plain = RUNNER.invoke(_app(facade, surfaces), never_args, color=True)
        assert plain.exit_code == 0, (command, plain.output)
        assert "\x1b[" not in plain.output, command


def test_cli_json_output_never_contains_ansi_even_with_color_always(
    tmp_path: Path, fake_surfaces: FakeSurfaces
) -> None:
    facade = ColorFacade()
    facade.memory_items = [
        {
            "id": "mem-1",
            "scope": "tenant",
            "status": "proposed",
            "statement": "Remember this.",
            "tenant_key": "tenant-a",
        }
    ]
    app = _app(facade, _surfaces(fake_surfaces, stream=TTYStream(True), env={}))

    cases = [
        (["run", "--config", "agents.yaml", "--goal", "Fix", "--json", "--color", "always"], "run"),
        (["status", "run-1", "--json", "--color", "always"], "status"),
        (["show", "run-1", "--diff", "--json", "--color", "always"], "show"),
        (["quota", "--json", "--color", "always"], "quota"),
        (["memory", "list", "run-1", "--config", "agents.yaml", "--json", "--color", "always"], "memory"),
        (["host-tools", "list", "--json", "--color", "always"], "host_tools"),
        (["report", "run-1", "--output", "json", "--color", "always"], "report"),
    ]
    for args, kind in cases:
        result = RUNNER.invoke(app, args, color=True)
        assert result.exit_code == 0, (kind, result.output)
        assert "\x1b[" not in result.output
        assert not ANSI_RE.search(result.output)
        payload = json.loads(result.output)
        if kind == "run":
            assert payload["run_id"] == "run-1"
            assert payload["status"] == "completed"
            assert "tasks" in payload
        elif kind == "status":
            assert payload["run_id"] == "run-1"
            assert payload["status"] == "completed"
        elif kind == "show":
            assert payload["diff"] == ""
        elif kind == "quota":
            assert payload[0]["model"] == "planner-model"
        elif kind == "memory":
            assert payload[0]["id"] == "mem-1"
        elif kind == "host_tools":
            assert payload[0]["name"] == "pytest"
        else:
            assert payload["run"]["id"] == "run-1"
            assert payload["diff"]["text"] == DIFF


def test_invalid_color_value_is_a_validation_error(
    tmp_path: Path, fake_facade: FakeFacade, fake_surfaces: FakeSurfaces
) -> None:
    app = _app(fake_facade, _surfaces(fake_surfaces))
    for args in (
        ["status", "run-1", "--color", "sometimes"],
        ["--color", "rainbow", "status", "run-1"],
        ["status", "run-1", "--color", ""],
        ["--color", "", "status", "run-1"],
    ):
        result = RUNNER.invoke(app, args, color=True)

        assert result.exit_code == 2, args
        assert "config_invalid" in result.output
        assert "--color" in result.output
        assert "\x1b[" not in result.output
        assert fake_facade.calls == []


def test_interactive_forwards_resolved_color_mode_to_repl(tmp_path: Path) -> None:
    seen: list[tuple[Path, str | None, str]] = []

    class FakeRepl:
        def __init__(self, workspace: Path, config_path: str | None = None, color_mode: str = "plain") -> None:
            self.workspace = workspace
            self.config_path = config_path
            self.color_mode = color_mode

        def run(self) -> int:
            return 0

    def factory(workspace: Path, config_path: str | None = None, color_mode: str = "plain") -> FakeRepl:
        seen.append((workspace, config_path, color_mode))
        return FakeRepl(workspace, config_path, color_mode)

    app = build_app(repl_factory=factory)
    explicit = RUNNER.invoke(app, ["interactive", "--workspace", str(tmp_path), "--color", "always"], color=True)
    assert explicit.exit_code == 0
    auto = RUNNER.invoke(app, ["interactive", "--workspace", str(tmp_path)], color=True)
    assert auto.exit_code == 0
    no_command = RUNNER.invoke(app, ["--workspace", str(tmp_path), "--color", "always"], color=True)
    assert no_command.exit_code == 0
    root_before = RUNNER.invoke(app, ["--color", "always", "interactive", "--workspace", str(tmp_path)], color=True)
    assert root_before.exit_code == 0
    assert seen == [
        (tmp_path, None, "color"),
        (tmp_path, None, "plain"),
        (tmp_path, None, "color"),
        (tmp_path, None, "color"),
    ]


def test_one_argument_repl_factory_remains_compatible(tmp_path: Path) -> None:
    seen: list[Path] = []

    class FakeRepl:
        def __init__(self, workspace: Path) -> None:
            self.workspace = workspace

        def run(self) -> int:
            return 0

    result = RUNNER.invoke(
        build_app(repl_factory=lambda workspace: seen.append(workspace) or FakeRepl(workspace)),
        ["interactive", "--workspace", str(tmp_path), "--color", "always"],
        color=True,
    )
    assert result.exit_code == 0
    assert seen == [tmp_path]


# ── Approval rendering and controlled responses ───────────────


def _approval_request() -> CodingApprovalRequest:
    return CodingApprovalRequest(
        run_id="run-1",
        task_id="task-1",
        kind="edit",
        summary="apply the parser fix",
        diff=DIFF,
        risk="high",
        edits=(
            SymbolEdit(
                anchor=SymbolAnchor(file="src/app.py", symbol="main", kind="function"),
                op="replace",
                new_text="def main():\n    return 2\n",
                rationale="keep the helper",
            ),
        ),
    )


def test_approval_rendering_has_all_required_information_in_plain_and_colour() -> None:
    request = _approval_request()
    plain = render_request(request)
    colored = render_request(request, mode="color")

    for required in (
        "approval required: edit",
        "task: task-1",
        "risk: high",
        "summary: apply the parser fix",
        "edits:",
        "- src/app.py: replace main (function)",
        "rationale: keep the helper",
        "proposed diff:",
        "+value = 2",
        "-value = 1",
    ):
        assert required in plain
        assert required in strip_ansi(colored)
    assert "\x1b[" in colored
    assert strip_ansi(colored) == plain
    assert TOKENS["risk_high"].label == "high"


@pytest.mark.asyncio
async def test_inline_approvals_q_leaves_the_run_paused() -> None:
    requests: list[str] = []
    output: list[str] = []

    class Facade:
        async def resume(self, run_id: str, decision: CodingApprovalDecision) -> Any:
            raise AssertionError("q must not resume")

    approvals = InlineApprovals(
        None,  # type: ignore[arg-type]
        output=output.append,
        prompt=lambda prompt: requests.append(prompt) or "q",
        color_mode="plain",
    )
    result = await approvals.handle(Facade(), "run-1", _approval_request())  # type: ignore[arg-type]

    assert result is None
    assert "approval required: edit" in "\n".join(output)
    assert "risk: high" in "\n".join(output)
    assert "summary: apply the parser fix" in "\n".join(output)
    assert requests and "approval:" in requests[0]
    assert "a" in requests[0] and "r" in requests[0] and "e" in requests[0] and "q" in requests[0]
    assert "the run stays paused" in "\n".join(output)


def test_cli_theme_has_no_new_runtime_dependency_import() -> None:
    import ast

    package_root = Path(__file__).resolve().parents[2]
    for relative in (
        "src/orchid_coding/cli/theme.py",
        "src/orchid_coding/cli/render.py",
    ):
        tree = ast.parse((package_root / relative).read_text(encoding="utf-8"))
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        assert "rich" not in imported
        assert "prompt_toolkit" not in imported
        assert "orchid_cli" not in imported
        assert "orchid_api" not in imported
