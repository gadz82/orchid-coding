"""The sandbox port.

The run session depends on :class:`OrchidSandbox` and never on Docker. This
module imports the standard library only, so a fake sandbox replaces the Docker
adapter in unit tests without the optional SDK, and a future executor can
implement the same five calls.

Failures carry a stable ``code``; the facade maps it to a CLI exit code and the
report records it unchanged.
"""

from __future__ import annotations

import types
from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import ClassVar, Self

from .result import OrchidSandboxResult

__all__ = [
    "OrchidSandbox",
    "SandboxBuildError",
    "SandboxCommandNotAllowedError",
    "SandboxError",
    "SandboxExecutionError",
    "SandboxImageMissingError",
    "SandboxInvalidError",
    "SandboxNotStartedError",
    "SandboxStartError",
    "SandboxUnavailableError",
]


class SandboxError(RuntimeError):
    """Base class for sandbox failures; ``code`` is stable machine output."""

    code: ClassVar[str] = "sandbox_error"


class SandboxUnavailableError(SandboxError):
    """The Docker SDK or the daemon is unavailable, so nothing can run."""

    code: ClassVar[str] = "sandbox_unavailable"


class SandboxImageMissingError(SandboxError):
    """No image is available: neither config, repository file nor a local pull."""

    code: ClassVar[str] = "sandbox_image_missing"

    def __init__(self, repository: Path, run_id: str, *, image: str | None = None) -> None:
        self.repository = Path(repository)
        self.run_id = run_id
        self.image = image
        if image is not None:
            message = (
                f"sandbox image {image!r} is not available locally for run {run_id!r}; "
                f"pull it with `docker pull {image}`, or set coding.sandbox.image to another image"
            )
        else:
            dockerfile = self.repository / "Dockerfile.coding"
            message = f"no sandbox image for run {run_id!r}: set coding.sandbox.image, or add {dockerfile}"
        super().__init__(message)


class SandboxCommandNotAllowedError(SandboxError):
    """The argv is not exec-form, contains shell syntax, or is not allowlisted."""

    code: ClassVar[str] = "command_not_allowed"

    def __init__(self, detail: str, *, argument: str | None = None) -> None:
        self.argument = argument
        super().__init__(detail)


class SandboxInvalidError(SandboxError):
    """A value the sandbox owns (run id, path, timeout) cannot be used safely."""

    code: ClassVar[str] = "sandbox_invalid"


class SandboxNotStartedError(SandboxError):
    """A command was requested before ``start`` or after ``dispose``."""

    code: ClassVar[str] = "sandbox_not_started"


class SandboxStartError(SandboxError):
    """The container could not be created or started."""

    code: ClassVar[str] = "sandbox_start_failed"


class SandboxBuildError(SandboxError):
    """``Dockerfile.coding`` could not be built into the run's image."""

    code: ClassVar[str] = "sandbox_build_failed"


class SandboxExecutionError(SandboxError):
    """The Docker API failed while a command or file operation was in flight."""

    code: ClassVar[str] = "sandbox_execution_failed"


# ORCHID-MEM: 01a26995-fe11-787c-8690-fb5278a8d3bd — Sandbox port; the application asks for a command, never for a container.
class OrchidSandbox(ABC):
    """Port: run one worktree's commands in an isolated container."""

    @abstractmethod
    async def start(self) -> None:
        """Resolve or build the image and start the reusable container."""

    @abstractmethod
    async def execute(self, argv: Sequence[str], *, timeout: float | None = None) -> OrchidSandboxResult:
        """Run one allowlisted exec-form command and capture its bounded output."""

    @abstractmethod
    async def read_text(self, path: str) -> str:
        """Read a UTF-8 file relative to the worktree root."""

    @abstractmethod
    async def write_text(self, path: str, content: str) -> None:
        """Write a UTF-8 file relative to the worktree root."""

    @abstractmethod
    async def dispose(self) -> None:
        """Stop and remove the container; safe to call more than once."""

    def stdio_command(self, argv: Sequence[str], env: Mapping[str, str]) -> tuple[str, ...]:
        """Return the argv that launches one declared stdio process inside the sandbox."""

        raise SandboxError("this sandbox does not support launching a stdio MCP server")

    async def __aenter__(self) -> Self:
        await self.start()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: types.TracebackType | None,
    ) -> None:
        await self.dispose()
