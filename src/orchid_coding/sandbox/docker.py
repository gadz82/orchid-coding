"""Docker adapter for :class:`OrchidSandbox`.

One container serves a run: it is created on ``start``, reused by every
``execute`` and removed by ``dispose``. The worktree is the only bind mount, the
Docker socket is never mounted, the root filesystem is read-only, ``/tmp`` is a
tmpfs and the network is off unless the operator changed
``coding.sandbox.network``.

The Docker SDK is an optional extra and is imported lazily, so importing the
package without it succeeds; the first real call fails with
``sandbox_unavailable`` and the install command. The SDK is blocking, so every
Docker call runs in a worker thread and the async port stays responsive.

Only the worktree is mounted, so a git command that needs the worktree's
``.git`` link to the parent repository's admin directory cannot resolve it
inside the container; the host workspace adapter owns git.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import io
import os
import re
import tarfile
import threading
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

from ..config.schema import SandboxConfig
from ..workspace.workspace import OrchidWorkspace
from .base import (
    OrchidSandbox,
    SandboxBuildError,
    SandboxExecutionError,
    SandboxImageMissingError,
    SandboxInvalidError,
    SandboxNotStartedError,
    SandboxStartError,
    SandboxUnavailableError,
)
from .policy import SandboxCommand, SandboxPolicy, validate_relative_path
from .result import OrchidSandboxResult, StreamCapture

__all__ = [
    "CONTAINER_NAME_PREFIX",
    "DOCKERFILE_NAME",
    "ORPHAN_TTL_SECONDS",
    "WORKSPACE_MOUNT",
    "OrchidDockerSandbox",
]

CONTAINER_NAME_PREFIX = "orchid-coding-"
DOCKERFILE_NAME = "Dockerfile.coding"
WORKSPACE_MOUNT = "/workspace"
ORPHAN_TTL_SECONDS = 24 * 60 * 60
DEFAULT_TMPFS_SIZE = "256m"
DOCKER_EXTRA_HINT = "pip install 'orchid-coding[docker]'"

_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*\Z")
_TIMEOUT_EXIT_CODE = 124


def _import_docker() -> Any:
    """Import the optional SDK only when the adapter is actually used."""

    try:
        return importlib.import_module("docker")
    except ModuleNotFoundError as exc:
        if exc.name != "docker":
            raise
        raise SandboxUnavailableError(
            f"the Docker sandbox needs the optional Docker SDK; install it with: {DOCKER_EXTRA_HINT}"
        ) from exc


def _is_not_found(exc: BaseException) -> bool:
    # Detection stays duck-typed so an injected client and a missing SDK produce the same paths.
    return getattr(exc, "status_code", None) == 404 or type(exc).__name__ in {"ImageNotFound", "NotFound"}


def _parse_created(value: object) -> datetime | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return datetime.fromtimestamp(value, tz=UTC)
        except (OverflowError, OSError, ValueError):
            return None
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    # Docker always emits a zone; a naive value is UTC by this convention, not local time.
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


class OrchidDockerSandbox(OrchidSandbox):
    """Runs one worktree in one detached container for the life of a run.

    The image must provide a POSIX ``sleep`` for the idle entrypoint and the
    executables named by ``coding.sandbox.allowlist``; the reference image ships
    git and coreutils for the default allowlist.
    """

    def __init__(
        self,
        *,
        workspace: OrchidWorkspace,
        config: SandboxConfig,
        client: Any | None = None,
        orphan_ttl_seconds: float = ORPHAN_TTL_SECONDS,
    ) -> None:
        if not _RUN_ID.match(workspace.run_id):
            raise SandboxInvalidError(f"run id {workspace.run_id!r} cannot name a Docker container")
        if orphan_ttl_seconds < 0:
            raise SandboxInvalidError("orphan_ttl_seconds must not be negative")
        self._workspace = workspace
        self._config = config
        self._policy = SandboxPolicy(
            allowlist=config.allowlist,
            default_timeout_seconds=float(config.command_timeout_seconds),
        )
        self._client = client
        self._container: Any | None = None
        self._started = False
        self._disposed = False
        self._orphan_ttl_seconds = float(orphan_ttl_seconds)

    @property
    def container_name(self) -> str:
        """The stable name the orphan sweep and the run report rely on."""

        return f"{CONTAINER_NAME_PREFIX}{self._workspace.run_id}"

    @property
    def container(self) -> Any | None:
        """The live Docker container, or ``None`` before start and after dispose."""

        return self._container

    def build_tag(self) -> str:
        """The image tag used when ``Dockerfile.coding`` supplies the image."""

        return f"{self.container_name}:sandbox"

    def dockerfile_path(self) -> Path:
        """Where the repository convention looks for the Dockerfile."""

        return self._workspace.repository / DOCKERFILE_NAME

    def resolve_image(self) -> str:
        """Resolve the configured image or the ``Dockerfile.coding`` build tag.

        The facade calls this at load time so a repository with neither an image
        nor a Dockerfile fails before a worktree or a container exists.
        """

        if self._config.image:
            return self._config.image
        if not self.dockerfile_path().is_file():
            raise SandboxImageMissingError(self._workspace.repository, self._workspace.run_id)
        return self.build_tag()

    def container_options(self) -> dict[str, Any]:
        """Docker create options for this run; pure so tests can assert the policy."""

        options: dict[str, Any] = {
            "name": self.container_name,
            "detach": True,
            "entrypoint": ["sleep", "infinity"],
            "working_dir": WORKSPACE_MOUNT,
            "volumes": {
                str(self._workspace.root.resolve()): {"bind": WORKSPACE_MOUNT, "mode": "rw"},
            },
            "network_mode": self._config.network,
            "read_only": True,
            "tmpfs": {"/tmp": f"rw,size={DEFAULT_TMPFS_SIZE}"},
            "mem_limit": self._config.memory,
            "nano_cpus": int(self._config.cpus * 1_000_000_000),
            "pids_limit": self._config.pids_limit,
            "security_opt": ["no-new-privileges:true"],
            "cap_drop": ["ALL"],
            "init": True,
            "environment": {"HOME": "/tmp"},
        }
        if hasattr(os, "getuid"):
            # Matching the host uid keeps worktree files writable by git on the host after a run.
            options["user"] = f"{os.getuid()}:{os.getgid()}"
        return options

    async def start(self) -> None:
        if self._disposed:
            raise SandboxInvalidError("this sandbox has been disposed; create a new one for another run")
        if self._started:
            return
        await asyncio.to_thread(self._start_sync)

    async def execute(self, argv: Sequence[str], *, timeout: float | None = None) -> OrchidSandboxResult:
        if self._container is None:
            raise SandboxNotStartedError("the sandbox container is not running; call start() first")
        command = self._policy.validate(argv, timeout=timeout)
        return await asyncio.to_thread(self._execute_sync, command)

    async def read_text(self, path: str) -> str:
        relative = validate_relative_path(path)
        if self._container is None:
            raise SandboxNotStartedError("the sandbox container is not running; call start() first")
        return await asyncio.to_thread(self._read_text_sync, relative)

    async def write_text(self, path: str, content: str) -> None:
        relative = validate_relative_path(path)
        if not isinstance(content, str):
            raise SandboxInvalidError("sandbox write_text content must be a string")
        if self._container is None:
            raise SandboxNotStartedError("the sandbox container is not running; call start() first")
        await asyncio.to_thread(self._write_text_sync, relative, content)

    async def dispose(self) -> None:
        if self._disposed:
            return
        self._disposed = True
        self._started = False
        container, self._container = self._container, None
        if container is not None:
            await asyncio.to_thread(self._dispose_sync, container)

    # ── start ─────────────────────────────────────────────────────────────

    def _start_sync(self) -> None:
        client = self._client if self._client is not None else self._connect()
        self._client = client
        self._sweep_orphans(client)
        image = self._resolve_or_build_image(client)
        self._remove_container_named(client, self.container_name)
        options = self.container_options()
        try:
            container = client.containers.create(image, **options)
        except Exception as exc:
            raise SandboxStartError(f"cannot create sandbox container {self.container_name!r}: {exc}") from exc
        try:
            container.start()
        except Exception as exc:
            self._remove_quietly(container)
            raise SandboxStartError(f"cannot start sandbox container {self.container_name!r}: {exc}") from exc
        self._container = container
        self._started = True

    def _connect(self) -> Any:
        docker = _import_docker()
        try:
            client = docker.from_env()
            client.ping()
        except Exception as exc:
            raise SandboxUnavailableError(f"cannot reach the Docker daemon ({exc}); start Docker and retry") from exc
        return client

    def _resolve_or_build_image(self, client: Any) -> str:
        image = self.resolve_image()
        if self._config.image:
            return image
        tag = image
        try:
            client.images.get(tag)
            return tag
        except Exception as exc:
            if not _is_not_found(exc):
                raise SandboxBuildError(f"cannot inspect sandbox image {tag!r}: {exc}") from exc
        self._build_image(client, tag)
        return tag

    def _build_image(self, client: Any, tag: str) -> None:
        try:
            _, logs = client.images.build(
                path=str(self._workspace.repository),
                dockerfile=DOCKERFILE_NAME,
                tag=tag,
                rm=True,
                pull=False,
                labels={"org.orchid.coding.run": self._workspace.run_id},
            )
            for _ in logs:
                pass
        except Exception as exc:
            raise SandboxBuildError(f"cannot build {self.dockerfile_path()} as {tag!r}: {exc}") from exc

    def _sweep_orphans(self, client: Any) -> None:
        try:
            containers = client.containers.list(
                all=True,
                filters={"name": CONTAINER_NAME_PREFIX},
                ignore_removed=True,
            )
        except Exception as exc:
            raise SandboxUnavailableError(f"cannot list sandbox containers: {exc}") from exc
        now = datetime.now(UTC)
        for container in containers:
            name = getattr(container, "name", "") or ""
            if not name.startswith(CONTAINER_NAME_PREFIX) or name == self.container_name:
                continue
            created = _parse_created(container.attrs.get("Created", ""))
            if created is None:
                continue
            # A daemon clock slightly ahead of the host must not make an orphan look future-dated.
            age = max((now - created).total_seconds(), 0.0)
            if age < self._orphan_ttl_seconds:
                continue
            self._remove_container_named(client, name)

    def _remove_container_named(self, client: Any, name: str) -> None:
        try:
            container = client.containers.get(name)
        except Exception as exc:
            if _is_not_found(exc):
                return
            raise SandboxStartError(f"cannot inspect container {name!r}: {exc}") from exc
        self._remove_quietly(container)

    def _remove_quietly(self, container: Any) -> None:
        try:
            container.remove(force=True)
        except Exception as exc:
            if not _is_not_found(exc):
                raise SandboxStartError(f"cannot remove sandbox container: {exc}") from exc

    # ── execute ───────────────────────────────────────────────────────────

    def _execute_sync(self, command: SandboxCommand) -> OrchidSandboxResult:
        container = self._container
        client = self._client
        if container is None or client is None:
            raise SandboxNotStartedError("the sandbox container is not running; call start() first")
        stdout = StreamCapture(self._config.max_output_bytes)
        stderr = StreamCapture(self._config.max_output_bytes)
        timed_out = threading.Event()
        started = time.monotonic()
        try:
            exec_id = client.api.exec_create(container.id, command.argv, stdout=True, stderr=True, tty=False)["Id"]
            stream = client.api.exec_start(exec_id, stream=True, demux=True)
        except Exception as exc:
            raise SandboxExecutionError(f"cannot start sandbox command {command.argv[0]!r}: {exc}") from exc

        def _expire() -> None:
            # Docker has no kill-exec call; the container is force-removed at dispose and
            # pids/memory caps bound the process that outlives its stream.
            timed_out.set()
            with contextlib.suppress(Exception):
                stream.close()

        timer = threading.Timer(command.timeout_seconds, _expire)
        timer.daemon = True
        timer.start()
        try:
            for chunk in stream:
                out_chunk, err_chunk = _split_chunk(chunk)
                if out_chunk:
                    stdout.feed(out_chunk)
                if err_chunk:
                    stderr.feed(err_chunk)
        except Exception as exc:
            if not timed_out.is_set():
                raise SandboxExecutionError(f"sandbox command {command.argv[0]!r} failed: {exc}") from exc
        finally:
            timer.cancel()
            with contextlib.suppress(Exception):
                stream.close()

        duration_ms = int((time.monotonic() - started) * 1000)
        stdout_text, stdout_truncated = stdout.render()
        stderr_text, stderr_truncated = stderr.render()
        if timed_out.is_set():
            return OrchidSandboxResult(
                exit_code=_TIMEOUT_EXIT_CODE,
                stdout=stdout_text,
                stderr=stderr_text,
                duration_ms=duration_ms,
                timed_out=True,
                truncated=stdout_truncated or stderr_truncated,
            )
        try:
            exit_code = client.api.exec_inspect(exec_id).get("ExitCode")
        except Exception as exc:
            raise SandboxExecutionError(f"cannot read the exit code of {command.argv[0]!r}: {exc}") from exc
        return OrchidSandboxResult(
            exit_code=exit_code if exit_code is not None else 1,
            stdout=stdout_text,
            stderr=stderr_text,
            duration_ms=duration_ms,
            timed_out=False,
            truncated=stdout_truncated or stderr_truncated,
        )

    # ── files ─────────────────────────────────────────────────────────────

    def _read_text_sync(self, relative: str) -> str:
        container = self._container
        if container is None:
            raise SandboxNotStartedError("the sandbox container is not running; call start() first")
        target = str(PurePosixPath(WORKSPACE_MOUNT) / relative)
        try:
            stream, _ = container.get_archive(target)
            payload = b"".join(stream)
        except Exception as exc:
            if _is_not_found(exc):
                raise SandboxInvalidError(f"sandbox path {relative!r} does not exist in the worktree") from exc
            raise SandboxExecutionError(f"cannot read {relative!r} from the sandbox: {exc}") from exc
        try:
            with tarfile.open(fileobj=io.BytesIO(payload), mode="r:*") as archive:
                member = next((entry for entry in archive.getmembers() if entry.isfile()), None)
                if member is None:
                    raise SandboxInvalidError(f"sandbox path {relative!r} is not a file")
                extracted = archive.extractfile(member)
                data = extracted.read() if extracted is not None else b""
        except (tarfile.TarError, OSError) as exc:
            raise SandboxExecutionError(f"cannot unpack {relative!r} from the sandbox: {exc}") from exc
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise SandboxInvalidError(f"sandbox path {relative!r} is not UTF-8 text") from exc

    def _write_text_sync(self, relative: str, content: str) -> None:
        container = self._container
        if container is None:
            raise SandboxNotStartedError("the sandbox container is not running; call start() first")
        data = content.encode("utf-8")
        payload = _tar_with_file(relative, data)
        try:
            container.put_archive(WORKSPACE_MOUNT, payload)
        except Exception as exc:
            raise SandboxExecutionError(f"cannot write {relative!r} into the sandbox: {exc}") from exc

    # ── dispose ───────────────────────────────────────────────────────────

    def _dispose_sync(self, container: Any) -> None:
        try:
            container.remove(force=True)
        except Exception as exc:
            if not _is_not_found(exc):
                raise SandboxExecutionError(f"cannot remove sandbox container: {exc}") from exc


def _split_chunk(chunk: Any) -> tuple[bytes, bytes]:
    if isinstance(chunk, tuple):
        out_chunk, err_chunk = chunk
        return out_chunk or b"", err_chunk or b""
    return chunk or b"", b""


def _tar_with_file(relative: str, data: bytes) -> bytes:
    """Build a tar whose member names keep the write inside ``/workspace``."""

    parts = PurePosixPath(relative).parts
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for index in range(1, len(parts)):
            directory = PurePosixPath(*parts[:index])
            info = tarfile.TarInfo(name=str(directory))
            info.type = tarfile.DIRTYPE
            info.mode = 0o755
            info.mtime = int(time.time())
            _apply_owner(info)
            archive.addfile(info)
        info = tarfile.TarInfo(name=relative)
        info.size = len(data)
        info.mode = 0o644
        info.mtime = int(time.time())
        _apply_owner(info)
        archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def _apply_owner(info: tarfile.TarInfo) -> None:
    if hasattr(os, "getuid"):
        info.uid = os.getuid()
        info.gid = os.getgid()
