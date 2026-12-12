"""Trusted host tools: declaration, executable resolution and pinned hashes.

Host execution exists only because an operator declared the command. The
declaration is not the trust boundary: the resolved executable is. A bare
program name is resolved on ``PATH``; an executable outside ``PATH`` is named by
an absolute environment variable, never by a path relative to the worktree,
because a fresh worktree does not contain the ignored directories a
repository-local binary lives in.

The resolved binary is hashed when the policy loads and re-hashed before its
first use. A mismatch disables the declaration for the rest of the process
instead of hashing the binary again on every call. Prefix matching is exact argv
equality: there is no glob and no prefix-of-a-prefix admission.
"""

from __future__ import annotations

import hashlib
import math
import os
import re
import shutil
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, ClassVar, Literal

if TYPE_CHECKING:
    from ..config.schema import CodingConfig, HostToolConfig

__all__ = [
    "DisabledHostTool",
    "HostTool",
    "HostToolCommand",
    "HostToolError",
    "HostToolHashMismatchError",
    "HostToolNotDeclaredError",
    "HostToolPolicy",
    "HostToolPrefixMismatchError",
    "HostToolUnavailableError",
]

_SHA256 = re.compile(r"[0-9a-fA-F]{64}\Z")
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_ENV_REFERENCE = re.compile(r"^\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))$")
_HASH_CHUNK = 1024 * 1024


class HostToolError(RuntimeError):
    """Base class for host tool failures; ``code`` is stable machine output."""

    code: ClassVar[str] = "host_tool_error"

    def __init__(self, detail: str, *, tool: str | None = None) -> None:
        self.tool = tool
        super().__init__(detail)


class HostToolNotDeclaredError(HostToolError):
    """No ``coding.host_tools`` entry admits the requested executable."""

    code: ClassVar[str] = "host_tool_not_declared"


class HostToolPrefixMismatchError(HostToolError):
    """The executable is declared, but the leading arguments do not match."""

    code: ClassVar[str] = "host_tool_prefix_mismatch"


class HostToolHashMismatchError(HostToolError):
    """The resolved executable no longer matches the pinned SHA-256."""

    code: ClassVar[str] = "host_tool_hash_mismatch"

    def __init__(
        self,
        tool: str,
        *,
        expected: str,
        actual: str,
        path: Path | str | None = None,
        detail: str | None = None,
    ) -> None:
        self.expected = expected
        self.actual = actual
        self.path = path
        message = detail or (
            f"host tool {tool!r} is disabled: executable {path} has SHA-256 {actual}, "
            f"but coding.host_tools pinned {expected}; restore the binary or update the pin"
        )
        super().__init__(message, tool=tool)


class HostToolUnavailableError(HostToolError):
    """The executable cannot be resolved, read or started."""

    code: ClassVar[str] = "host_tool_unavailable"


@dataclass(frozen=True, slots=True)
class DisabledHostTool:
    """A declaration the operator can see but the executor will not run."""

    name: str
    code: str
    detail: str


