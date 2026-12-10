"""Unit tests for the pure sandbox policy and the bounded output capture."""

from __future__ import annotations

from dataclasses import FrozenInstanceError

import pytest
from pydantic import ValidationError

from orchid_coding.config.schema import SandboxConfig
from orchid_coding.sandbox import (
    LAUNCHER_EXECUTABLES,
    SHELL_EXECUTABLES,
    OrchidSandboxResult,
    SandboxCommandNotAllowedError,
    SandboxInvalidError,
    SandboxPolicy,
    StreamCapture,
    validate_relative_path,
)

ALLOWLIST = [
    ["pytest"],
    ["python", "-m"],
    ["ruff"],
    ["git", "status"],
    ["cat"],
]


def policy(*, allowlist: list[list[str]] | None = None, default_timeout: float = 600.0) -> SandboxPolicy:
    return SandboxPolicy(allowlist=allowlist or ALLOWLIST, default_timeout_seconds=default_timeout)


def test_allowlisted_argv_is_accepted_with_the_configured_prefix() -> None:
    command = policy().validate(["pytest", "tests", "-q"])

    assert command.argv == ("pytest", "tests", "-q")
    assert command.timeout_seconds == 600.0


def test_exact_prefix_cannot_be_extended_by_a_lookalike() -> None:
    with pytest.raises(SandboxCommandNotAllowedError) as excinfo:
        policy().validate(["git", "statusx"])

    assert excinfo.value.code == "command_not_allowed"
    assert "git" in str(excinfo.value)


def test_short_argv_does_not_satisfy_a_longer_prefix() -> None:
    with pytest.raises(SandboxCommandNotAllowedError):
        policy().validate(["python"])


def test_allowlist_is_exposed_as_tuples() -> None:
    assert policy().allowlist == (("pytest",), ("python", "-m"), ("ruff",), ("git", "status"), ("cat",))


def test_unlisted_executable_names_the_command() -> None:
    with pytest.raises(SandboxCommandNotAllowedError) as excinfo:
        policy().validate(["rm", "-rf", "/"])

    assert excinfo.value.argument == "rm"
    assert "coding.sandbox.allowlist" in str(excinfo.value)


def test_an_exec_form_string_is_refused() -> None:
    with pytest.raises(SandboxCommandNotAllowedError) as excinfo:
        policy().validate("pytest -q")  # type: ignore[arg-type]

    assert "exec-form" in str(excinfo.value)


@pytest.mark.parametrize("argv", [[], (), [""], ["pytest", "  "], ["pytest", 1], [None]])
def test_empty_blank_or_non_string_argv_is_refused(argv: object) -> None:
    with pytest.raises(SandboxCommandNotAllowedError):
        policy().validate(argv)  # type: ignore[arg-type]


@pytest.mark.parametrize("character", [";", "&", "|", "<", ">", "`", "$", "\\", "\n", "\r", "\0"])
def test_shell_metacharacters_are_refused_and_named(character: str) -> None:
    argument = f"two{character}commands"

    with pytest.raises(SandboxCommandNotAllowedError) as excinfo:
        policy().validate(["pytest", "-k", argument])

    assert excinfo.value.argument == argument
    assert "metacharacter" in str(excinfo.value)


@pytest.mark.parametrize("shell", sorted(SHELL_EXECUTABLES))
def test_a_shell_is_refused_even_when_the_operator_allowlists_it(shell: str) -> None:
    allowed = policy(allowlist=[[shell], [shell, "-c"]])

    with pytest.raises(SandboxCommandNotAllowedError) as excinfo:
        allowed.validate([shell, "-c", "pytest -q"])

    assert "shell" in str(excinfo.value)


@pytest.mark.parametrize("shell", ["/bin/sh", "/usr/bin/bash", "C:\\Windows\\System32\\cmd.exe"])
def test_a_shell_path_is_refused(shell: str) -> None:
    with pytest.raises(SandboxCommandNotAllowedError):
        policy(allowlist=[[shell]]).validate([shell, "-c", "pytest"])


@pytest.mark.parametrize("launcher", sorted(LAUNCHER_EXECUTABLES))
def test_a_process_launcher_is_refused_even_when_the_operator_allowlists_it(launcher: str) -> None:
    allowed = policy(allowlist=[[launcher]])

    with pytest.raises(SandboxCommandNotAllowedError) as excinfo:
        allowed.validate([launcher, "true"])

    assert "launcher" in str(excinfo.value)


def test_a_shell_later_in_the_argv_cannot_enable_c() -> None:
    with pytest.raises(SandboxCommandNotAllowedError) as excinfo:
        policy(allowlist=[["git", "status"]]).validate(["git", "status", "sh", "-c", "true"])

    assert "shell" in str(excinfo.value)


