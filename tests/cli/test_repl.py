"""The interactive REPL: lanes, configuration, approvals, editor and quit.

Every test injects a facade, a store, an ask responder and scripted input/output.
The editor and applier are fakes too, so no Docker, model or real coding database
is involved. The few tests that need a real configuration write YAML into
``tmp_path``; the LLM is never called because a run only starts in the runs that
inject a fake facade result.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar, Self

import pytest
from typer.testing import CliRunner

from orchid_coding.cli.app import build_app
from orchid_coding.cli.repl import CodingRepl, RepositoryAskResponder
from orchid_coding.edit.ir import EditResult, SymbolAnchor, SymbolEdit, sha256_text
from orchid_coding.facade import CodingFacadeError
from orchid_coding.run.pause import CodingApprovalDecision, CodingApprovalRequest
from orchid_coding.run.session import CodingRunResult
from orchid_coding.run.task import CodingTaskSpec
from orchid_coding.store.base import CodingEdit, CodingRun, CodingSession

BASE_SHA = "a" * 40
HEAD_SHA = "b" * 40
DIFF = "diff --git a/src/app.py b/src/app.py\n@@ -1 +1 @@\n-value = 1\n+value = 2\n"
RUN_WORKSPACE = "run-workspace"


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


def _now() -> str:
    return datetime.now(UTC).isoformat()


class Scripted:
    """Scripted terminal: one input queue and one output capture."""

    def __init__(self, inputs: list[str]) -> None:
        self.inputs = list(inputs)
        self.prompts: list[str] = []
        self.lines: list[str] = []

    def input(self, prompt: str) -> str:
        self.prompts.append(prompt)
        if not self.inputs:
            raise EOFError
        return self.inputs.pop(0)

    def output(self, line: str) -> None:
        self.lines.append(line)

    @property
    def text(self) -> str:
        return "\n".join(self.lines)


class FakeStore:
    """A store stand-in that records sessions, edits and seeded runs."""

    def __init__(self) -> None:
        self.path = ":memory:"
        self.open_count = 0
        self.close_count = 0
        self.sessions: list[CodingSession] = []
        self.session_updates: list[CodingSession] = []
        self.sessions_by_id: dict[str, CodingSession] = {}
        self.edits: list[CodingEdit] = []
        self.runs: dict[str, CodingRun] = {}

    async def open(self) -> None:
        self.open_count += 1

    async def close(self) -> None:
        self.close_count += 1

    async def create_session(self, session: CodingSession) -> CodingSession:
        self.sessions.append(session)
        self.sessions_by_id[session.id] = session
        return session

    async def update_session(self, session: CodingSession) -> CodingSession:
        self.session_updates.append(session)
        self.sessions_by_id[session.id] = session
        return session

    async def get_run(self, run_id: str) -> CodingRun | None:
        return self.runs.get(run_id)

    async def record_edit(self, edit: CodingEdit) -> CodingEdit:
        self.edits.append(edit)
        return edit

    def latest_session(self) -> CodingSession:
        assert self.sessions
        return self.sessions_by_id[self.sessions[0].id]


class FakeApprovals:
    def __init__(self, result: CodingRunResult | None = None) -> None:
        self.result = result
        self.calls: list[tuple[str, CodingApprovalRequest]] = []

    async def handle(
        self, facade: Any, run_id: str, request: CodingApprovalRequest, *, workspace_path: Any = None
    ) -> Any:
        self.calls.append((run_id, request))
        return self.result


class FakeAsk:
    def __init__(self, answer: str = "read-only answer") -> None:
        self.answer_text = answer
        self.questions: list[str] = []

    async def answer(self, question: str) -> str:
        self.questions.append(question)
        return self.answer_text


class FakeFacade:
    """A strict facade stand-in that records every call."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.specs: list[CodingTaskSpec] = []
        self.decisions: list[CodingApprovalDecision] = []
        self.run_ids: list[str] = []
        self.feedbacks: list[tuple[str, str]] = []
        self.result = make_result()
        self.status_result = self.result
        self.resume_result = make_result()
        self.pending: CodingApprovalRequest | None = None
        self.run_error: Exception | None = None
        self.resume_error: Exception | None = None
        self.entered = 0
        self.exited = 0
        self.aborted = 0

    async def __aenter__(self) -> Self:
        self.entered += 1
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.exited += 1

    async def run(self, spec: CodingTaskSpec) -> CodingRunResult:
        self.calls.append("run")
        self.specs.append(spec)
        if self.run_error is not None:
            raise self.run_error
        return self.result

    async def status(self, run_id: str) -> CodingRunResult:
        self.calls.append("status")
        self.run_ids.append(run_id)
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
        self.aborted += 1


class MissingRunFacade(FakeFacade):
    async def pending_approval(self, run_id: str) -> CodingApprovalRequest | None:
        self.calls.append("pending_approval")
        raise CodingFacadeError("run_not_found", f"run {run_id} was not found")


class TransitionFacade(FakeFacade):
    def __init__(self, statuses: list[CodingRunResult]) -> None:
        super().__init__()
        self.statuses = list(statuses)

    async def status(self, run_id: str) -> CodingRunResult:
        self.calls.append("status")
        self.run_ids.append(run_id)
        if len(self.statuses) > 1:
            return self.statuses.pop(0)
        return self.statuses[0]


class FeedbackFacade(FakeFacade):
    async def send_feedback(self, run_id: str, text: str) -> None:
        self.calls.append("send_feedback")
        self.feedbacks.append((run_id, text))