@dataclass(frozen=True, slots=True)
class HostTool:
    """A command the operator trusted, with the executable pinned by hash.

    ``argv_prefix[0]`` is either a bare program name or ``$NAME``/``${NAME}``
    naming an environment variable whose value must be an absolute path.
    """

    name: str
    argv_prefix: tuple[str, ...]
    executable_sha256: str
    cwd: Literal["repository", "worktree"] = "repository"
    timeout_seconds: float = 300.0
    env_allowlist: tuple[str, ...] = ()
    requires_approval: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("host tool name must be non-empty")
        if isinstance(self.argv_prefix, (str, bytes, bytearray)) or not self.argv_prefix:
            raise ValueError("host tool argv_prefix must be a non-empty argv list")
        prefix = tuple(self.argv_prefix)
        if any(not isinstance(argument, str) or not argument.strip() for argument in prefix):
            raise ValueError("host tool argv_prefix must contain non-empty strings")
        if not isinstance(self.executable_sha256, str) or not _SHA256.match(self.executable_sha256):
            raise ValueError("host tool executable_sha256 must be a 64-character SHA-256 hex digest")
        if self.cwd not in ("repository", "worktree"):
            raise ValueError("host tool cwd must be 'repository' or 'worktree'")
        if isinstance(self.timeout_seconds, bool) or not isinstance(self.timeout_seconds, (int, float)):
            raise TypeError("host tool timeout_seconds must be a positive number")
        if not math.isfinite(self.timeout_seconds) or self.timeout_seconds <= 0:
            raise ValueError("host tool timeout_seconds must be a positive finite number")
        if isinstance(self.env_allowlist, (str, bytes, bytearray)):
            raise TypeError("host tool env_allowlist must be a list of variable names")
        env_allowlist = tuple(self.env_allowlist)
        for variable in env_allowlist:
            if not isinstance(variable, str) or not _ENV_NAME.match(variable):
                raise ValueError(f"host tool env_allowlist entry {variable!r} is not an environment variable name")
        if not isinstance(self.requires_approval, bool):
            raise TypeError("host tool requires_approval must be a boolean")
        object.__setattr__(self, "argv_prefix", prefix)
        object.__setattr__(self, "executable_sha256", self.executable_sha256.lower())
        object.__setattr__(self, "timeout_seconds", float(self.timeout_seconds))
        object.__setattr__(self, "env_allowlist", env_allowlist)

    @classmethod
    def from_config(cls, config: HostToolConfig) -> HostTool:
        """Build the value object from one validated ``coding.host_tools`` entry."""

        return cls(
            name=config.name,
            argv_prefix=tuple(config.argv_prefix),
            executable_sha256=config.executable_sha256,
            cwd=config.cwd,
            timeout_seconds=config.timeout_seconds,
            env_allowlist=tuple(config.env_allowlist),
            requires_approval=config.requires_approval,
        )


@dataclass(frozen=True, slots=True)
class HostToolCommand:
    """A resolved invocation: the executable is the one that was verified."""

    tool: HostTool
    executable: Path
    argv: tuple[str, ...]
    cwd: Literal["repository", "worktree"]
    timeout_seconds: float


