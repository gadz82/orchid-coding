"""REPL discoverability, validation, prompt prefixes and readline completion."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from orchid_coding.cli.app import build_app
from orchid_coding.cli.repl import (
    KNOWN_COMMANDS,
    SLASH_HELP,
    CodingRepl,
    ReadlineCompletion,
    complete_line,
    configure_readline_completion,
    make_readline_completer,
    prompt_prefix,
    slash_help_text,
    suggest_command,
)
from tests.cli.test_repl import (
    FakeAsk,
    FakeFacade,
    FakeStore,
    _harness,
    _paused_facade,
)

ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text)


class TTYStream:
    def __init__(self, tty: bool = True) -> None:
        self.tty = tty

    def isatty(self) -> bool:
        return self.tty


class BrokenStream:
    def isatty(self) -> bool:
        raise RuntimeError("stream broken")


class FakeReadline:
    def __init__(self, *, previous_completer: Any = None, previous_delims: str = " \t\n`~!@#$") -> None:
        self.completer = previous_completer
        self.delims = previous_delims
        self.calls: list[tuple[str, Any]] = []
        self.fail_on: str | None = None

    def get_completer(self) -> Any:
        return self.completer

    def set_completer(self, completer: Any) -> None:
        self.calls.append(("set_completer", completer))
        if self.fail_on == "set_completer":
            raise RuntimeError("cannot set completer")
        self.completer = completer

    def get_completer_delims(self) -> str:
        return self.delims

    def set_completer_delims(self, delims: str) -> None:
        self.calls.append(("set_completer_delims", delims))
        if self.fail_on == "set_completer_delims":
            raise RuntimeError("cannot set delims")
        self.delims = delims

    def parse_and_bind(self, binding: str) -> None:
        self.calls.append(("parse_and_bind", binding))
        if self.fail_on == "parse_and_bind":
            raise RuntimeError("cannot bind")

    def complete_from_line(self, line: str) -> list[str]:
        """Simulate Python readline: pass only the word after the last delimiter."""

        index = max((line.rfind(delim) for delim in self.delims), default=-1) + 1
        word = line[index:]
        matches: list[str] = []
        state = 0
        while True:
            item = self.completer(word, state)
            if item is None:
                break
            matches.append(line[:index] + item)
            state += 1
        return matches


def _repo(tmp_path: Path) -> Path:
    repository = tmp_path / "repository"
    repository.mkdir()
    (repository / "README.md").write_text("readme\n", encoding="utf-8")
    (repository / "src" / "api").mkdir(parents=True)
    (repository / "src" / "app.py").write_text("def main():\n    return 1\n", encoding="utf-8")
    (repository / "src" / "api" / "users.py").write_text("def list_users():\n    return []\n", encoding="utf-8")
    (repository / ".git").mkdir()
    (repository / ".git" / "config").write_text("[core]\n", encoding="utf-8")
    (repository / "node_modules").mkdir()
    (repository / "node_modules" / "pkg.js").write_text("export {};\n", encoding="utf-8")
    return repository


# ── Contextual help ───────────────────────────────────────────


def test_help_overall_lists_every_command_with_usage_and_examples(tmp_path: Path) -> None:
    harness = _harness(tmp_path, ["/help", "/quit", "k"])

    assert harness.run() == 0
    text = harness.io.text
    assert "slash commands:" in text
    for command in KNOWN_COMMANDS:
        assert command in text
        assert SLASH_HELP[command].usage in text
        for example in SLASH_HELP[command].examples:
            assert example in text
    assert harness.facade.calls == []
    assert harness.ask.questions == []


@pytest.mark.parametrize("command", list(KNOWN_COMMANDS))
def test_contextual_help_for_every_slash_command(tmp_path: Path, command: str) -> None:
    harness = _harness(tmp_path, [f"/help {command}", "/quit", "k"])
    assert harness.run() == 0
    text = harness.io.text
    entry = SLASH_HELP[command]
    assert entry.summary in text
    assert f"usage: {entry.usage}" in text
    assert "examples:" in text
    for example in entry.examples:
        assert example in text
    assert harness.facade.calls == []
    assert harness.ask.questions == []


def test_contextual_help_accepts_command_without_leading_slash_and_colour(tmp_path: Path) -> None:
    repository = _repo(tmp_path)
    plain = _harness(tmp_path, ["/help task", "/quit", "k"], repository=repository)
    colored = _harness(tmp_path, ["/help /task", "/quit", "k"], repository=repository, color_mode="color")

    assert plain.run() == 0
    assert colored.run() == 0
    assert "usage: /task <goal>" in plain.io.text
    assert "/task Fix the parser" in plain.io.text
    assert "\x1b[" in colored.io.text
    visible = strip_ansi(colored.io.text)
    assert "usage: /task <goal>" in visible
    assert "/task Fix the parser" in visible


def test_help_unknown_command_lists_valid_commands_and_suggestion(tmp_path: Path) -> None:
    harness = _harness(tmp_path, ["/help /stat", "/help /qu", "/quit", "k"])

    assert harness.run() == 0
    text = harness.io.text
    assert "unknown command: /stat" in text
    assert "Known commands:" in text
    assert "/help" in text
    assert "Did you mean /status?" in text
    # /qu is ambiguous between /quota and /quit, so no suggestion is claimed.
    assert "Did you mean /quota?" not in text
    assert "Did you mean /quit?" not in text


def test_help_rejects_multiple_commands(tmp_path: Path) -> None:
    harness = _harness(tmp_path, ["/help /task /status", "/quit", "k"])

    assert harness.run() == 0
    text = harness.io.text
    assert "invalid_argument" in text
    assert "usage: /help [command]" in text


def test_slash_help_text_handles_all_and_unknown_commands_directly() -> None:
    all_text = slash_help_text()
    assert "slash commands:" in all_text
    for command in KNOWN_COMMANDS:
        assert command in all_text
    task = slash_help_text("/task")
    assert "usage: /task <goal>" in task
    assert "examples:" in task
    unknown = slash_help_text("/stat")
    assert "unknown command: /stat" in unknown
    assert "Did you mean /status?" in unknown


# ── Unknown commands, suggestions and validation ──────────────


def test_unknown_slash_command_is_clear_and_suggests_an_unambiguous_match(tmp_path: Path) -> None:
    harness = _harness(tmp_path, ["/stat", "/bogus", "/quit", "k"])

    assert harness.run() == 0
    text = harness.io.text
    assert "unknown command: /stat" in text
    assert "Did you mean /status?" in text
    assert f"Known commands: {', '.join(KNOWN_COMMANDS)}" in text
    assert "unknown command: /bogus" in text
    assert "Did you mean" not in text.split("unknown command: /bogus")[1].split("unknown command")[0]
    assert suggest_command("/stat") == "/status"
    assert suggest_command("/tas") == "/task"
    assert suggest_command("/qu") is None
    assert suggest_command("/bogus") is None
    assert harness.facade.calls == []
    assert harness.ask.questions == []


@pytest.mark.parametrize(
    ("line", "usage", "extra"),
    [
        ("/task", "usage: /task <goal>", "non-empty goal"),
        ("/status extra", "usage: /status", "takes no arguments"),
        ("/diff extra", "usage: /diff", "takes no arguments"),
        ("/approvals extra", "usage: /approvals", "takes no arguments"),
        ("/quota extra", "usage: /quota", "takes no arguments"),
        ("/workspace extra", "usage: /workspace", "takes no arguments"),
        ("/quit extra", "usage: /quit", "takes no arguments"),
        ("/model bogus", "usage: /model [planner|implementer|verifier]", "unknown model role"),
        ("/model planner extra", "usage: /model [planner|implementer|verifier]", "unknown model role"),
        ("/resume run-1 extra", "usage: /resume [run-id]", "one run id"),
        ("/resume", "usage: /resume [run-id]", "needs a run id"),
    ],
)
def test_invalid_slash_arguments_return_concise_stable_errors(
    tmp_path: Path, line: str, usage: str, extra: str
) -> None:
    harness = _harness(tmp_path, [line, "/quit", "k"])

    assert harness.run() == 0
    text = harness.io.text
    assert "invalid_argument" in text
    assert usage in text
    assert extra in text
    assert "Traceback" not in text
    assert harness.facade.calls == []
    assert harness.ask.questions == []


def test_model_role_argument_shows_only_that_role(tmp_path: Path) -> None:
    harness = _harness(tmp_path, ["/model planner", "/model implementer", "/quit", "k"])

    assert harness.run() == 0
    lines = [line for line in harness.io.lines if line.startswith(("planner:", "implementer:", "verifier:"))]
    assert any(line.startswith("planner:") for line in lines)
    assert any(line.startswith("implementer:") for line in lines)
    assert not any(line.startswith("verifier:") for line in lines)
    assert harness.facade.calls == []
    assert harness.ask.questions == []


def test_shell_escape_refusal_is_unchanged(tmp_path: Path) -> None:
    harness = _harness(tmp_path, ["!rm -rf /", "/quit", "k"])

    assert harness.run() == 0
    assert "shell escapes are not available" in harness.io.text
    assert "sandbox" in harness.io.text
    assert "host tool" in harness.io.text
    assert harness.facade.calls == []
    assert harness.ask.questions == []


# ── Prompt prefixes ───────────────────────────────────────────


def test_prompt_prefix_includes_lane_and_active_run() -> None:
    assert prompt_prefix("ask") == "[ask] "
    assert prompt_prefix("task") == "[task] "
    assert prompt_prefix("task", active_run_id="run-1") == "[task run-1] "
    assert prompt_prefix("ask", active_run_id="run-9") == "[ask run-9] "


def test_repl_prompt_uses_lane_and_active_run_during_a_paused_task(tmp_path: Path) -> None:
    facade = _paused_facade()
    harness = _harness(tmp_path, ["/status", "/resume run-1", "q", "/quit", "k"], facade=facade)

    assert harness.run() == 0
    assert harness.io.prompts[0] == "[ask] "
    assert any(prompt == "[task run-1] " for prompt in harness.io.prompts)
    assert any(prompt.startswith("[task run-1]") for prompt in harness.io.prompts)


# ── Readline completion ───────────────────────────────────────


def test_readline_completion_configures_only_for_available_tty_and_restores(tmp_path: Path) -> None:
    repository = _repo(tmp_path)
    fake = FakeReadline(previous_completer="old", previous_delims="old-delims")

    non_tty = configure_readline_completion(fake, stream=TTYStream(False), workspace=repository)
    assert non_tty is None
    assert fake.calls == []
    assert fake.completer == "old"

    broken = configure_readline_completion(fake, stream=BrokenStream(), workspace=repository)
    assert broken is None
    assert fake.calls == []
    assert configure_readline_completion(None, stream=TTYStream(True), workspace=repository) is None
    assert configure_readline_completion(False, stream=TTYStream(True), workspace=repository) is None

    handle = configure_readline_completion(fake, stream=TTYStream(True), workspace=repository)
    assert isinstance(handle, ReadlineCompletion)
    assert handle.active is True
    assert callable(fake.completer)
    assert ("set_completer", "old") in fake.calls or fake.completer != "old"
    assert fake.delims == "\t\n"
    assert ("parse_and_bind", "tab: complete") in fake.calls
    assert fake.complete_from_line("/model im") == ["/model implementer"]
    assert fake.complete_from_line("/model ") == [
        "/model planner",
        "/model implementer",
        "/model verifier",
    ]
    assert fake.complete_from_line("/help ta") == ["/help /task"]
    assert fake.complete_from_line("/task Fix src/app") == ["/task Fix src/app.py"]

    calls_before = len(fake.calls)
    handle.restore()
    assert handle.active is False
    assert fake.completer == "old"
    assert fake.delims == "old-delims"
    handle.restore()  # idempotent
    assert len(fake.calls) == calls_before + 2


def test_readline_completion_failure_rolls_back_and_skips(tmp_path: Path) -> None:
    repository = _repo(tmp_path)
    for failing_stage, previous_completer in (
        ("set_completer", "old"),
        ("set_completer_delims", "old"),
        ("parse_and_bind", "old"),
        ("set_completer_delims", None),
        ("parse_and_bind", None),
    ):
        fake = FakeReadline(
            previous_completer=previous_completer,
            previous_delims="old-delims",
        )
        fake.fail_on = failing_stage
        assert configure_readline_completion(fake, stdin=TTYStream(True), workspace=repository) is None
        assert fake.completer == previous_completer
        assert fake.delims == "old-delims"

    class MissingCompleter:
        def get_completer(self) -> Any:
            raise AssertionError("must not be called")

    assert configure_readline_completion(MissingCompleter(), stream=TTYStream(True), workspace=repository) is None


def test_complete_line_covers_slash_commands_arguments_and_files(tmp_path: Path) -> None:
    repository = _repo(tmp_path)
    assert complete_line("/", workspace=repository) == list(KNOWN_COMMANDS)
    assert complete_line("/ta", workspace=repository) == ["/task"]
    assert complete_line("/help /st", workspace=repository) == ["/help /status"]
    assert complete_line("/help ta", workspace=repository) == ["/help /task"]
    assert complete_line("/help /T", workspace=repository) == ["/help /task"]
    assert complete_line("/model im", workspace=repository) == ["/model implementer"]
    assert complete_line("/model ", workspace=repository) == [
        "/model planner",
        "/model implementer",
        "/model verifier",
    ]
    assert complete_line(
        "/resume run",
        workspace=repository,
        run_ids=("run-1", "run-2"),
    ) == ["/resume run-1", "/resume run-2"]
    assert complete_line("/resume run-2", workspace=repository, run_ids=lambda: ("run-1",)) == []
    task_matches = complete_line("/task Fix src/a", workspace=repository)
    assert "/task Fix src/app.py" in task_matches
    assert all(".git" not in match and "node_modules" not in match for match in task_matches)
    ask_matches = complete_line("please read src/app", workspace=repository)
    assert ask_matches == ["please read src/app.py"]
    assert complete_line("", workspace=repository) == []
    assert complete_line("../secret", workspace=repository) == []
    assert complete_line("/status ", workspace=repository) == []


def test_readline_completer_returns_state_candidates(tmp_path: Path) -> None:
    repository = _repo(tmp_path)
    completer = make_readline_completer(workspace=repository)
    assert completer("/ta", 0) == "/task"
    assert completer("/ta", 1) is None
    assert completer("/help /ta", 0) == "/help /task"
    assert completer("", 0) is None


def test_readline_completer_recomputes_dynamic_sources_on_new_invocation(tmp_path: Path) -> None:
    repository = _repo(tmp_path)
    current: dict[str, tuple[str, ...]] = {"ids": ()}
    completer = make_readline_completer(workspace=repository, run_ids=lambda: current["ids"])

    assert completer("/resume ", 0) is None
    current["ids"] = ("run-1", "run-2")
    matches = []
    state = 0
    while True:
        item = completer("/resume ", state)
        if item is None:
            break
        matches.append(item)
        state += 1
    assert matches == ["/resume run-1", "/resume run-2"]
    current["ids"] = ("run-3",)
    assert completer("/resume ", 0) == "/resume run-3"
    assert completer("/resume ", 1) is None


def test_repl_skips_readline_for_scripted_input_and_restores_when_configured(tmp_path: Path) -> None:
    repository = _repo(tmp_path)
    fake = FakeReadline(previous_completer="old")
    scripted = _harness(
        tmp_path, ["/status", "/quit", "k"], repository=repository, readline_module=fake, stdin=TTYStream(True)
    )
    assert scripted.run() == 0
    assert fake.calls == []

    repl = CodingRepl(
        repository,
        home=tmp_path / "home",
        repository_resolver=lambda _path: repository,
        store=FakeStore(),
        facade=FakeFacade(),
        ask_responder=FakeAsk(),
        readline_module=fake,
        stdin=TTYStream(True),
    )
    # Default input is the builtin input; configure/restore work without reading a real terminal.
    repl._configure_readline()
    assert repl._readline_session is not None
    assert callable(fake.completer)
    repl._restore_readline()
    assert fake.completer == "old"


def test_cli_help_includes_usage_examples_and_colour_contract() -> None:
    runner = __import__("typer.testing", fromlist=["CliRunner"]).CliRunner()
    root = runner.invoke(build_app(), ["--help"])
    assert root.exit_code == 0, root.output
    root_output = strip_ansi(root.output)
    assert "--color" in root_output
    assert "Examples:" in root_output
    assert "interactive" in root_output

    run_help = runner.invoke(build_app(), ["run", "--help"])
    assert run_help.exit_code == 0, run_help.output
    run_output = strip_ansi(run_help.output)
    assert "Examples:" in run_output
    assert "orchid coding run --goal" in run_output
    assert "--color" in run_output