class LiveProgressFacade(FeedbackFacade):
    """Active-run facade with a deterministic watch/event seam."""

    def __init__(self, *, paused: bool = False) -> None:
        super().__init__()
        self.paused = paused
        self.watch_afters: list[int] = []
        self.phase = 0
        self.first_result = make_result(status="paused", approval_id="approval-1") if paused else make_result()
        self.resume_result = make_result(status="completed")
        self.status_result = self.first_result
        self._release = asyncio.Event()
        self.first_events = [
            {"run_id": "run-1", "seq": 1, "type": "run.started", "timestamp": _now(), "payload": {"status": "running"}},
            {
                "run_id": "run-1",
                "seq": 2,
                "type": "run.paused" if paused else "task.started",
                "timestamp": _now(),
                "payload": (
                    {"status": "paused", "approval_id": "approval-1"}
                    if paused
                    else {"task_id": "task-1", "sequence": 1, "attempt": 1}
                ),
            },
        ]
        if not paused:
            self.first_events.append(
                {
                    "run_id": "run-1",
                    "seq": 3,
                    "type": "run.completed",
                    "timestamp": _now(),
                    "payload": {"status": "completed"},
                }
            )
        self.resume_events = [
            {"run_id": "run-1", "seq": 3, "type": "run.resumed", "timestamp": _now(), "payload": {"status": "running"}},
            {
                "run_id": "run-1",
                "seq": 4,
                "type": "run.completed",
                "timestamp": _now(),
                "payload": {"status": "completed"},
            },
        ]

    def _phase_events(self) -> list[dict[str, Any]]:
        if self.paused:
            return self.first_events if self.phase == 0 else self.resume_events
        return self.first_events

    def start_run_task(self, spec: CodingTaskSpec) -> tuple[str, asyncio.Task[CodingRunResult]]:
        self.calls.append("start_run_task")
        self.specs.append(spec)

        async def work() -> CodingRunResult:
            if self.paused:
                return self.first_result
            await asyncio.wait_for(self._release.wait(), timeout=1.0)
            return self.first_result

        return "run-1", asyncio.create_task(work())

    async def send_feedback(self, run_id: str, text: str) -> None:
        await super().send_feedback(run_id, text)
        self._release.set()

    async def watch_events(self, run_id: str, *, after: int = 0, poll_interval: float = 0.25, sleep: Any = None) -> Any:
        del poll_interval, sleep
        self.watch_afters.append(after)
        for item in self._phase_events():
            if item["seq"] > after:
                yield item

    async def run_events(self, run_id: str, *, after: int = 0, limit: int | None = None) -> list[dict[str, Any]]:
        del limit
        return [item for item in self._phase_events() if item["seq"] > after]

    async def resume(self, run_id: str, decision: CodingApprovalDecision) -> CodingRunResult:
        self.calls.append("resume")
        self.run_ids.append(run_id)
        self.decisions.append(decision)
        self.phase = 1
        await asyncio.sleep(0)
        self.status_result = self.resume_result
        return self.resume_result


class FakeApplier:
    def __init__(self) -> None:
        self.edits: list[SymbolEdit] = []

    def apply(self, edit: SymbolEdit) -> EditResult:
        self.edits.append(edit)
        return EditResult(
            ok=True,
            file=edit.anchor.file,
            symbol=edit.anchor.symbol,
            resolved_by="fake",
            before_sha="1" * 64,
            applied_sha="2" * 64,
        )


@dataclass
class ReplHarness:
    repl: CodingRepl
    io: Scripted
    store: FakeStore
    facade: FakeFacade
    ask: FakeAsk
    repository: Path
    extras: dict[str, Any] = field(default_factory=dict)

    def run(self) -> int:
        return self.repl.run()


def _make_repo(tmp_path: Path, name: str = "repository") -> Path:
    repository = tmp_path / name
    repository.mkdir()
    (repository / "README.md").write_text("initial\n", encoding="utf-8")
    return repository


def _harness(
    tmp_path: Path,
    inputs: list[str],
    *,
    repository: Path | None = None,
    home: Path | None = None,
    facade: FakeFacade | None = None,
    store: FakeStore | None = None,
    ask: FakeAsk | None = None,
    repository_resolver: Any | None = None,
    **kwargs: Any,
) -> ReplHarness:
    repo = repository or _make_repo(tmp_path)
    home = home or (tmp_path / "home")
    home.mkdir(parents=True, exist_ok=True)
    io = Scripted(inputs)
    chosen_store = store or FakeStore()
    chosen_facade = facade or FakeFacade()
    chosen_ask = ask or FakeAsk()
    resolver = repository_resolver or (lambda _path: repo)
    repl = CodingRepl(
        repo,
        home=home,
        repository_resolver=resolver,
        store=chosen_store,
        facade=chosen_facade,
        ask_responder=chosen_ask,
        input_func=io.input,
        output=io.output,
        **kwargs,
    )
    return ReplHarness(repl=repl, io=io, store=chosen_store, facade=chosen_facade, ask=chosen_ask, repository=repo)


# ── Configuration and refusal ─────────────────────────────────


def test_the_launch_directory_is_the_target_and_a_session_is_persisted(tmp_path: Path) -> None:
    harness = _harness(tmp_path, ["/quit", "k"])

    assert harness.repl.repository == harness.repository
    assert harness.run() == 0
    assert harness.store.sessions
    session = harness.store.sessions[0]
    assert session.workspace == str(harness.repository)
    assert session.lane == "ask"
    assert "session " in harness.io.text


