"""CLI feedback command and typed inactive refusal."""

from __future__ import annotations

import json

from typer.testing import CliRunner

from orchid_coding.cli.app import build_app
from orchid_coding.facade import CodingFacadeError

RUNNER = CliRunner()


class FakeFacade:
    def __init__(self, *, error: CodingFacadeError | None = None) -> None:
        self.sent: list[tuple[str, str]] = []
        self.error = error

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def send_feedback(self, run_id: str, text: str) -> None:
        if self.error is not None:
            raise self.error
        self.sent.append((run_id, text))


def _app(facade: FakeFacade):
    return build_app(facade_factory=lambda _config, _repository: facade)


def test_the_feedback_command_delivers_to_the_active_run() -> None:
    facade = FakeFacade()

    result = RUNNER.invoke(_app(facade), ["feedback", "run-1", "use the existing helper"])

    assert result.exit_code == 0
    assert facade.sent == [("run-1", "use the existing helper")]
    assert "feedback sent: run-1" in result.output


def test_the_feedback_command_supports_json() -> None:
    facade = FakeFacade()

    result = RUNNER.invoke(_app(facade), ["feedback", "run-1", "steer", "--json"])

    assert result.exit_code == 0
    assert json.loads(result.output)["status"] == "feedback_sent"


def test_feedback_not_active_is_a_three_exit() -> None:
    facade = FakeFacade(error=CodingFacadeError("feedback_not_active", "no active task"))

    result = RUNNER.invoke(_app(facade), ["feedback", "run-1", "steer"])

    assert result.exit_code == 3
    assert "feedback_not_active" in result.output
    assert facade.sent == []
