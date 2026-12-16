"""Watch command and stream contract tests: cursor, reconnect, fallback, exits."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Self

import pytest
from typer.testing import CliRunner

from orchid_coding.cli.app import build_app
from orchid_coding.cli.progress import watch_run
from orchid_coding.facade import CodingFacadeError
from orchid_coding.run.events import (
    RUN_COMPLETED,
    RUN_FAILED,
    RUN_PARTIAL,
    RUN_PAUSED,
    RUN_STARTED,
)
from orchid_coding.run.session import CodingRunResult

NOW = "2026-12-16T10:00:00+00:00"


def envelope(
    seq: int,
    event_type: str,
    payload: dict[str, Any] | None = None,
    *,
    run_id: str = "run-1",
    timestamp: str = NOW,
) -> dict[str, Any]:
    return {
        "run_id": run_id,
        "seq": seq,
        "type": event_type,
        "timestamp": timestamp,
        "payload": payload or {},
    }


def make_result(**overrides: Any) -> CodingRunResult:
    values: dict[str, Any] = {
        "run_id": "run-1",
        "status": "completed",
        "branch": "orchid-coding/run-1",
        "base_sha": "a" * 40,
        "head_sha": "b" * 40,
        "tasks": (),
        "diff": "",
        "diff_stat": "1 file(s) changed, +1 -1",
    }
    values.update(overrides)
    return CodingRunResult(**values)


class WatchFacade:
    def __init__(
        self,
        *,
        events: list[dict[str, Any]] | None = None,
        result: CodingRunResult | None = None,
        status_error: Exception | None = None,
        watch_error: Exception | None = None,
        transient_once: bool = False,
        keyboard_interrupt: bool = False,
        pending: Any = None,
        has_stream: bool = True,
    ) -> None:
        self.events = list(events or [])
        self.result = result or make_result()
        self.status_error = status_error
        self.watch_error = watch_error
        self.transient_once = transient_once
        self.keyboard_interrupt = keyboard_interrupt
        self.pending = pending
        self.has_stream = has_stream
        self.calls: list[str] = []
        self.watch_afters: list[int] = []
        self.aborted = 0
        self._failed = False
        if not has_stream:
            self.watch_events = None  # type: ignore[assignment]
            self.run_events = None  # type: ignore[assignment]

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        return None

    async def status(self, run_id: str) -> CodingRunResult:
        self.calls.append("status")
        if self.status_error is not None:
            raise self.status_error
        return self.result

    async def pending_approval(self, run_id: str) -> Any:
        self.calls.append("pending_approval")
        return self.pending

    async def abort(self, run_id: str) -> None:
        self.aborted += 1

    async def run_events(self, run_id: str, *, after: int = 0, limit: int | None = None) -> list[dict[str, Any]]:
        del limit
        self.calls.append("run_events")
        if self.watch_error is not None:
            raise self.watch_error
        if self.transient_once and not self._failed:
            self._failed = True
            raise RuntimeError("transient read error")
        return [item for item in self.events if item["seq"] > after]

    async def watch_events(
        self,
        run_id: str,
        *,
        after: int = 0,
        poll_interval: float = 0.25,
        sleep: Any = None,
    ) -> Any:
        del poll_interval, sleep
        self.calls.append("watch_events")
        self.watch_afters.append(after)
        if self.watch_error is not None:
            raise self.watch_error
        if self.transient_once and not self._failed:
            self._failed = True
            if self.events:
                yield self.events[0]
            raise RuntimeError("transient read error")
        if self.keyboard_interrupt:
            if self.events:
                yield self.events[0]
            raise KeyboardInterrupt
        for item in self.events:
            if item["seq"] > after:
                yield item


@pytest.mark.asyncio
async def test_watch_human_renders_events_final_status_and_report_path() -> None:
    facade = WatchFacade(
        events=[
            envelope(1, RUN_STARTED, {"status": "running"}),
            envelope(2, RUN_COMPLETED, {"status": "completed", "report_path": "reports/run-1.md"}),
        ],
        result=make_result(report_path=Path("reports/run-1.md")),
    )
    lines: list[str] = []
    code = await watch_run(facade, "run-1", emit=lines.append)
    text = "\n".join(lines)
    assert code == 0
    assert "run.started" in text
    assert "run.completed" in text
    assert "status: completed" in text
    assert "report_path: reports/run-1.md" in text
    assert "\x1b[" not in text
    assert facade.aborted == 0
    assert "abort" not in facade.calls


@pytest.mark.asyncio
async def test_watch_json_emits_only_event_envelopes_without_ansi() -> None:
    events = [
        envelope(1, RUN_STARTED, {"status": "running"}),
        envelope(2, RUN_COMPLETED, {"status": "completed", "report_path": "r.md"}),
    ]
    facade = WatchFacade(events=events, result=make_result(report_path=Path("r.md")))
    lines: list[str] = []
    code = await watch_run(facade, "run-1", json_output=True, color_mode="color", emit=lines.append)
    assert code == 0
    assert len(lines) == 2
    assert "\x1b[" not in "\n".join(lines)
    parsed = [json.loads(line) for line in lines]
    assert parsed == events


@pytest.mark.asyncio
async def test_watch_after_cursor_skips_replayed_events() -> None:
    events = [
        envelope(1, RUN_STARTED, {"status": "running"}),
        envelope(2, RUN_PARTIAL, {"status": "partial"}),
        envelope(3, RUN_COMPLETED, {"status": "completed"}),
    ]
    facade = WatchFacade(events=events)
    lines: list[str] = []
    code = await watch_run(facade, "run-1", after=2, json_output=True, emit=lines.append)
    assert code == 0
    assert [json.loads(line)["seq"] for line in lines] == [3]
    assert facade.watch_afters == [2]


@pytest.mark.asyncio
async def test_watch_reconnects_from_cursor_without_duplicates_and_injected_sleep() -> None:
    events = [
        envelope(1, RUN_STARTED, {"status": "running"}),
        envelope(2, RUN_COMPLETED, {"status": "completed"}),
    ]
    facade = WatchFacade(events=events, transient_once=True)
    lines: list[str] = []
    delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)

    code = await watch_run(
        facade,
        "run-1",
        json_output=True,
        emit=lines.append,
        sleep=fake_sleep,
        poll_interval=0.05,
        max_reconnects=2,
    )
    assert code == 0
    assert [json.loads(line)["seq"] for line in lines] == [1, 2]
    assert facade.watch_afters == [0, 1]
    assert delays == [0.05]


@pytest.mark.asyncio
async def test_watch_paused_renders_hint_approval_and_exits_zero() -> None:
    events = [
        envelope(1, RUN_STARTED, {"status": "running"}),
        envelope(2, RUN_PAUSED, {"status": "paused", "approval_id": "app-1"}),
    ]
    facade = WatchFacade(
        events=events,
        result=make_result(status="paused", approval_id="app-1"),
    )
    lines: list[str] = []
    code = await watch_run(facade, "run-1", emit=lines.append)
    text = "\n".join(lines)
    assert code == 0
    assert "run.paused" in text
    assert "status: paused" in text
    assert "approval_id: app-1" in text
    assert "run is paused" in text
    assert facade.aborted == 0


@pytest.mark.asyncio
async def test_watch_paused_uses_pending_approval_when_status_lacks_approval_id() -> None:
    facade = WatchFacade(
        events=[envelope(1, RUN_PAUSED, {"status": "paused"})],
        result=make_result(status="paused", approval_id=None),
        pending=type("Pending", (), {"id": "app-pending"})(),
    )
    lines: list[str] = []
    code = await watch_run(facade, "run-1", emit=lines.append)
    assert code == 0
    assert "approval_id: app-pending" in "\n".join(lines)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "detail", "expected_code"),
    [
        ("completed", None, 0),
        ("paused", None, 0),
        ("failed", "boom", 3),
        ("partial", "one task failed", 3),
        ("aborted", "deadline exceeded", 4),
        ("aborted", "timeout after 5m", 4),
    ],
)
async def test_watch_exit_codes_follow_final_status(status: str, detail: str | None, expected_code: int) -> None:
    terminal = {
        "completed": RUN_COMPLETED,
        "paused": RUN_PAUSED,
        "failed": RUN_FAILED,
        "partial": RUN_PARTIAL,
        "aborted": RUN_COMPLETED,
    }[status]
    facade = WatchFacade(
        events=[envelope(1, terminal, {"status": status, "detail": detail})],
        result=make_result(status=status, detail=detail, approval_id="app-1" if status == "paused" else None),
    )
    lines: list[str] = []
    code = await watch_run(facade, "run-1", emit=lines.append)
    assert code == expected_code


@pytest.mark.asyncio
async def test_watch_pre_v2_no_events_human_and_json_fallback() -> None:
    facade = WatchFacade(
        events=[],
        result=make_result(status="completed", report_path=Path("reports/run-1.md")),
    )
    human: list[str] = []
    code = await watch_run(facade, "run-1", emit=human.append)
    text = "\n".join(human)
    assert code == 0
    assert "no events recorded" in text
    assert "status: completed" in text
    assert "report_path: reports/run-1.md" in text
    assert "run.completed" not in text

    json_lines: list[str] = []
    code = await watch_run(
        facade,
        "run-1",
        json_output=True,
        emit=json_lines.append,
        now=lambda: NOW,
    )
    assert code == 0
    assert len(json_lines) == 1
    parsed = json.loads(json_lines[0])
    assert parsed == {
        "run_id": "run-1",
        "seq": 0,
        "type": "run.status",
        "timestamp": NOW,
        "payload": {"status": "completed", "report_path": "reports/run-1.md", "events": []},
    }


@pytest.mark.asyncio
async def test_watch_pre_v2_paused_and_failed_fallback_exits() -> None:
    paused = WatchFacade(
        events=[],
        result=make_result(status="paused", approval_id="app-1"),
    )
    lines: list[str] = []
    code = await watch_run(paused, "run-1", emit=lines.append)
    assert code == 0
    text = "\n".join(lines)
    assert "no events recorded" in text
    assert "status: paused" in text
    assert "approval_id: app-1" in text
    assert "run is paused" in text

    failed = WatchFacade(events=[], result=make_result(status="failed", detail="boom"))
    json_lines: list[str] = []
    code = await watch_run(failed, "run-1", json_output=True, emit=json_lines.append, now=lambda: NOW)
    assert code == 3
    assert json.loads(json_lines[0])["payload"]["status"] == "failed"


@pytest.mark.asyncio
async def test_watch_unknown_run_propagates_and_ctrl_c_returns_cleanly() -> None:
    missing = WatchFacade(
        events=[],
        status_error=CodingFacadeError("run_not_found", "coding run 'missing' was not found"),
    )
    with pytest.raises(CodingFacadeError) as caught:
        await watch_run(missing, "missing", emit=lambda _line: None)
    assert caught.value.code == "run_not_found"

    interrupted = WatchFacade(
        events=[envelope(1, RUN_STARTED, {"status": "running"})],
        keyboard_interrupt=True,
    )
    lines: list[str] = []
    code = await watch_run(interrupted, "run-1", emit=lines.append)
    assert code == 0
    assert any("run.started" in line for line in lines)
    assert interrupted.aborted == 0


def test_watch_cli_json_human_color_and_validation() -> None:
    events = [
        envelope(1, RUN_STARTED, {"status": "running"}),
        envelope(2, RUN_COMPLETED, {"status": "completed", "report_path": "reports/run-1.md"}),
    ]

    def factory(config: str | None, repository: Path | None) -> WatchFacade:
        seen_configs.append(config)
        return WatchFacade(
            events=events,
            result=make_result(report_path=Path("reports/run-1.md")),
        )

    seen_configs: list[str | None] = []
    app = build_app(factory)
    runner = CliRunner()

    human = runner.invoke(app, ["watch", "run-1", "--config", "agents.yaml", "--color", "never"])
    assert human.exit_code == 0
    assert seen_configs == ["agents.yaml"]
    assert "run.started" in human.output
    assert "status: completed" in human.output
    assert "report_path: reports/run-1.md" in human.output
    assert "\x1b[" not in human.output

    colored = runner.invoke(app, ["watch", "run-1", "-c", "agents.yaml", "--color", "always"], color=True)
    assert colored.exit_code == 0
    assert "\x1b[" in colored.output

    json_result = runner.invoke(app, ["watch", "run-1", "--json", "--color", "always"])
    assert json_result.exit_code == 0
    assert "\x1b[" not in json_result.output
    lines = [line for line in json_result.output.splitlines() if line.strip()]
    assert [json.loads(line)["type"] for line in lines] == [RUN_STARTED, RUN_COMPLETED]

    invalid = runner.invoke(app, ["watch", "run-1", "--after", "-1"])
    assert invalid.exit_code == 2
    assert "config_invalid" in invalid.output


def test_watch_cli_unknown_run_exits_five_and_no_stream_fallback() -> None:
    def missing_factory(config: str | None, repository: Path | None) -> WatchFacade:
        return WatchFacade(
            has_stream=False,
            status_error=CodingFacadeError("run_not_found", "coding run 'missing' was not found"),
        )

    app = build_app(missing_factory)
    result = CliRunner().invoke(app, ["watch", "missing"])
    assert result.exit_code == 5
    assert "run_not_found" in result.output


def test_watch_cli_json_fallback_for_pre_v2_run() -> None:
    def fallback_factory(config: str | None, repository: Path | None) -> WatchFacade:
        return WatchFacade(
            events=[],
            result=make_result(status="completed", report_path=Path("reports/old.md")),
        )

    app = build_app(fallback_factory)
    result = CliRunner().invoke(app, ["watch", "run-1", "--json"])
    assert result.exit_code == 0
    lines = [line for line in result.output.splitlines() if line.strip()]
    assert len(lines) == 1
    parsed = json.loads(lines[0])
    assert parsed["type"] == "run.status"
    assert parsed["seq"] == 0
    assert parsed["payload"] == {
        "status": "completed",
        "report_path": "reports/old.md",
        "events": [],
    }


@pytest.mark.asyncio
async def test_watch_after_past_latest_event_shows_final_status_not_no_events() -> None:
    facade = WatchFacade(
        events=[
            envelope(1, RUN_STARTED, {"status": "running"}),
            envelope(2, RUN_COMPLETED, {"status": "completed", "report_path": "reports/r.md"}),
        ],
        result=make_result(report_path=Path("reports/r.md")),
    )
    human: list[str] = []
    code = await watch_run(facade, "run-1", after=5, emit=human.append)
    text = "\n".join(human)
    assert code == 0
    assert "no events recorded" not in text
    assert "status: completed" in text
    assert "report_path: reports/r.md" in text

    json_lines: list[str] = []
    code = await watch_run(facade, "run-1", after=5, json_output=True, emit=json_lines.append)
    assert code == 0
    assert json_lines == []


class PollWatchFacade:
    def __init__(
        self,
        *,
        events: list[dict[str, Any]],
        result: CodingRunResult,
        fail_statuses: int = 1,
    ) -> None:
        self.events = list(events)
        self.result = result
        self.fail_statuses = fail_statuses
        self.status_calls = 0
        self.calls: list[str] = []
        self.aborted = 0

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        return None

    async def status(self, run_id: str) -> CodingRunResult:
        self.calls.append("status")
        self.status_calls += 1
        if self.status_calls <= self.fail_statuses:
            raise RuntimeError("transient status read")
        return self.result

    async def run_events(self, run_id: str, *, after: int = 0, limit: int | None = None) -> list[dict[str, Any]]:
        del limit
        self.calls.append("run_events")
        return [item for item in self.events if item["seq"] > after]

    async def abort(self, run_id: str) -> None:
        self.aborted += 1


@pytest.mark.asyncio
async def test_watch_polling_retries_transient_status_errors_without_duplicates() -> None:
    facade = PollWatchFacade(
        events=[envelope(1, RUN_STARTED, {"status": "running"})],
        result=make_result(),
        fail_statuses=1,
    )
    lines: list[str] = []
    delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)

    code = await watch_run(
        facade,
        "run-1",
        json_output=True,
        emit=lines.append,
        sleep=fake_sleep,
        poll_interval=0.05,
        max_reconnects=2,
    )
    assert code == 0
    assert [json.loads(line)["seq"] for line in lines] == [1]
    assert delays == [0.05]
    assert facade.status_calls == 3
    assert facade.aborted == 0


def test_watch_cli_real_sigint_exits_zero_without_aborting_run(tmp_path: Path) -> None:
    marker = tmp_path / "watch_ready"
    script = tmp_path / "watch_probe.py"
    script.write_text(
        "import asyncio, os, sys\n"
        "from pathlib import Path\n"
        "from orchid_coding.cli.app import build_app\n"
        "marker = Path(os.environ['WATCH_MARKER'])\n"
        "class Facade:\n"
        "    async def __aenter__(self):\n"
        "        return self\n"
        "    async def __aexit__(self, *args):\n"
        "        return None\n"
        "    async def watch_events(self, run_id, *, after=0, poll_interval=0.25, sleep=None):\n"
        "        marker.write_text('ready', encoding='utf-8')\n"
        "        await asyncio.Event().wait()\n"
        "        if False:\n"
        "            yield {}\n"
        "    async def status(self, run_id):\n"
        "        return None\n"
        "app = build_app(lambda config, repository: Facade())\n"
        "sys.argv = ['coding', 'watch', 'run-1']\n"
        "app()\n",
        encoding="utf-8",
    )
    source_root = Path(__file__).resolve().parents[2] / "src"
    env = os.environ.copy()
    env["PYTHONPATH"] = str(source_root)
    env["WATCH_MARKER"] = str(marker)
    process = subprocess.Popen(
        [sys.executable, str(script)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 8.0
        while not marker.exists() and time.monotonic() < deadline:
            if process.poll() is not None:
                break
            time.sleep(0.02)
        assert marker.exists(), "watch CLI did not enter the event stream"
        process.send_signal(signal.SIGINT)
        stdout, stderr = process.communicate(timeout=8)
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate()
    assert process.returncode == 0, (stdout, stderr)
    assert "Traceback" not in stderr


class WatchOnlyFacade(WatchFacade):
    run_events = None  # type: ignore[assignment]


@pytest.mark.asyncio
async def test_watch_after_past_latest_detects_history_with_watch_events_only_facade() -> None:
    facade = WatchOnlyFacade(
        events=[
            envelope(1, RUN_STARTED, {"status": "running"}),
            envelope(2, RUN_COMPLETED, {"status": "completed", "report_path": "r.md"}),
        ],
        result=make_result(report_path=Path("r.md")),
    )
    lines: list[str] = []
    code = await watch_run(facade, "run-1", after=5, emit=lines.append)
    text = "\n".join(lines)
    assert code == 0
    assert "no events recorded" not in text
    assert "status: completed" in text
    assert "report_path: r.md" in text

    json_lines: list[str] = []
    code = await watch_run(facade, "run-1", after=5, json_output=True, emit=json_lines.append)
    assert code == 0
    assert json_lines == []


@pytest.mark.asyncio
async def test_watch_after_past_latest_detects_history_with_callable_event_source() -> None:
    events = [
        envelope(1, RUN_STARTED, {"status": "running"}),
        envelope(2, RUN_COMPLETED, {"status": "completed", "report_path": "r.md"}),
    ]

    async def source(run_id: str, after: int = 0) -> list[dict[str, Any]]:
        del run_id
        if after == 0:
            return list(events)
        return []

    facade = WatchFacade(has_stream=False, result=make_result(report_path=Path("r.md")))
    lines: list[str] = []
    code = await watch_run(facade, "run-1", after=5, emit=lines.append, event_source=source)
    text = "\n".join(lines)
    assert code == 0
    assert "no events recorded" not in text
    assert "status: completed" in text
    assert "report_path: r.md" in text
