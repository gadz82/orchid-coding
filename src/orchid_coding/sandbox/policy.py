"""Pure command policy for the sandbox.

The interface is argv only. No shell ever parses these values, so a
metacharacter is not quoted: it is evidence that the caller expected a shell
and is rejected before Docker sees the command. A shell executable is refused
even when an operator allowlists it, because ``sh -c`` would turn every later
argument back into a script.

Every function here is pure and runs without Docker, a worktree or an event
loop.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath

from .base import SandboxCommandNotAllowedError, SandboxInvalidError

__all__ = [
    "LAUNCHER_EXECUTABLES",
    "SHELL_EXECUTABLES",
    "SHELL_METACHARACTERS",
    "SandboxCommand",
    "SandboxPolicy",
    "validate_relative_path",
]

# Programs whose purpose is to start or wrap another program. Allowing one would
# let a caller rebuild the shell the policy refuses.
LAUNCHER_EXECUTABLES = frozenset(
    {
        "chroot",
        "env",
        "find",
        "make",
        "nice",
        "nohup",
        "nsenter",
        "script",
        "setsid",
        "stdbuf",
        "su",
        "sudo",
        "timeout",
        "unshare",
        "xargs",
    }
)

# Shells and shell launchers. busybox is included because `busybox sh` is a shell.
SHELL_EXECUTABLES = frozenset(
    {
        "ash",
        "bash",
        "busybox",
        "cmd",
        "cmd.exe",
        "csh",
        "dash",
        "fish",
        "ksh",
        "mksh",
        "powershell",
        "powershell.exe",
        "pwsh",
        "pwsh.exe",
        "sh",
        "tcsh",
        "yash",
        "zsh",
    }
)

# A shell is harmless until one of these turns the next argument into a script.
_SHELL_COMMAND_FLAGS = frozenset({"-c", "/c", "-command", "--command"})


def _enables_shell_command(flag: str) -> bool:
    lowered = flag.lower()
    if lowered in _SHELL_COMMAND_FLAGS:
        return True
    # POSIX shells combine flags (`-lc`, `-ec`, `-xc`), and any `c` in a short bundle enables -c.
    return lowered.startswith("-") and not lowered.startswith("--") and "c" in lowered


# Characters that only mean something to a shell. Globs are deliberately absent:
# `pytest -k 'test_*'` is a legitimate argv element, and no shell expands it here.
SHELL_METACHARACTERS = ("\0", "\n", "\r", ";", "&", "|", "<", ">", "`", "$", "\\")

_PRINTABLE_METACHARACTERS = {"\0": "\\0", "\n": "\\n", "\r": "\\r", "\\": "\\\\"}


@dataclass(frozen=True, slots=True)
class SandboxCommand:
    """A validated argv and the timeout it must run under."""

    argv: tuple[str, ...]
    timeout_seconds: float


class SandboxPolicy:
    """Validates argv against ``coding.sandbox.allowlist`` before execution."""

    def __init__(self, *, allowlist: Sequence[Sequence[str]], default_timeout_seconds: float) -> None:
        if not math.isfinite(default_timeout_seconds) or default_timeout_seconds <= 0:
            raise SandboxInvalidError("sandbox.command_timeout_seconds must be a positive finite number")
        self._allowlist = _normalise_allowlist(allowlist)
        self._default_timeout_seconds = float(default_timeout_seconds)

    @property
    def allowlist(self) -> tuple[tuple[str, ...], ...]:
        """The accepted argv prefixes, normalised to tuples."""

        return self._allowlist

    def validate(self, argv: Sequence[str], *, timeout: float | None = None) -> SandboxCommand:
        """Return the normalised command or raise a typed policy error."""

        arguments = _coerce_argv(argv)
        for argument in arguments:
            _reject_shell_syntax(argument)
        _reject_shell_invocation(arguments)
        _reject_launcher(arguments[0])
        _reject_unlisted(arguments, self._allowlist)
        return SandboxCommand(arguments, _resolve_timeout(timeout, self._default_timeout_seconds))


def _normalise_allowlist(allowlist: Sequence[Sequence[str]]) -> tuple[tuple[str, ...], ...]:
    if isinstance(allowlist, (str, bytes, bytearray)):
        raise SandboxInvalidError("coding.sandbox.allowlist must be a list of argv lists, not a string")
    entries: list[tuple[str, ...]] = []
    for index, entry in enumerate(allowlist):
        if isinstance(entry, (str, bytes, bytearray)):
            raise SandboxInvalidError(f"sandbox.allowlist[{index}] must be an argv list, not a string")
        try:
            values = tuple(entry)
        except TypeError as exc:
            raise SandboxInvalidError(f"sandbox.allowlist[{index}] must be an argv list") from exc
        if not values:
            raise SandboxInvalidError(f"sandbox.allowlist[{index}] must not be empty")
        if any(not isinstance(value, str) or not value.strip() for value in values):
            raise SandboxInvalidError(f"sandbox.allowlist[{index}] must contain non-empty strings")
        entries.append(values)
    return tuple(entries)


def _coerce_argv(argv: Sequence[str]) -> tuple[str, ...]:
    if isinstance(argv, (str, bytes, bytearray)):
        raise SandboxCommandNotAllowedError(
            "sandbox commands are exec-form argv lists; a string would need a shell to split it"
        )
    try:
        arguments = tuple(argv)
    except TypeError as exc:
        raise SandboxCommandNotAllowedError(
            f"sandbox command must be an iterable of strings, not {type(argv).__name__}"
        ) from exc
    if not arguments:
        raise SandboxCommandNotAllowedError("sandbox command argv is empty")
    for index, argument in enumerate(arguments):
        if not isinstance(argument, str):
            raise SandboxCommandNotAllowedError(
                f"sandbox argv[{index}] must be a string, not {type(argument).__name__}"
            )
        if not argument.strip():
            raise SandboxCommandNotAllowedError(f"sandbox argv[{index}] is blank")
    return arguments


def _reject_shell_syntax(argument: str) -> None:
    for character in SHELL_METACHARACTERS:
        if character in argument:
            printable = _PRINTABLE_METACHARACTERS.get(character, character)
            raise SandboxCommandNotAllowedError(
                f"sandbox argument {argument!r} contains the shell metacharacter {printable!r}; "
                "commands are exec-form argv, not shell strings",
                argument=argument,
            )


def _reject_shell_invocation(arguments: tuple[str, ...]) -> None:
    for index, argument in enumerate(arguments):
        name = _executable_name(argument)
        if name not in SHELL_EXECUTABLES:
            continue
        if index == 0:
            raise SandboxCommandNotAllowedError(
                f"sandbox executable {argument!r} is a shell; the interface is exec-form argv and cannot use sh -c",
                argument=argument,
            )
        if index + 1 < len(arguments) and _enables_shell_command(arguments[index + 1]):
            raise SandboxCommandNotAllowedError(
                f"sandbox argument {argument!r} is a shell invoked with {arguments[index + 1]!r}; "
                "the interface is exec-form argv and cannot use sh -c",
                argument=argument,
            )


def _reject_launcher(executable: str) -> None:
    name = _executable_name(executable)
    if name in LAUNCHER_EXECUTABLES:
        raise SandboxCommandNotAllowedError(
            f"sandbox executable {executable!r} is a process launcher; the sandbox runs one argv directly, "
            "not a wrapper that rebuilds command execution",
            argument=executable,
        )


def _executable_name(value: str) -> str:
    # A Windows-style path is normalised too, so `C:\Windows\System32\cmd.exe` cannot slip through.
    return PurePosixPath(value.replace("\\", "/")).name.lower()


def _reject_unlisted(arguments: tuple[str, ...], allowlist: tuple[tuple[str, ...], ...]) -> None:
    for entry in allowlist:
        if arguments[: len(entry)] == entry:
            return
    accepted = ", ".join(" ".join(entry) for entry in allowlist) or "(empty)"
    raise SandboxCommandNotAllowedError(
        f"sandbox command {arguments[0]!r} is not in coding.sandbox.allowlist; accepted prefixes: {accepted}",
        argument=arguments[0],
    )


def _resolve_timeout(timeout: float | None, default: float) -> float:
    if timeout is None:
        return default
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout):
        raise SandboxInvalidError("sandbox command timeout must be a positive finite number of seconds")
    if timeout <= 0:
        raise SandboxInvalidError("sandbox command timeout must be a positive finite number of seconds")
    return float(timeout)


def validate_relative_path(path: str) -> str:
    """Return a normalised POSIX path that cannot escape the worktree root."""

    if not isinstance(path, str) or not path.strip():
        raise SandboxInvalidError("sandbox path must be a non-empty string")
    if "\0" in path:
        raise SandboxInvalidError("sandbox path must not contain a NUL byte")
    # Backslashes are treated as separators so `..\..\etc` is caught on every host.
    candidate = PurePosixPath(path.replace("\\", "/"))
    if candidate.is_absolute():
        raise SandboxInvalidError(f"sandbox path {path!r} must be relative to the worktree")
    parts = [part for part in candidate.parts if part not in ("", ".")]
    if not parts or ".." in parts:
        raise SandboxInvalidError(f"sandbox path {path!r} must stay inside the worktree")
    return "/".join(parts)
