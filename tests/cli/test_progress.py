"""CLI progress renderer, JSON-lines, reconnect loop and sync run progress tests."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Self

import pytest
from typer.testing import CliRunner

from orchid_coding.cli.app import build_app
from orchid_coding.cli.progress import (
    event_json_line,
    iter_run_events,
    render_final_status,
    render_no_events,
    render_progress_event,
    status_fallback_envelope,
    status_fallback_line,
    watch_exit_code,
)
from orchid_coding.facade import CodingFacadeError
from orchid_coding.run.events import (
    APPROVAL_DECIDED,
    APPROVAL_PENDING,
    EDIT_APPLIED,
    EDIT_FAILED,
    EDIT_PROPOSED,
    REVIEW_OUTCOME,
    RUN_ABORTED,
    RUN_CANCELLED,
    RUN_COMPLETED,
    RUN_DEADLINE,
    RUN_ERROR,
    RUN_FAILED,
    RUN_PARTIAL,
    RUN_PAUSED,
    RUN_QUEUED,
    RUN_RESUMED,
    RUN_STARTED,
    TASK_FINISHED,
    TASK_STARTED,
    VERIFICATION_RESULT,
    VERIFICATION_STARTED,
)
from orchid_coding.run.session import CodingRunResult

NOW = "2026-12-16T10:00:00+00:00"


def envelope(
    seq: int, event_type: str, payload: dict[str, Any] | None = None, *, run_id: str = "run-1"
) -> dict[str, Any]:
    return {
        "run_id": run_id,
        "seq": seq,
        "type": event_type,
        "timestamp": NOW,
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


# ── Rendering ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("event_type", "payload", "expected"),
    [
        (RUN_QUEUED, {"status": "queued"}, "run.queued"),
        (RUN_STARTED, {"status": "running"}, "run.started"),
        (RUN_RESUMED, {"status": "running", "approval_id": "app-1"}, "run.resumed"),
        (RUN_PAUSED, {"status": "paused", "approval_id": "app-1"}, "run.paused"),
        (RUN_COMPLETED, {"status": "completed", "report_path": "reports/run-1.md"}, "run.completed"),
        (RUN_PARTIAL, {"status": "partial"}, "run.partial"),
        (RUN_FAILED, {"status": "failed", "detail": "boom"}, "run.failed"),
        (RUN_ABORTED, {"status": "aborted", "detail": "deadline exceeded"}, "run.aborted"),
        (RUN_CANCELLED, {"status": "cancelled"}, "run.cancelled"),
        (RUN_ERROR, {"detail": "provider error", "error_code": "provider_unavailable"}, "run.error"),
        (RUN_DEADLINE, {"detail": "deadline exceeded"}, "run.deadline"),
        (TASK_STARTED, {"task_id": "task-1", "sequence": 1, "attempt": 1}, "task.started"),
        (TASK_FINISHED, {"task_id": "task-1", "status": "completed", "verdict": "pass"}, "task.finished"),
        (EDIT_PROPOSED, {"task_id": "task-1", "path": "src/app.py", "op": "replace"}, "edit.proposed"),
        (EDIT_APPLIED, {"task_id": "task-1", "path": "src/app.py", "op": "replace"}, "edit.applied"),
        (EDIT_FAILED, {"task_id": "task-1", "path": "src/app.py", "error_code": "edit_invalid"}, "edit.failed"),
        (VERIFICATION_STARTED, {"task_id": "task-1", "command": "pytest -q"}, "verification.started"),
        (VERIFICATION_RESULT, {"task_id": "task-1", "command": "pytest -q", "exit_code": 0}, "verification.result"),
        (REVIEW_OUTCOME, {"task_id": "task-1", "decision": "approve", "model": "reviewer"}, "review.outcome"),
        (APPROVAL_PENDING, {"approval_id": "app-1", "kind": "edit", "risk": "high"}, "approval.pending"),
        (APPROVAL_DECIDED, {"approval_id": "app-1", "decision": "approve"}, "approval.decided"),
        ("custom.event", {"z": 1, "a": "two"}, "custom.event"),
    ],
)
def test_render_progress_event_is_concise_plain_and_bounded(
    event_type: str, payload: dict[str, Any], expected: str
) -> None:
    line = render_progress_event(envelope(3, event_type, payload))
    assert expected in line
    assert "[#3]" in line
    assert NOW in line
    assert "\x1b[" not in line
    for value in payload.values():
        if isinstance(value, (str, int)) and len(str(value)) <= 160:
            assert str(value) in line


def test_render_progress_event_clips_long_fields_and_limits_unknown_keys() -> None:
    huge = "x" * 1000
    known = render_progress_event(envelope(1, RUN_FAILED, {"status": "failed", "detail": huge}))
    assert "..." in known
    assert len(known) < 400
    unknown = render_progress_event(envelope(2, "custom.event", {f"key_{i}": "value" for i in range(20)}))
    assert "key_0" in unknown
    assert "key_19" not in unknown


def test_render_progress_event_uses_color_mode_and_no_ansi_in_plain() -> None:
    event = envelope(1, RUN_FAILED, {"status": "failed", "detail": "boom"})
    colored = render_progress_event(event, mode="color")
    plain = render_progress_event(event, mode="plain")
    assert "\x1b[" in colored
    assert "\x1b[" not in plain
    assert "failed" in plain and "boom" in plain


def test_json_lines_are_canonical_and_ansi_free() -> None:
    event = envelope(2, TASK_STARTED, {"task_id": "t1", "nested": {"b": 1, "a": 2}})
    line = event_json_line(event)
    assert "\x1b[" not in line
    assert "\n" not in line
    parsed = json.loads(line)
    assert parsed == event
    assert line == json.dumps(event, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    # non-json values are made safe and non-finite floats become null
    weird = event_json_line(envelope(3, "custom.event", {"bad": float("nan"), "obj": object()}))
    parsed_weird = json.loads(weird)
    assert parsed_weird["payload"]["bad"] is None
    assert isinstance(parsed_weird["payload"]["obj"], str)


def test_fallback_helpers_and_status_renderers() -> None:
    fallback_env = status_fallback_envelope("run-1", "completed", "reports/run-1.md", timestamp=NOW)
    assert fallback_env == {
        "run_id": "run-1",
        "seq": 0,
        "type": "run.status",
        "timestamp": NOW,
        "payload": {"status": "completed", "report_path": "reports/run-1.md", "events": []},
    }
    parsed = json.loads(status_fallback_line("run-1", "failed", None, timestamp=NOW))
    assert parsed["type"] == "run.status"
    assert parsed["payload"] == {"status": "failed", "report_path": None, "events": []}
    no_events = render_no_events("run-1", status="completed", report_path="reports/run-1.md")
    assert "no events recorded" in no_events
    assert "status: completed" in no_events
    assert "report_path: reports/run-1.md" in no_events
    paused = render_no_events("run-1", status="paused", approval_id="app-1")
    assert "approval_id: app-1" in paused
    assert "run is paused" in paused
    final = render_final_status("completed", report_path="r.md", mode="plain")
    assert "status: completed" in final and "report_path: r.md" in final
    assert "\x1b[" not in final
    assert "\x1b[" in render_final_status("completed", mode="color")


def test_watch_exit_code_mapping() -> None:
    assert watch_exit_code("completed") == 0
    assert watch_exit_code("paused") == 0
    assert watch_exit_code("failed") == 3
    assert watch_exit_code("partial") == 3
    assert watch_exit_code("aborted", "deadline exceeded") == 4
    assert watch_exit_code("aborted", "timeout after 10s") == 4
    assert watch_exit_code("aborted", "operator abort") == 0
    assert watch_exit_code("cancelled") == 0
    assert watch_exit_code("unknown-status") == 1


# ── Event follow / reconnect seam ────────────────────────────────────


class WatchSource:
    def __init__(self, *, batches: list[Any] | None = None, error_once: Exception | None = None) -> None:
        self.batches = list(batches or [])
        self.error_once = error_once
        self.calls: list[int] = []
        self.errors_raised = 0

    async def watch_events(self, run_id: str, *, after: int = 0, poll_interval: float = 0.25, sleep: Any = None) -> Any:
        del poll_interval, sleep
        self.calls.append(after)
        if self.error_once is not None and self.errors_raised == 0:
            self.errors_raised += 1
            if self.batches:
                # yield first batch then fail mid-stream
                for item in self.batches.pop(0):
                    if isinstance(item, Exception):
                        raise item
                    yield item
            raise self.error_once
        if self.batches:
            for item in self.batches.pop(0):
                if isinstance(item, Exception):
                    raise item
                yield item


class PollSource:
    def __init__(
        self,
        *,
        statuses: list[str] | None = None,
        event_batches: list[list[dict[str, Any]]] | None = None,
        error_once: Exception | None = None,
    ) -> None:
        self.statuses = list(statuses or [])
        self.event_batches = [list(batch) for batch in (event_batches or [])]
        self.error_once = error_once
        self.calls: list[int] = []
        self.failed = False

    async def run_events(self, run_id: str, *, after: int = 0) -> list[dict[str, Any]]:
        self.calls.append(after)
        if self.error_once is not None and not self.failed:
            self.failed = True
            raise self.error_once
        if self.event_batches:
            return self.event_batches.pop(0)
        if after == 0:
            return [envelope(1, RUN_STARTED, {"status": "running"})]
        return []

    async def status(self, run_id: str) -> Any:
        status = self.statuses.pop(0) if self.statuses else "running"
        return SimpleNamespace(status=status)


@pytest.mark.asyncio
async def test_iter_run_events_reconnects_from_cursor_without_duplicates_and_bounded_backoff() -> None:
    source = WatchSource(
        batches=[
            [envelope(1, RUN_STARTED, {"status": "running"}), RuntimeError("transient")],
            [envelope(1, RUN_STARTED, {"status": "running"}), envelope(2, RUN_COMPLETED, {"status": "completed"})],
        ]
    )
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    collected = [
        item async for item in iter_run_events(source, "run-1", poll_interval=0.1, sleep=fake_sleep, max_reconnects=2)
    ]

    assert [item["seq"] for item in collected] == [1, 2]
    assert source.calls == [0, 1]
    assert sleeps == [0.1]


@pytest.mark.asyncio
async def test_iter_run_events_exhausts_reconnects_or_propagates_non_retryable() -> None:
    source = WatchSource(batches=[[RuntimeError("down")], [RuntimeError("still down")]])
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    with pytest.raises(RuntimeError, match="still down"):
        async for _item in iter_run_events(source, "run-1", poll_interval=0.1, sleep=fake_sleep, max_reconnects=1):
            pass
    assert sleeps == [0.1]

    class MissingSource:
        async def watch_events(self, run_id: str, **kwargs: Any) -> Any:
            if False:
                yield None
            raise CodingFacadeError("run_not_found", "missing run")

    with pytest.raises(CodingFacadeError) as caught:
        async for _item in iter_run_events(MissingSource(), "missing"):
            pass
    assert caught.value.code == "run_not_found"


@pytest.mark.asyncio
async def test_iter_run_events_polling_mode_cursor_and_status_stop() -> None:
    source = PollSource(statuses=["running", "completed"])
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    collected = [
        item
        async for item in iter_run_events(
            source,
            "run-1",
            after=0,
            poll_interval=0.2,
            sleep=fake_sleep,
            status_getter=lambda: source.status("run-1"),
        )
    ]
    assert [item["seq"] for item in collected] == [1]
    assert sleeps == [0.2]
    assert source.calls == [0, 1, 1]

    # Paused event stops polling as well.
    paused = PollSource(
        event_batches=[
            [
                envelope(1, RUN_STARTED, {"status": "running"}),
                envelope(2, RUN_PAUSED, {"status": "paused"}),
            ]
        ]
    )
    items = [item async for item in iter_run_events(paused, "run-1", poll_interval=0.01)]
    assert [item["type"] for item in items] == [RUN_STARTED, RUN_PAUSED]


@pytest.mark.asyncio
async def test_iter_run_events_polling_reconnects_and_pre_v2_empty_fallback() -> None:
    source = PollSource(
        error_once=RuntimeError("transient"),
        event_batches=[
            [
                envelope(1, RUN_STARTED, {"status": "running"}),
                envelope(2, RUN_COMPLETED, {"status": "completed"}),
            ]
        ],
    )
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    items = [
        item
        async for item in iter_run_events(
            source,
            "run-1",
            poll_interval=0.05,
            sleep=fake_sleep,
            max_reconnects=2,
            status_getter=lambda: source.status("run-1"),
        )
    ]
    assert [item["type"] for item in items] == [RUN_STARTED, RUN_COMPLETED]
    assert sleeps == [0.05]

    class PreV2:
        async def watch_events(self, run_id: str, **kwargs: Any) -> Any:
            if False:
                yield None

    assert [item async for item in iter_run_events(PreV2(), "old-run")] == []
    assert [item async for item in iter_run_events(None, "x")] == []


@pytest.mark.asyncio
async def test_iter_run_events_callable_event_source_and_validation() -> None:
    calls: list[tuple[str, int]] = []

    async def event_source(run_id: str, after: int) -> list[dict[str, Any]]:
        calls.append((run_id, after))
        if after == 0:
            return [envelope(1, RUN_STARTED, {"status": "running"})]
        return [envelope(2, RUN_COMPLETED, {"status": "completed"})]

    items = [item async for item in iter_run_events(None, "run-1", event_source=event_source)]
    assert [item["seq"] for item in items] == [1, 2]
    assert calls == [("run-1", 0), ("run-1", 1)] or calls[:2] == [("run-1", 0), ("run-1", 1)]
    for kwargs in (
        {"after": -1},
        {"after": True},
        {"poll_interval": 0},
        {"poll_interval": float("inf")},
        {"max_reconnects": -1},
    ):
        with pytest.raises(ValueError):
            async for _item in iter_run_events(None, "run-1", **kwargs):  # type: ignore[arg-type]
                pass


@pytest.mark.asyncio
async def test_iter_run_events_source_failure_does_not_hang_and_injected_sleep_called() -> None:
    source = WatchSource(batches=[[RuntimeError("one")], [envelope(1, RUN_PAUSED, {"status": "paused"})]])
    delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)

    items = [
        item async for item in iter_run_events(source, "run-1", poll_interval=0.01, sleep=fake_sleep, max_reconnects=2)
    ]
    assert [item["type"] for item in items] == [RUN_PAUSED]
    assert delays == [0.01]


# ── Sync CLI run progress ─────────────────────────────────────────────


class SyncProgressFacade:
    def __init__(self, events: list[dict[str, Any]], *, result: CodingRunResult | None = None) -> None:
        self.events = events
        self.result = result or make_result()
        self.calls: list[str] = []
        self.specs: list[Any] = []

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        return None

    async def run(self, spec: Any) -> CodingRunResult:
        self.calls.append("run")
        self.specs.append(spec)
        return self.result

    def start_run_task(self, spec: Any) -> tuple[str, asyncio.Task[CodingRunResult]]:
        self.calls.append("start_run_task")
        self.specs.append(spec)

        async def work() -> CodingRunResult:
            await asyncio.sleep(0.01)
            return self.result

        return "run-1", asyncio.create_task(work())

    async def watch_events(self, run_id: str, *, after: int = 0, poll_interval: float = 0.25, sleep: Any = None) -> Any:
        del poll_interval, sleep
        for item in self.events:
            if item["seq"] > after:
                yield item

    async def run_events(self, run_id: str, *, after: int = 0, limit: int | None = None) -> list[dict[str, Any]]:
        del limit
        return [item for item in self.events if item["seq"] > after]

    async def status(self, run_id: str) -> CodingRunResult:
        return self.result


def test_sync_run_streams_progress_lines_before_final_summary() -> None:
    facade = SyncProgressFacade(
        [
            envelope(1, RUN_STARTED, {"status": "running"}),
            envelope(2, TASK_STARTED, {"task_id": "task-1", "sequence": 1, "attempt": 1}),
            envelope(3, EDIT_APPLIED, {"task_id": "task-1", "path": "src/app.py", "op": "replace"}),
            envelope(4, RUN_COMPLETED, {"status": "completed", "report_path": "reports/run-1.md"}),
        ]
    )
    app = build_app(lambda config, repository: facade)
    result = CliRunner().invoke(app, ["run", "--goal", "Fix", "--color", "never"])

    assert result.exit_code == 0
    assert facade.calls == ["start_run_task"]
    out = result.output
    assert "run.started" in out
    assert "task.started" in out
    assert "edit.applied" in out
    assert "run.completed" in out
    assert "run_id: run-1" in out
    assert "status: completed" in out
    assert "\x1b[" not in out
    # progress lines precede the final result summary
    assert out.index("run.started") < out.index("run_id: run-1")


def test_sync_run_json_keeps_final_shape_without_progress_lines() -> None:
    facade = SyncProgressFacade(
        [envelope(1, RUN_STARTED, {"status": "running"}), envelope(2, RUN_COMPLETED, {"status": "completed"})]
    )
    app = build_app(lambda config, repository: facade)
    result = CliRunner().invoke(app, ["run", "--goal", "Fix", "--json"])

    assert result.exit_code == 0
    assert facade.calls == ["run"]
    lines = [line for line in result.output.splitlines() if line.strip()]
    assert len(lines) == 1
    parsed = json.loads(lines[0])
    assert parsed["run_id"] == "run-1"
    assert parsed["status"] == "completed"
    assert "\x1b[" not in result.output


def test_sync_run_progress_respects_color_mode() -> None:
    events = [envelope(1, RUN_STARTED, {"status": "running"}), envelope(2, RUN_COMPLETED, {"status": "completed"})]
    facades: list[SyncProgressFacade] = []

    def factory(config: str | None, repository: Path | None) -> Any:
        facade = SyncProgressFacade(events)
        facades.append(facade)
        return facade

    app = build_app(factory)
    colored = CliRunner().invoke(app, ["run", "--goal", "Fix", "--color", "always"], color=True)
    plain = CliRunner().invoke(app, ["run", "--goal", "Fix", "--color", "never"])
    assert colored.exit_code == 0 and "\x1b[" in colored.output
    assert plain.exit_code == 0 and "\x1b[" not in plain.output


def test_sync_run_falls_back_to_final_only_when_streaming_seam_absent() -> None:
    class OldFacade:
        def __init__(self) -> None:
            self.calls: list[str] = []

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
            return None

        async def run(self, spec: Any) -> CodingRunResult:
            self.calls.append("run")
            return make_result()

    facade = OldFacade()
    app = build_app(lambda config, repository: facade)
    result = CliRunner().invoke(app, ["run", "--goal", "Fix"])
    assert result.exit_code == 0
    assert facade.calls == ["run"]
    assert "run_id: run-1" in result.output