def test_built_in_defaults_are_printed_when_no_config_exists(tmp_path: Path) -> None:
    home = tmp_path / "home"
    harness = _harness(tmp_path, ["/quit", "k"], home=home)

    assert harness.run() == 0
    assert harness.repl.using_defaults is True
    assert "defaults: built-in defaults" in harness.io.text
    assert "repository:" in harness.io.text
    assert "(absent)" in harness.io.text
    assert "built-in role templates" in harness.io.text


def test_repository_config_overrides_the_user_layer_and_the_resolution_is_printed(tmp_path: Path) -> None:
    repository = _make_repo(tmp_path)
    home = tmp_path / "home"
    (home / ".orchid" / "coding").mkdir(parents=True)
    _write_repository_config(repository, tmp_path, editor="repo-editor")
    (home / ".orchid" / "coding" / "agents.yaml").write_text(
        "coding:\n  interactive:\n    editor: user-editor\n",
        encoding="utf-8",
    )
    harness = _harness(tmp_path, ["/quit", "k"], repository=repository, home=home)

    assert harness.run() == 0
    assert harness.repl.config is not None
    assert harness.repl.config.interactive.editor == "repo-editor"
    assert "editor=repo-editor" in harness.io.text
    assert "editor=user-editor" not in harness.io.text
    assert "(applied)" in harness.io.text


def test_interactive_explicit_config_is_authoritative_in_repl(tmp_path: Path) -> None:
    repository = _make_repo(tmp_path)
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    (home / ".orchid" / "coding").mkdir(parents=True, exist_ok=True)
    (home / ".orchid" / "coding" / "agents.yaml").write_text(
        "coding:\n  interactive:\n    editor: user-editor\n",
        encoding="utf-8",
    )
    explicit = tmp_path / "explicit.yaml"
    explicit.write_text(
        "\n".join(
            [
                "coding:",
                "  interactive:",
                "    editor: explicit-editor",
                "  workspace:",
                f"    repository: {repository}",
                "",
            ]
        ),
        encoding="utf-8",
    )
    harness = _harness(
        tmp_path,
        ["/quit", "k"],
        repository=repository,
        home=home,
        config_path=explicit,
    )

    assert harness.run() == 0
    assert harness.repl.config is not None
    assert harness.repl.config.interactive.editor == "explicit-editor"
    assert "editor=explicit-editor" in harness.io.text
    assert "user-editor" not in harness.io.text