# ORCHID-MEM: 01a26996-0113-7885-b60c-690d328db6a2 — Trusted host CLI policy: empty default, argv prefix, SHA-256 pin and env allowlist.
class HostToolPolicy:
    """The declared host surface: resolve, verify and match, never spawn.

    Unavailable or hash-mismatched declarations stay visible in :attr:`disabled`
    so the operator can see why a tool will not run.
    """

    def __init__(
        self,
        tools: Sequence[HostTool | HostToolConfig] = (),
        *,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        source = os.environ if environ is None else environ
        self._environ = {str(name): str(value) for name, value in source.items()}
        self._tools: dict[str, HostTool] = {}
        self._executables: dict[str, Path] = {}
        self._disabled: dict[str, HostToolError] = {}
        self._verified: set[str] = set()
        self._lock = threading.Lock()
        prefixes: set[tuple[str, ...]] = set()
        for entry in tools:
            tool = entry if isinstance(entry, HostTool) else HostTool.from_config(entry)
            if tool.name in self._tools:
                raise ValueError(f"host tool names must be unique; repeated {tool.name!r}")
            if tool.argv_prefix in prefixes:
                raise ValueError(f"host tool argv prefixes must be unique; repeated {' '.join(tool.argv_prefix)!r}")
            prefixes.add(tool.argv_prefix)
            self._tools[tool.name] = tool
            try:
                executable = self._resolve_executable(tool)
                actual = self._hash_executable(tool, executable)
            except HostToolError as exc:
                self._disabled[tool.name] = exc
                continue
            if actual != tool.executable_sha256:
                self._disabled[tool.name] = HostToolHashMismatchError(
                    tool.name,
                    expected=tool.executable_sha256,
                    actual=actual,
                    path=executable,
                )
                continue
            self._executables[tool.name] = executable

    @classmethod
    def from_configs(
        cls,
        tools: Sequence[HostTool | HostToolConfig],
        *,
        environ: Mapping[str, str] | None = None,
    ) -> HostToolPolicy:
        """Load a policy from validated ``coding.host_tools`` entries."""

        return cls(tools, environ=environ)

    @classmethod
    def from_config(cls, config: CodingConfig, *, environ: Mapping[str, str] | None = None) -> HostToolPolicy:
        """Load a policy from a validated ``coding:`` block."""

        return cls(config.host_tools, environ=environ)

    @property
    def environ(self) -> Mapping[str, str]:
        """The environment snapshot used for resolution and allowlisted values."""

        return MappingProxyType(self._environ)

    @property
    def declared(self) -> tuple[HostTool, ...]:
        """Every declaration, in configuration order, enabled or not."""

        return tuple(self._tools.values())

    @property
    def enabled(self) -> tuple[HostTool, ...]:
        """The declarations that resolved and still match their pinned hash."""

        with self._lock:
            return tuple(tool for name, tool in self._tools.items() if name not in self._disabled)

    @property
    def disabled(self) -> tuple[DisabledHostTool, ...]:
        """Declarations that will not run, with the reason the operator must fix."""

        with self._lock:
            snapshot = tuple(self._disabled.items())
        return tuple(DisabledHostTool(name=name, code=error.code, detail=str(error)) for name, error in snapshot)

    def is_enabled(self, name: str) -> bool:
        """Return whether ``name`` is declared and currently usable."""

        with self._lock:
            return name in self._tools and name not in self._disabled

    def resolve(self, argv: Sequence[str]) -> HostToolCommand:
        """Match and verify one invocation, or raise a typed refusal."""

        arguments = _coerce_argv(argv)
        tool = self._match(arguments)
        with self._lock:
            disabled = self._disabled.get(tool.name)
            if disabled is not None:
                raise disabled
            executable = self._executables.get(tool.name)
            if tool.name not in self._verified:
                executable = self._verify(tool)
            if executable is None:
                raise HostToolUnavailableError(
                    f"host tool {tool.name!r} has no resolved executable",
                    tool=tool.name,
                )
        return HostToolCommand(
            tool=tool,
            executable=executable,
            # Spawn the exact file that was hashed, not a second PATH lookup.
            argv=(str(executable), *arguments[1:]),
            cwd=tool.cwd,
            timeout_seconds=float(tool.timeout_seconds),
        )

    def _match(self, arguments: tuple[str, ...]) -> HostTool:
        matches = [tool for tool in self._tools.values() if arguments[: len(tool.argv_prefix)] == tool.argv_prefix]
        if matches:
            # The longest declaration wins so a generic `git` entry cannot shadow `git status`.
            return max(matches, key=lambda tool: len(tool.argv_prefix))
        executable_matches = [tool for tool in self._tools.values() if tool.argv_prefix[0] == arguments[0]]
        accepted = (
            ", ".join(" ".join(tool.argv_prefix) for tool in executable_matches) if executable_matches else "(none)"
        )
        if executable_matches:
            raise HostToolPrefixMismatchError(
                f"argv {list(arguments)!r} does not match an exact declared prefix for {arguments[0]!r}; "
                f"accepted prefixes: {accepted}",
                tool=arguments[0],
            )
        declared = ", ".join(" ".join(tool.argv_prefix) for tool in self._tools.values()) or "(none)"
        raise HostToolNotDeclaredError(
            f"host executable {arguments[0]!r} is not declared in coding.host_tools; declared prefixes: {declared}",
            tool=arguments[0],
        )

    def _verify(self, tool: HostTool) -> Path:
        try:
            executable = self._resolve_executable(tool)
            actual = self._hash_executable(tool, executable)
        except HostToolError as exc:
            self._disabled[tool.name] = exc
            raise
        if actual != tool.executable_sha256:
            error = HostToolHashMismatchError(
                tool.name,
                expected=tool.executable_sha256,
                actual=actual,
                path=executable,
            )
            self._disabled[tool.name] = error
            raise error
        self._executables[tool.name] = executable
        self._verified.add(tool.name)
        return executable

    def _resolve_executable(self, tool: HostTool) -> Path:
        try:
            return self._locate_executable(tool)
        except HostToolError:
            raise
        except (OSError, RuntimeError, ValueError) as exc:
            # Symlink loops and invalid path values surface as these three types.
            raise HostToolUnavailableError(
                f"host tool {tool.name!r}: executable cannot be resolved: {exc}",
                tool=tool.name,
            ) from exc

    def _locate_executable(self, tool: HostTool) -> Path:
        reference = tool.argv_prefix[0]
        reference_match = _ENV_REFERENCE.fullmatch(reference)
        if reference_match is not None:
            variable = reference_match.group(1) or reference_match.group(2)
            value = self._environ.get(variable)
            if value is None or not value.strip():
                raise HostToolUnavailableError(
                    f"host tool {tool.name!r} names ${variable}, but the environment variable is not set",
                    tool=tool.name,
                )
            candidate = Path(value)
            if not candidate.is_absolute():
                raise HostToolUnavailableError(
                    f"host tool {tool.name!r}: ${variable} must be an absolute executable path, got {value!r}; "
                    "worktree-relative executables are not allowed",
                    tool=tool.name,
                )
            return _require_executable(candidate, tool.name)
        if "/" in reference or "\\" in reference or Path(reference).is_absolute():
            raise HostToolUnavailableError(
                f"host tool {tool.name!r}: {reference!r} is a path; declare a bare program name resolved on PATH "
                "or an absolute path in an environment variable, never a worktree-relative path",
                tool=tool.name,
            )
        search_path = self._environ.get("PATH")
        if search_path is None:
            raise HostToolUnavailableError(
                f"host tool {tool.name!r}: PATH is not present in the supplied environment; "
                "a bare program name cannot be resolved",
                tool=tool.name,
            )
        found = shutil.which(reference, path=search_path)
        if found is None:
            raise HostToolUnavailableError(
                f"host tool {tool.name!r}: executable {reference!r} is not on PATH",
                tool=tool.name,
            )
        candidate = Path(found)
        if not candidate.is_absolute():
            raise HostToolUnavailableError(
                f"host tool {tool.name!r}: PATH resolved {reference!r} to the relative path {found!r}; "
                "only absolute PATH entries are trusted",
                tool=tool.name,
            )
        return _require_executable(candidate, tool.name)

    @staticmethod
    def _hash_executable(tool: HostTool, executable: Path) -> str:
        try:
            return _sha256_file(executable)
        except (OSError, RuntimeError, ValueError) as exc:
            raise HostToolUnavailableError(
                f"host tool {tool.name!r}: cannot hash executable {executable}: {exc}",
                tool=tool.name,
            ) from exc


def _require_executable(candidate: Path, tool: str) -> Path:
    try:
        resolved = candidate.expanduser().resolve(strict=True)
    except (OSError, RuntimeError, ValueError) as exc:
        raise HostToolUnavailableError(
            f"host tool {tool!r}: executable {candidate} cannot be resolved: {exc}",
            tool=tool,
        ) from exc
    if not resolved.is_file():
        raise HostToolUnavailableError(
            f"host tool {tool!r}: executable {resolved} is not a regular file",
            tool=tool,
        )
    if os.name == "posix" and not os.access(resolved, os.X_OK):
        raise HostToolUnavailableError(
            f"host tool {tool!r}: executable {resolved} is not executable",
            tool=tool,
        )
    return resolved


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(_HASH_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _coerce_argv(argv: Sequence[str]) -> tuple[str, ...]:
    if isinstance(argv, (str, bytes, bytearray)):
        raise HostToolNotDeclaredError(
            "host tool commands are exec-form argv lists; a string would need a shell to split it"
        )
    try:
        arguments = tuple(argv)
    except TypeError as exc:
        raise HostToolNotDeclaredError(
            f"host tool command must be an iterable of strings, not {type(argv).__name__}"
        ) from exc
    if not arguments:
        raise HostToolNotDeclaredError("host tool command argv is empty")
    for index, argument in enumerate(arguments):
        if not isinstance(argument, str):
            raise HostToolNotDeclaredError(f"host tool argv[{index}] must be a string, not {type(argument).__name__}")
        if not argument.strip():
            raise HostToolNotDeclaredError(f"host tool argv[{index}] is blank")
        if _has_control_characters(argument):
            raise HostToolNotDeclaredError(f"host tool argv[{index}] contains a NUL or control character")
    return arguments


def _has_control_characters(value: str) -> bool:
    return any(character < " " or "\x7f" <= character <= "\x9f" for character in value)