def test_a_combined_shell_flag_still_enables_c() -> None:
    with pytest.raises(SandboxCommandNotAllowedError):
        policy(allowlist=[["git", "status"]]).validate(["git", "status", "sh", "-lc", "true"])


def test_a_shell_name_as_a_plain_argument_is_not_itself_a_shell_invocation() -> None:
    command = policy(allowlist=[["git", "status"]]).validate(["git", "status", "sh"])

    assert command.argv == ("git", "status", "sh")


@pytest.mark.parametrize(
    "allowlist",
    [
        [[]],
        [[""]],
        [["pytest", "   "]],
        ["pytest"],
        [[1]],
        [None],
    ],
)
def test_invalid_allowlist_entries_are_refused(allowlist: object) -> None:
    with pytest.raises(SandboxInvalidError):
        SandboxPolicy(allowlist=allowlist, default_timeout_seconds=10)  # type: ignore[arg-type]


def test_explicit_timeout_is_used() -> None:
    assert policy().validate(["pytest"], timeout=5).timeout_seconds == 5.0


@pytest.mark.parametrize("timeout", [0, -1, float("inf"), float("nan"), True, "5"])
def test_invalid_timeout_is_refused(timeout: object) -> None:
    with pytest.raises(SandboxInvalidError):
        policy().validate(["pytest"], timeout=timeout)  # type: ignore[arg-type]


def test_a_non_positive_default_timeout_is_refused() -> None:
    with pytest.raises(SandboxInvalidError):
        SandboxPolicy(allowlist=ALLOWLIST, default_timeout_seconds=0)


def test_the_schema_default_allowlist_validates_the_documented_commands() -> None:
    config = SandboxConfig()
    configured = SandboxPolicy(allowlist=config.allowlist, default_timeout_seconds=config.command_timeout_seconds)

    assert configured.validate(["pytest", "-q"]).argv == ("pytest", "-q")
    assert configured.validate(["python", "-m", "pytest"]).argv == ("python", "-m", "pytest")
    assert configured.validate(["git", "diff", "--stat"]).argv == ("git", "diff", "--stat")

    with pytest.raises(SandboxCommandNotAllowedError):
        configured.validate(["git", "push"])


@pytest.mark.parametrize("path", ["src/app.py", "a/b/c.txt", "./src/app.py", "a//b.txt"])
def test_relative_paths_are_accepted_and_normalised(path: str) -> None:
    assert validate_relative_path(path) == path.removeprefix("./").replace("//", "/")


@pytest.mark.parametrize(
    "path",
    ["", "   ", "/etc/passwd", "../outside.txt", "src/../../outside.txt", "a\\..\\b.txt", "bad\0name"],
)
def test_paths_that_could_escape_the_worktree_are_refused(path: str) -> None:
    with pytest.raises(SandboxInvalidError):
        validate_relative_path(path)


def test_capture_returns_short_output_unchanged() -> None:
    capture = StreamCapture(1024)
    capture.feed(b"first line\n")
    capture.feed(b"second line\n")

    text, truncated = capture.render()

    assert text == "first line\nsecond line\n"
    assert truncated is False
    assert capture.total_bytes == 23


def test_capture_elides_the_middle_and_stays_within_the_cap() -> None:
    capture = StreamCapture(4096)
    head = b"head-marker\n" + b"a" * 50_000
    tail = b"z" * 50_000 + b"\ntail-marker"
    capture.feed(head)
    capture.feed(tail)

    text, truncated = capture.render()
    encoded = text.encode("utf-8")

    assert truncated is True
    assert len(encoded) <= 4096
    assert text.startswith("head-marker")
    assert text.endswith("tail-marker")
    assert "bytes elided" in text
    assert capture.total_bytes == len(head) + len(tail)


def test_capture_handles_a_cap_smaller_than_the_marker() -> None:
    capture = StreamCapture(8)
    capture.feed(b"0123456789abcdef")

    text, truncated = capture.render()

    assert truncated is True
    assert len(text.encode("utf-8")) <= 8


def test_capture_survives_a_split_multi_byte_character() -> None:
    capture = StreamCapture(99)
    capture.feed("é".encode() * 500)

    text, truncated = capture.render()

    assert truncated is True
    assert "é" in text
    assert "\ufffd" in text


def test_result_is_an_immutable_value() -> None:
    result = OrchidSandboxResult(exit_code=0, stdout="ok", stderr="", duration_ms=12)

    assert result.timed_out is False
    assert result.truncated is False
    with pytest.raises(FrozenInstanceError):
        result.exit_code = 1  # type: ignore[misc]


def test_schema_rejects_a_blank_allowlist_entry() -> None:
    with pytest.raises(ValidationError):
        SandboxConfig(allowlist=[[]])