def test_repl_forwards_explicit_config_path_to_facade(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import orchid_coding.cli.repl as repl_module

    repository = _make_repo(tmp_path)
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    explicit = tmp_path / "explicit.yaml"
    explicit.write_text(
        f"coding:\n  workspace:\n    repository: {repository}\n",
        encoding="utf-8",
    )
    seen: list[tuple[Path, Path | None, Path | None]] = []
    facade = FakeFacade()

    def capture(cls: Any, path: Any, *, repository: Any = None, home: Any = None) -> FakeFacade:
        seen.append((Path(path), repository, home))
        return facade

    monkeypatch.setattr(repl_module.OrchidCodingAgent, "from_config_path", classmethod(capture))
    io = Scripted(["/quit", "k"])
    store = FakeStore()
    repl = CodingRepl(
        repository,
        home=home,
        config_path=explicit,
        repository_resolver=lambda _path: repository,
        store=store,
        ask_responder=FakeAsk(),
        input_func=io.input,
        output=io.output,
    )

    assert repl.run() == 0
    assert seen == [(explicit, repository, home)]
    assert facade.entered == 1


def test_ask_lane_stays_available_when_no_model_is_configured(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repository = _make_repo(tmp_path)
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.delenv("ORCHID_CODING_MODEL", raising=False)
    io = Scripted(["where is main?", "/quit", "k"])
    store = FakeStore()
    ask = FakeAsk("deterministic answer")
    repl = CodingRepl(
        repository,
        home=home,
        repository_resolver=lambda _path: repository,
        store=store,
        ask_responder=ask,
        input_func=io.input,
        output=io.output,
    )

    assert repl.run() == 0
    assert "deterministic answer" in io.text
    assert "task lane unavailable (model_not_configured)" in io.text
    assert ask.questions == ["where is main?"]


def test_a_non_git_directory_is_refused_before_any_store_or_facade(tmp_path: Path) -> None:
    launch = tmp_path / "not-a-repository"
    launch.mkdir()
    io = Scripted([])
    store = FakeStore()
    facade = FakeFacade()
    repl = CodingRepl(
        launch,
        repository_resolver=lambda _path: None,
        store=store,
        facade=facade,
        ask_responder=FakeAsk(),
        input_func=io.input,
        output=io.output,
    )

    assert repl.run() == 2
    assert "not a git working tree" in io.text
    assert "git init" in io.text
    assert store.open_count == 0
    assert facade.entered == 0


# ── Ask and task boundary ─────────────────────────────────────


def test_the_ask_lane_reads_without_a_run_or_an_edit(tmp_path: Path) -> None:
    harness = _harness(tmp_path, ["where is the parser", "/quit", "k"])

    assert harness.run() == 0
    assert harness.ask.questions == ["where is the parser"]
    assert harness.facade.calls == []
    assert harness.store.edits == []
    assert "read-only answer" in harness.io.text


@pytest.mark.parametrize("message", ["run the tests", "fix this", "please implement pagination"])
def test_an_instruction_like_message_never_starts_a_run(tmp_path: Path, message: str) -> None:
    harness = _harness(tmp_path, [message, "/quit", "k"])

    assert harness.run() == 0
    assert harness.facade.calls == []
    assert harness.ask.questions == [message]
    assert "/task" in harness.io.text
    assert "ask lane only" in harness.io.text


def test_task_confirmation_shows_the_goal_and_diff_cap_and_no_is_final(tmp_path: Path) -> None:
    harness = _harness(tmp_path, ["/task Fix the parser", "n", "/quit", "k"])

    assert harness.run() == 0
    assert harness.facade.calls == []
    assert harness.ask.questions == []
    assert "goal: Fix the parser" in harness.io.text
    assert "acceptance:" in harness.io.text
    assert "diff cap: 600 lines" in harness.io.text
    assert "run not started" in harness.io.text


def test_task_confirmation_yes_starts_one_run_and_updates_the_session(tmp_path: Path) -> None:
    harness = _harness(tmp_path, ["/task Fix the parser", "y", "/quit", "k"])

    assert harness.run() == 0
    assert harness.facade.calls == ["run"]
    assert harness.facade.specs[0].goal == "Fix the parser"
    assert harness.ask.questions == []
    assert any("Start this coding run?" in prompt for prompt in harness.io.prompts)
    session = harness.store.latest_session()
    assert session.lane == "ask"
    assert session.current_run_id == "run-1"


# ── Inline approvals ──────────────────────────────────────────


def _paused_facade(*, with_edits: bool = False) -> FakeFacade:
    facade = FakeFacade()
    facade.result = make_result(status="paused", approval_id="approval-1")
    facade.pending = CodingApprovalRequest(
        run_id="run-1",
        task_id="task-1",
        kind="edit" if with_edits else "command",
        summary="the acceptance command needs approval",
        diff=DIFF,
        risk="high",
        edits=(
            (
                SymbolEdit(
                    anchor=SymbolAnchor(file="src/app.py", symbol="main", kind="function"),
                    op="replace",
                    new_text="def main():\n    return 1\n",
                    rationale="keep the helper",
                ),
            )
            if with_edits
            else ()
        ),
    )
    return facade


def _seed_run(store: FakeStore, workspace: Path, *, run_id: str = "run-1") -> None:
    store.runs[run_id] = CodingRun(
        id=run_id,
        goal="Fix the parser",
        status="paused",
        workspace_path=str(workspace),
        created_at=_now(),
        updated_at=_now(),
        branch=f"orchid-coding/{run_id}",
    )


def test_approve_renders_the_diff_and_risk_and_resumes(tmp_path: Path) -> None:
    facade = _paused_facade()
    harness = _harness(tmp_path, ["/task Fix", "y", "a", "/quit", "k"], facade=facade)

    assert harness.run() == 0
    assert facade.calls == ["run", "pending_approval", "resume"]
    assert facade.decisions[0] == CodingApprovalDecision(decision="approve")
    assert "risk: high" in harness.io.text
    assert "summary: the acceptance command needs approval" in harness.io.text
    assert "proposed diff:" in harness.io.text
    assert DIFF.rstrip() in harness.io.text
    assert "approval required: command" in harness.io.text


def test_approval_q_leaves_the_run_paused_and_keeps_the_request_visible(tmp_path: Path) -> None:
    facade = _paused_facade(with_edits=True)
    harness = _harness(tmp_path, ["/task Fix", "y", "q", "/quit", "k"], facade=facade)

    assert harness.run() == 0
    assert facade.calls == ["run", "pending_approval"]
    assert "approval required: edit" in harness.io.text
    assert "risk: high" in harness.io.text
    assert "summary: the acceptance command needs approval" in harness.io.text
    assert "edits:" in harness.io.text
    assert "src/app.py: replace main (function)" in harness.io.text
    assert "rationale: keep the helper" in harness.io.text
    assert DIFF.rstrip() in harness.io.text
    assert "the run stays paused" in harness.io.text


def test_reject_passes_feedback_to_the_decision(tmp_path: Path) -> None:
    facade = _paused_facade()
    harness = _harness(
        tmp_path,
        ["/task Fix", "y", "r", "use the existing helper", "/quit", "k"],
        facade=facade,
    )

    assert harness.run() == 0
    assert facade.decisions[0].decision == "reject"
    assert facade.decisions[0].feedback == "use the existing helper"


def test_edit_correction_is_applied_and_journalled_as_human(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EDITOR", "fake-editor")
    repository = _make_repo(tmp_path)
    (repository / "src").mkdir()
    original = "def main():\n    return 1\n"
    corrected = "def main():\n    return 2\n"
    (repository / "src" / "app.py").write_text(original, encoding="utf-8")
    facade = _paused_facade(with_edits=True)
    applier = FakeApplier()
    editor_calls: list[Path] = []

    def editor(_argv: tuple[str, ...], path: Path) -> int:
        editor_calls.append(path)
        assert path.read_text(encoding="utf-8") == original
        path.write_text(corrected, encoding="utf-8")
        return 0

    harness = _harness(
        tmp_path,
        ["/task Fix", "y", "e", "/quit", "k"],
        repository=repository,
        facade=facade,
        editor_runner=editor,
        applier_factory=lambda _workspace: applier,
    )
    _seed_run(harness.store, repository)

    assert harness.run() == 0
    assert len(editor_calls) == 1
    assert "edits:" in harness.io.text
    assert "src/app.py: replace main (function)" in harness.io.text
    assert "risk: high" in harness.io.text
    assert len(applier.edits) == 1
    applied = applier.edits[0]
    assert applied.anchor.file == "src/app.py"
    assert applied.anchor.kind == "module"
    assert applied.anchor.content_hash == sha256_text(original)
    assert applied.new_text == corrected
    assert facade.decisions[0].decision == "edit"
    assert facade.decisions[0].edits == (applied,)
    assert len(harness.store.edits) == 1
    journal = harness.store.edits[0]
    assert journal.author == "human"
    assert journal.path == "src/app.py"
    assert journal.before_hash == "1" * 64
    assert journal.after_hash == "2" * 64
    assert journal.task_id == "task-1"


def test_a_missing_editor_leaves_the_run_paused_and_never_discards_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = _make_repo(tmp_path)
    (repository / "src").mkdir()
    (repository / "src" / "app.py").write_text("def main():\n    return 1\n", encoding="utf-8")
    facade = _paused_facade(with_edits=True)
    harness = _harness(
        tmp_path,
        ["/task Fix", "y", "e", "/quit", "k"],
        repository=repository,
        facade=facade,
    )
    _seed_run(harness.store, repository)
    monkeypatch.delenv("EDITOR", raising=False)

    assert harness.run() == 0
    assert "resume" not in facade.calls
    assert facade.aborted == 0
    assert harness.store.edits == []
    assert "cannot open an editor" in harness.io.text
    assert "$EDITOR" in harness.io.text
    assert "stays paused" in harness.io.text
    assert "nothing was discarded" in harness.io.text


def test_repl_color_mode_styles_prompts_and_output_without_changing_plain_text(tmp_path: Path) -> None:
    repository = _make_repo(tmp_path)
    plain = _harness(tmp_path, ["/status", "/quit", "k"], repository=repository)
    colored = _harness(tmp_path, ["/status", "/quit", "k"], repository=repository, color_mode="color")

    assert plain.run() == 0
    assert colored.run() == 0
    assert all("\x1b[" not in prompt for prompt in plain.io.prompts)
    assert any("\x1b[" in prompt for prompt in colored.io.prompts)
    assert all("\x1b[" not in line for line in plain.io.lines)
    assert any("\x1b[" in line for line in colored.io.lines)

    import re

    ansi = re.compile(r"\x1b\[[0-9;]*m")
    session = re.compile(r"session:? [0-9a-f]{32}")
    normalized = [session.sub("session ID", ansi.sub("", line)) for line in colored.io.lines]
    expected = [session.sub("session ID", line) for line in plain.io.lines]
    assert normalized == expected
    assert [ansi.sub("", prompt) for prompt in colored.io.prompts] == plain.io.prompts


def test_repl_color_mode_renders_approval_with_semantic_cues(tmp_path: Path) -> None:
    facade = _paused_facade(with_edits=True)
    harness = _harness(
        tmp_path,
        ["/task Fix", "y", "q", "/quit", "k"],
        facade=facade,
        color_mode="color",
    )

    assert harness.run() == 0
    import re

    ansi = re.compile(r"\x1b\[[0-9;]*m")
    visible = ansi.sub("", harness.io.text)
    assert "\x1b[" in harness.io.text
    assert "approval required: edit" in visible
    assert "risk: high" in visible
    assert "summary: the acceptance command needs approval" in visible
    assert "src/app.py: replace main (function)" in visible
    assert "+value = 2" in visible
    assert facade.calls == ["run", "pending_approval"]


# ── Active-run feedback and quit ──────────────────────────────


def test_typed_text_steers_an_active_run_when_the_facade_supports_it(tmp_path: Path) -> None:
    facade = FeedbackFacade()
    facade.result = make_result(status="paused", approval_id="approval-1")
    facade.pending = None
    harness = _harness(
        tmp_path,
        ["/task Fix", "y", "use the existing helper", "/quit", "k"],
        facade=facade,
    )

    assert harness.run() == 0
    assert facade.calls.count("run") == 1
    assert facade.feedbacks == [("run-1", "use the existing helper")]


def test_an_unsupported_feedback_path_is_reported_not_dropped(tmp_path: Path) -> None:
    facade = _paused_facade()
    facade.pending = None
    harness = _harness(
        tmp_path,
        ["/task Fix", "y", "use the existing helper", "/quit", "k"],
        facade=facade,
    )

    assert harness.run() == 0
    assert facade.calls.count("run") == 1
    assert "live feedback is not supported" in harness.io.text
    assert "no second run" in harness.io.text


def test_quit_keeps_only_after_an_explicit_keep(tmp_path: Path) -> None:
    harness = _harness(tmp_path, ["/quit", "k"])

    assert harness.run() == 0
    assert "kept" in harness.io.text
    assert harness.store.session_updates == []


def test_quit_discard_marks_the_session_and_never_touches_the_run(tmp_path: Path) -> None:
    facade = _paused_facade()
    harness = _harness(tmp_path, ["/quit", "d"], facade=facade)

    assert harness.run() == 0
    session = harness.store.latest_session()
    assert session.lane == "discarded"
    assert session.current_run_id is None
    assert "discarded; runs and branches are kept" in harness.io.text
    assert facade.aborted == 0


def test_quit_does_not_assume_keep_or_discard(tmp_path: Path) -> None:
    harness = _harness(tmp_path, ["/quit", "maybe", "k"])

    assert harness.run() == 0
    assert "choose keep or discard explicitly" in harness.io.text
    assert sum("Keep this coding session?" in prompt for prompt in harness.io.prompts) == 2
    assert harness.store.latest_session().lane == "ask"


# ── Registry, shell escape and boundaries ─────────────────────


def test_slash_registry_recognises_every_documented_command(tmp_path: Path) -> None:
    harness = _harness(
        tmp_path,
        [
            "/status",
            "/diff",
            "/approvals",
            "/quota",
            "/workspace",
            "/model",
            "/resume",
            "/bogus",
            "/quit",
            "k",
        ],
    )

    assert harness.run() == 0
    text = harness.io.text
    assert "lane: ask" in text
    assert "no current run" in text
    assert "quota windows: 5h, week, month" in text
    assert "launch directory:" in text
    assert "planner: agent=planner" in text
    assert "usage: /resume" in text
    assert "unknown command: /bogus" in text
    assert (
        "Known commands: /task, /status, /diff, /approvals, /quota, /workspace, /model, /resume, /quit, /help" in text
    )
    assert harness.facade.calls == []


def test_a_host_shell_prefix_is_explained_and_never_executed(tmp_path: Path) -> None:
    harness = _harness(tmp_path, ["!rm -rf /", "/quit", "k"])

    assert harness.run() == 0
    assert harness.ask.questions == []
    assert harness.facade.calls == []
    assert "shell escapes are not available" in harness.io.text
    assert "sandbox" in harness.io.text
    assert "host tool" in harness.io.text


def test_the_repl_never_imports_the_host_cli(tmp_path: Path) -> None:
    package_root = Path(__file__).resolve().parents[2]
    environment = os.environ.copy()
    environment["PYTHONPATH"] = str(package_root / "src")
    code = (
        "import sys\n"
        "import orchid_coding.cli.repl\n"
        "assert 'orchid_cli' not in sys.modules, 'orchid_cli leaked into the REPL'\n"
        "assert 'orchid_api' not in sys.modules, 'orchid_api leaked into the REPL'\n"
    )

    completed = subprocess.run(
        [sys.executable, "-c", code],
        cwd=tmp_path,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 0, completed.stderr


# ── CLI seam ──────────────────────────────────────────────────


class FakeRepl:
    def __init__(self, workspace: Path) -> None:
        self.workspace = workspace

    def run(self) -> int:
        FakeRepl.seen.append(self.workspace)
        return 0

    seen: ClassVar[list[Path]] = []


def test_no_command_starts_the_repl_on_the_launch_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    FakeRepl.seen.clear()
    monkeypatch.chdir(tmp_path)
    app = build_app(repl_factory=FakeRepl)

    result = CliRunner().invoke(app, [])

    assert result.exit_code == 0
    assert FakeRepl.seen == [Path.cwd()]


def test_the_no_command_callback_does_not_change_existing_exit_codes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    facade = FakeFacade()
    facade.result = make_result(status="failed")
    repl_calls: list[Path] = []
    app = build_app(
        lambda _config, _repository: facade,
        repl_factory=lambda path: repl_calls.append(path) or FakeRepl(path),
    )

    result = CliRunner().invoke(app, ["run", "--config", "agents.yaml", "--goal", "Fix"])

    assert result.exit_code == 3
    assert repl_calls == []
    assert facade.calls == ["run"]


def test_the_interactive_command_uses_the_injected_repl_factory(tmp_path: Path) -> None:
    FakeRepl.seen.clear()
    app = build_app(repl_factory=FakeRepl)

    result = CliRunner().invoke(app, ["interactive", "--workspace", str(tmp_path)])

    assert result.exit_code == 0
    assert FakeRepl.seen == [tmp_path]


# ── Asking helper ─────────────────────────────────────────────


def test_the_default_ask_responder_is_read_only_and_names_symbols(tmp_path: Path) -> None:
    repository = tmp_path / "repo"
    repository.mkdir()
    (repository / "app.py").write_text("def main():\n    return 1\n", encoding="utf-8")
    responder = RepositoryAskResponder(repository, include=("**/*",), exclude=(".git/**",))

    import asyncio

    answer = asyncio.run(responder.answer("where is main?"))

    assert "app.py" in answer
    assert "main" in answer
    assert (repository / "app.py").read_text(encoding="utf-8") == "def main():\n    return 1\n"


def _write_repository_config(repository: Path, tmp_path: Path, *, editor: str) -> Path:
    config = repository / ".orchid-coding.yaml"
    config.write_text(
        "\n".join(
            [
                "agents:",
                "  planner: {description: Planner, prompt: Plan.}",
                "  implementer: {description: Implementer, prompt: Implement.}",
                "  verifier: {description: Verifier, prompt: Verify.}",
                "coding:",
                "  workspace:",
                f"    repository: {repository}",
                f"    worktree_root: {tmp_path / 'worktrees'}",
                "  roles:",
                "    planner: {agent: planner}",
                "    implementer: {agent: implementer}",
                "    verifier: {agent: verifier}",
                "  interactive:",
                f"    editor: {editor}",
                "  store:",
                f"    path: {tmp_path / 'coding.db'}",
                "",
            ]
        ),
        encoding="utf-8",
    )
    return config


def test_a_task_cannot_start_a_second_run_while_one_is_active(tmp_path: Path) -> None:
    facade = _paused_facade()
    facade.pending = None
    harness = _harness(
        tmp_path,
        ["/task Fix the parser", "y", "/task Fix something else", "/quit", "k"],
        facade=facade,
    )

    assert harness.run() == 0
    assert facade.calls.count("run") == 1
    assert [spec.goal for spec in facade.specs] == ["Fix the parser"]
    assert "a run is already active" in harness.io.text
    assert "A second run was not started" in harness.io.text


def test_an_editor_path_outside_the_worktree_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EDITOR", "fake-editor")
    repository = _make_repo(tmp_path)
    outside = tmp_path / "outside.py"
    outside.write_text("secret = 1\n", encoding="utf-8")
    facade = FakeFacade()
    facade.result = make_result(status="paused", approval_id="approval-1")
    facade.pending = CodingApprovalRequest(
        run_id="run-1",
        task_id="task-1",
        kind="edit",
        summary="escape the worktree",
        risk="high",
        edits=(
            SymbolEdit(
                anchor=SymbolAnchor(file="../outside.py", symbol="", kind="module"),
                op="replace",
                new_text="secret = 2\n",
            ),
        ),
    )
    editor_calls: list[Path] = []
    harness = _harness(
        tmp_path,
        ["/task Fix", "y", "e", "/quit", "k"],
        repository=repository,
        facade=facade,
        editor_runner=lambda _argv, path: editor_calls.append(path) or 0,
        applier_factory=lambda _workspace: FakeApplier(),
    )
    _seed_run(harness.store, repository)

    assert harness.run() == 0
    assert editor_calls == []
    assert "resume" not in facade.calls
    assert harness.store.edits == []
    assert outside.read_text(encoding="utf-8") == "secret = 1\n"
    assert "repository-relative" in harness.io.text


def test_resume_renders_a_pending_approval_for_an_explicit_run(tmp_path: Path) -> None:
    facade = _paused_facade()
    harness = _harness(tmp_path, ["/resume run-9", "a", "/quit", "k"], facade=facade)

    assert harness.run() == 0
    assert facade.calls == ["pending_approval", "pending_approval", "resume"]
    assert facade.run_ids[0] == "run-9"
    assert facade.decisions[0].decision == "approve"
    assert harness.store.latest_session().current_run_id == "run-1"


def test_reject_requires_non_blank_feedback(tmp_path: Path) -> None:
    facade = _paused_facade()
    harness = _harness(
        tmp_path,
        ["/task Fix", "y", "r", "", "use the existing helper", "/quit", "k"],
        facade=facade,
    )

    assert harness.run() == 0
    assert "reject needs feedback" in harness.io.text
    assert facade.decisions[0].decision == "reject"
    assert facade.decisions[0].feedback == "use the existing helper"


# ── Resume state and isolation ────────────────────────────────────────────


def _pending_request(run_id: str = "run-1") -> CodingApprovalRequest:
    return CodingApprovalRequest(
        run_id=run_id,
        task_id="task-1",
        kind="command",
        summary="approve the command",
        risk="high",
    )


def test_resume_pending_quit_keeps_the_run_active_and_blocks_a_second_task(
    tmp_path: Path,
) -> None:
    facade = FakeFacade()
    facade.pending = _pending_request()
    facade.status_result = make_result(status="paused")
    approvals = FakeApprovals(None)
    harness = _harness(
        tmp_path,
        ["/resume run-1", "/task Second", "y", "/quit", "k"],
        facade=facade,
        approvals=approvals,
    )

    assert harness.run() == 0
    assert "run" not in facade.calls
    assert "a run is already active" in harness.io.text
    assert approvals.calls
    assert harness.store.latest_session().current_run_id == "run-1"
    assert harness.store.latest_session().lane == "task"


def test_resume_a_running_run_blocks_a_second_task(tmp_path: Path) -> None:
    facade = FakeFacade()
    facade.pending = None
    facade.status_result = make_result(status="running")
    harness = _harness(
        tmp_path,
        ["/resume run-1", "/task Second", "y", "/quit", "k"],
        facade=facade,
    )

    assert harness.run() == 0
    assert "run" not in facade.calls
    assert "a run is already active" in harness.io.text
    assert harness.store.latest_session().current_run_id == "run-1"


def test_resume_an_unknown_run_does_not_change_the_session(tmp_path: Path) -> None:
    facade = MissingRunFacade()
    harness = _harness(tmp_path, ["/resume nope", "/quit", "k"], facade=facade)

    assert harness.run() == 0
    assert "resume failed (run_not_found)" in harness.io.text
    assert harness.store.latest_session().current_run_id is None
    assert harness.store.latest_session().lane == "ask"
    assert harness.store.session_updates == []


def test_quit_discard_keeps_the_row_and_clears_the_run(tmp_path: Path) -> None:
    facade = FakeFacade()
    facade.pending = None
    facade.status_result = make_result(status="running")
    harness = _harness(tmp_path, ["/resume run-1", "/quit", "d"], facade=facade)

    assert harness.run() == 0
    session = harness.store.latest_session()
    assert session.lane == "discarded"
    assert session.current_run_id is None
    assert harness.store.sessions


def test_status_releases_an_externally_completed_run(tmp_path: Path) -> None:
    facade = TransitionFacade([make_result(status="running"), make_result(status="completed")])
    harness = _harness(
        tmp_path,
        ["/resume run-1", "/status", "/task Second", "y", "/quit", "k"],
        facade=facade,
    )

    assert harness.run() == 0
    assert "task lane is free" in harness.io.text
    assert "run" in facade.calls
    assert [spec.goal for spec in facade.specs] == ["Second"]


def test_resume_a_completed_run_releases_the_active_state(tmp_path: Path) -> None:
    facade = TransitionFacade([make_result(status="running"), make_result(status="completed")])
    harness = _harness(
        tmp_path,
        ["/resume run-1", "/resume run-1", "/task Second", "y", "/quit", "k"],
        facade=facade,
    )

    assert harness.run() == 0
    assert "task lane is free" in harness.io.text
    assert [spec.goal for spec in facade.specs] == ["Second"]


def test_task_lane_streams_progress_while_feedback_is_delivered(tmp_path: Path) -> None:
    facade = LiveProgressFacade()
    harness = _harness(
        tmp_path,
        ["/task Fix", "y", "use the existing helper", "/quit", "k"],
        facade=facade,
    )
    assert harness.run() == 0
    assert facade.calls.count("start_run_task") == 1
    assert facade.feedbacks == [("run-1", "use the existing helper")]
    text = harness.io.text
    assert "task.started" in text
    assert "run.started" in text
    assert "run run-1: completed" in text
    assert "\x1b[" not in text


def test_task_lane_resume_restarts_progress_from_last_seen_cursor(tmp_path: Path) -> None:
    facade = LiveProgressFacade(paused=True)
    facade.pending = CodingApprovalRequest(
        run_id="run-1",
        task_id="task-1",
        kind="command",
        summary="the acceptance command needs approval",
        risk="high",
    )
    harness = _harness(tmp_path, ["/task Fix", "y", "a", "/quit", "k"], facade=facade)
    assert harness.run() == 0
    assert 2 in facade.watch_afters
    text = harness.io.text
    assert "run.paused" in text
    assert "run.resumed" in text
    assert "run run-1: completed" in text


class DelayedLiveProgressFacade(LiveProgressFacade):
    def __init__(self) -> None:
        super().__init__()
        self.ready = asyncio.Event()
        self.attempted = asyncio.Event()
        self.observed = asyncio.Event()
        self.watch_attempts = 0

    def start_run_task(self, spec: CodingTaskSpec) -> tuple[str, asyncio.Task[CodingRunResult]]:
        self.calls.append("start_run_task")
        self.specs.append(spec)

        async def work() -> CodingRunResult:
            await asyncio.wait_for(self.attempted.wait(), timeout=2.0)
            self.ready.set()
            await asyncio.wait_for(self.observed.wait(), timeout=2.0)
            await asyncio.wait_for(self._release.wait(), timeout=2.0)
            return self.first_result

        return "run-1", asyncio.create_task(work())

    async def watch_events(self, run_id: str, *, after: int = 0, poll_interval: float = 0.25, sleep: Any = None) -> Any:
        del poll_interval, sleep
        self.watch_afters.append(after)
        self.watch_attempts += 1
        if not self.ready.is_set():
            self.attempted.set()
            raise CodingFacadeError("run_not_found", "run row is not created yet")
        for item in self._phase_events():
            if item["seq"] > after:
                yield item
                if item["seq"] == 1:
                    self.observed.set()


class BrokenDrainLiveProgressFacade(LiveProgressFacade):
    async def run_events(self, run_id: str, *, after: int = 0, limit: int | None = None) -> Any:
        del after, limit

        async def stream() -> Any:
            raise RuntimeError("drain exploded")
            yield {}

        return stream()


def test_task_lane_progress_tolerates_row_readiness_and_never_warns(tmp_path: Path) -> None:
    facade = DelayedLiveProgressFacade()

    async def fast_sleep(delay: float) -> None:
        del delay
        await asyncio.sleep(0)

    harness = _harness(
        tmp_path,
        ["/task Fix", "y", "use the existing helper", "/quit", "k"],
        facade=facade,
        progress_poll_interval=0.001,
        progress_sleep=fast_sleep,
    )
    assert harness.run() == 0
    assert facade.watch_attempts > 1
    assert facade.feedbacks == [("run-1", "use the existing helper")]
    text = harness.io.text
    assert "progress unavailable" not in text
    assert "task.started" in text
    assert "run run-1: completed" in text
    assert text.index("task.started") < text.index("run run-1: completed")


def test_task_lane_broken_async_drain_does_not_change_session_outcome(tmp_path: Path) -> None:
    facade = BrokenDrainLiveProgressFacade()
    harness = _harness(
        tmp_path,
        ["/task Fix", "y", "use the existing helper", "/quit", "k"],
        facade=facade,
    )
    assert harness.run() == 0
    assert "run run-1: completed" in harness.io.text


class SlowPromptScripted(Scripted):
    def __init__(self, inputs: list[str], delays: dict[int, float]) -> None:
        super().__init__(inputs)
        self.delays = delays
        self.call_index = 0

    def input(self, prompt: str) -> str:
        index = self.call_index
        self.call_index += 1
        delay = self.delays.get(index)
        if delay:
            time.sleep(delay)
        return super().input(prompt)


class SlowPromptLiveFacade(LiveProgressFacade):
    def start_run_task(self, spec: CodingTaskSpec) -> tuple[str, asyncio.Task[CodingRunResult]]:
        self.calls.append("start_run_task")
        self.specs.append(spec)

        async def work() -> CodingRunResult:
            await asyncio.sleep(0.01)
            return self.first_result

        return "run-1", asyncio.create_task(work())

    async def watch_events(self, run_id: str, *, after: int = 0, poll_interval: float = 0.25, sleep: Any = None) -> Any:
        del poll_interval, sleep
        await asyncio.sleep(0.002)
        self.watch_afters.append(after)
        for item in self._phase_events():
            if item["seq"] > after:
                yield item


def test_task_lane_flushes_buffered_progress_when_task_finishes_before_prompt(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    io = SlowPromptScripted(["/task Fix", "y", "/quit", "k"], {2: 0.08})
    store = FakeStore()
    facade = SlowPromptLiveFacade()
    repl = CodingRepl(
        repo,
        home=home,
        repository_resolver=lambda _path: repo,
        store=store,
        facade=facade,
        ask_responder=FakeAsk(),
        input_func=io.input,
        output=io.output,
    )
    assert repl.run() == 0
    text = io.text
    assert "run.started" in text
    assert "task.started" in text
    assert "run.completed" in text
    assert "run run-1: completed" in text
    assert text.index("run.started") < text.index("run run-1: completed")
