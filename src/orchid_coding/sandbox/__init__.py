"""The sandbox port, its pure command policy and the bounded result value.

The Docker adapter lives in :mod:`orchid_coding.sandbox.docker` and is imported
explicitly by the composition root, so importing the port never loads Pydantic,
a worktree or the optional SDK.
"""

from __future__ import annotations

from .base import (
    OrchidSandbox,
    SandboxBuildError,
    SandboxCommandNotAllowedError,
    SandboxError,
    SandboxExecutionError,
    SandboxImageMissingError,
    SandboxInvalidError,
    SandboxNotStartedError,
    SandboxStartError,
    SandboxUnavailableError,
)
from .policy import (
    LAUNCHER_EXECUTABLES,
    SHELL_EXECUTABLES,
    SHELL_METACHARACTERS,
    SandboxCommand,
    SandboxPolicy,
    validate_relative_path,
)
from .result import OrchidSandboxResult, StreamCapture

__all__ = [
    "LAUNCHER_EXECUTABLES",
    "SHELL_EXECUTABLES",
    "SHELL_METACHARACTERS",
    "OrchidSandbox",
    "OrchidSandboxResult",
    "SandboxBuildError",
    "SandboxCommand",
    "SandboxCommandNotAllowedError",
    "SandboxError",
    "SandboxExecutionError",
    "SandboxImageMissingError",
    "SandboxInvalidError",
    "SandboxNotStartedError",
    "SandboxPolicy",
    "SandboxStartError",
    "SandboxUnavailableError",
    "StreamCapture",
    "validate_relative_path",
]
