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

A timed-out or cancelled command ends the container, not just the read: the
process would otherwise keep running under the caps. The next ``execute``
recreates the container lazily from the same image. Disk written through the
worktree bind mount is **not** quota-bound in v0; the operator owns storage.

Only the worktree is mounted, so a git command that needs the worktree's
``.git`` link to the parent repository's admin directory cannot resolve it
inside the container; the host workspace adapter owns git.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import io
import math
import os
import re
import shutil
import tarfile
import threading
import time
from collections.abc import Mapping, Sequence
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
    "MAX_TEXT_BYTES",
    "MIN_CPUS",
    "ORPHAN_TTL_SECONDS",
    "RUN_LABEL",
    "SANDBOX_LABEL",
    "SHM_SIZE",
    "WORKSPACE_MOUNT",
    "OrchidDockerSandbox",
]

CONTAINER_NAME_PREFIX = "orchid-coding-"
DOCKERFILE_NAME = "Dockerfile.coding"
WORKSPACE_MOUNT = "/workspace"
ORPHAN_TTL_SECONDS = 24 * 60 * 60
DEFAULT_TMPFS_SIZE = "256m"
SHM_SIZE = "256m"
MAX_TEXT_BYTES = 4 * 1024 * 1024
MIN_CPUS = 0.01
SANDBOX_LABEL = "org.orchid.coding.sandbox"
RUN_LABEL = "org.orchid.coding.run"
DOCKER_EXTRA_HINT = "pip install 'orchid-coding[docker]'"

_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*\Z")
_REPOSITORY_COMPONENT = re.compile(r"[a-z0-9]+(?:[._-][a-z0-9]+)*\Z")
_MEMORY = re.compile(r"(\d+(?:\.\d+)?)([bkmg])\Z", re.IGNORECASE)
_MEMORY_UNITS = {"b": 1, "k": 1024, "m": 1024**2, "g": 1024**3}
_TIMEOUT_EXIT_CODE = 124
_TERMINAL_CLEANUP_SECONDS = 30.0
_TEXT_TAR_OVERHEAD = 64 * 1024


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


def _memory_bytes(value: str) -> int:
    match = _MEMORY.match(value)
    if match is None:
        raise SandboxInvalidError(f"coding.sandbox.memory {value!r} is not a Docker size such as '512m' or '4g'")
    number, unit = match.groups()
    amount = float(number) * _MEMORY_UNITS[unit.lower()]
    if not math.isfinite(amount) or amount < 1:
        raise SandboxInvalidError(f"coding.sandbox.memory {value!r} must be greater than zero")
    return int(amount)


def _finite_cpus(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < MIN_CPUS:
        raise SandboxInvalidError(f"coding.sandbox.cpus must be a finite number of at least {MIN_CPUS}")
    return float(value)


def _sanitize_repository(run_id: str) -> str:
    value = re.sub(r"[^a-z0-9._-]+", "-", run_id.lower())
    value = re.sub(r"[._-]{2,}", "-", value)
    value = value.strip("._-")
    if not value:
        value = "run"
    if not _REPOSITORY_COMPONENT.match(value):
        raise SandboxInvalidError(f"run id {run_id!r} cannot be sanitised into a Docker repository name")
    return value


# ORCHID-MEM: 01a26995-fe5e-7689-b06a-82867d19094b — Docker adapter: one locked-down container per run, exec-form commands only.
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
        max_text_bytes: int = MAX_TEXT_BYTES,
    ) -> None:
        if not _RUN_ID.match(workspace.run_id):
            raise SandboxInvalidError(f"run id {workspace.run_id!r} cannot name a Docker container")
        if (
            isinstance(orphan_ttl_seconds, bool)
            or not isinstance(orphan_ttl_seconds, (int, float))
            or not math.isfinite(orphan_ttl_seconds)
            or orphan_ttl_seconds < 0
        ):
            raise SandboxInvalidError("orphan_ttl_seconds must be a finite non-negative number")
        if isinstance(max_text_bytes, bool) or not isinstance(max_text_bytes, int) or max_text_bytes < 1:
            raise SandboxInvalidError("max_text_bytes must be a positive integer")
        self._workspace = workspace
        self._config = config
        self._policy = SandboxPolicy(
            allowlist=config.allowlist,
            default_timeout_seconds=float(config.command_timeout_seconds),
        )
        self._memory_bytes = _memory_bytes(config.memory)
        self._cpus = _finite_cpus(config.cpus)
        self._run_component = _sanitize_repository(workspace.run_id)
        self._max_text_bytes = max_text_bytes
        self._orphan_ttl_seconds = float(orphan_ttl_seconds)
        self._client = client
        self._owns_client = client is None
        self._container: Any | None = None
        self._started = False
        self._disposed = False
        self._lock = asyncio.Lock()

    @property
    def container_name(self) -> str:
        """The stable name the orphan sweep and the run report rely on."""

        return f"{CONTAINER_NAME_PREFIX}{self._workspace.run_id}"

    @property
    def container(self) -> Any | None:
        """The live Docker container, or ``None`` before start and after a terminal cleanup."""

        return self._container

    def build_tag(self) -> str:
        """The image tag used when ``Dockerfile.coding`` supplies the image."""

        return f"{CONTAINER_NAME_PREFIX}{self._run_component}:sandbox"

    def dockerfile_path(self) -> Path:
        """Where the repository convention looks for the Dockerfile."""

        return self._workspace.repository / DOCKERFILE_NAME

    def resolve_image(self) -> str:
        """Resolve the configured image or the ``Dockerfile.coding`` build tag.

        The sandbox calls this at start, before creating the container. A
        repository with neither an image nor a Dockerfile fails the start; the
        facade then disposes the worktree it created for the run, unless
        ``workspace.keep_worktree`` keeps it.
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
            "shm_size": SHM_SIZE,
            "mem_limit": self._memory_bytes,
            "nano_cpus": int(self._cpus * 1_000_000_000),
            "pids_limit": self._config.pids_limit,
            "security_opt": ["no-new-privileges:true"],
            "cap_drop": ["ALL"],
            "init": True,
            "environment": {"HOME": "/tmp"},
            "labels": {SANDBOX_LABEL: "1", RUN_LABEL: self._workspace.run_id},
            "ulimits": [{"Name": "core", "Soft": 0, "Hard": 0}],
        }
        if hasattr(os, "getuid"):
            # Matching the host uid keeps worktree files writable by git on the host after a run.
            options["user"] = f"{os.getuid()}:{os.getgid()}"
        return options

    # ── lifecycle ─────────────────────────────────────────────────────────

    async def start(self) -> None:
        async with self._lock:
            if self._disposed:
                raise SandboxInvalidError("this sandbox has been disposed; create a new one for another run")
            if self._container is not None:
                return
            await asyncio.to_thread(self._start_sync)

    async def execute(self, argv: Sequence[str], *, timeout: float | None = None) -> OrchidSandboxResult:
        command = self._policy.validate(argv, timeout=timeout)
        async with self._lock:
            try:
                await self._ensure_container()
                return await asyncio.to_thread(self._execute_sync, command)
            except asyncio.CancelledError:
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(self._abort_sync)
                raise

    def stdio_command(self, argv: Sequence[str], env: Mapping[str, str]) -> tuple[str, ...]:
        """Launch the declared stdio process inside the running container via docker exec."""

        if self._container is None:
            raise SandboxNotStartedError("the sandbox container is not running; call start() first")
        command = [str(part) for part in argv]
        if not command or any(not part or "\x00" in part for part in command):
            raise SandboxInvalidError("stdio command must be a non-empty argv list without NUL bytes")
        if not command[0].startswith("/") and "PATH" not in env:
            raise SandboxInvalidError(
                "stdio command inside the Docker sandbox must use an absolute executable or declare env.PATH"
            )
        for key, value in env.items():
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key) or "\x00" in value:
                raise SandboxInvalidError(f"invalid stdio environment entry {key!r}")
        docker_bin = shutil.which("docker")
        if docker_bin is None:
            raise SandboxUnavailableError("the docker CLI is required to launch a sandboxed stdio MCP server")
        pairs = [f"{key}={value}" for key, value in sorted(env.items())]
        return (
            docker_bin,
            "exec",
            "-i",
            "-w",
            WORKSPACE_MOUNT,
            self.container_name,
            "/usr/bin/env",
            "-i",
            *pairs,
            *command,
        )

    async def read_text(self, path: str) -> str:
        relative = validate_relative_path(path)
        async with self._lock:
            await self._ensure_container()
            return await asyncio.to_thread(self._read_text_sync, relative)

    async def write_text(self, path: str, content: str) -> None:
        relative = validate_relative_path(path)
        if not isinstance(content, str):
            raise SandboxInvalidError("sandbox write_text content must be a string")
        async with self._lock:
            await self._ensure_container()
            await asyncio.to_thread(self._write_text_sync, relative, content)

    async def dispose(self) -> None:
        async with self._lock:
            if self._disposed:
                return
            self._disposed = True
            self._started = False
            container, self._container = self._container, None
            client, self._client = self._client, None
            owns_client = self._owns_client
            try:
                if container is not None:
                    await asyncio.to_thread(self._dispose_sync, container)
            finally:
                if client is not None and owns_client:
                    with contextlib.suppress(Exception):
                        await asyncio.to_thread(client.close)

    async def _ensure_container(self) -> None:
        if self._disposed:
            raise SandboxNotStartedError("the sandbox has been disposed")
        if self._container is not None:
            return
        if not self._started:
            raise SandboxNotStartedError("the sandbox container is not running; call start() first")
        await asyncio.to_thread(self._start_sync)

    # ── start ─────────────────────────────────────────────────────────────

    def _start_sync(self) -> None:
        self._validate_workspace_root()
        if self._client is None:
            self._client = self._connect()
            self._owns_client = True
        client = self._client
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

    def _validate_workspace_root(self) -> Path:
        root = self._workspace.root.resolve()
        if not root.is_dir():
            raise SandboxStartError(
                f"worktree root {root} does not exist or is not a directory; refusing to let Docker create it"
            )
        if root == Path(root.anchor):
            raise SandboxStartError(f"worktree root {root} is a filesystem root; refusing to mount it")
        repository = self._workspace.repository.resolve()
        if root == repository:
            raise SandboxStartError(
                f"worktree root {root} is the repository root; the sandbox must see only the worktree"
            )
        git_admin = repository / ".git"
        if root == git_admin or git_admin in root.parents:
            raise SandboxStartError(f"worktree root {root} is inside the repository git admin directory {git_admin}")
        return root

    def _connect(self) -> Any:
        docker = _import_docker()
        endpoint = os.environ.get("DOCKER_HOST", "")
        if endpoint and not endpoint.startswith(("unix://", "npipe://")):
            raise SandboxUnavailableError(f"v0 supports a local Docker socket only; refusing DOCKER_HOST {endpoint!r}")
        try:
            client = docker.from_env()
        except Exception as exc:
            raise SandboxUnavailableError(f"cannot create the Docker client ({exc})") from exc
        base_url = str(getattr(getattr(client, "api", None), "base_url", "") or "")
        # docker-py rewrites a Unix socket to this local pseudo-URL; anything else is a remote endpoint.
        if not base_url.startswith(("unix://", "npipe://", "http+docker://localhost")):
            with contextlib.suppress(Exception):
                client.close()
            raise SandboxUnavailableError(
                f"v0 supports a local Docker socket only; refusing Docker endpoint {base_url!r}"
            )
        try:
            client.ping()
        except Exception as exc:
            with contextlib.suppress(Exception):
                client.close()
            raise SandboxUnavailableError(f"cannot reach the Docker daemon ({exc}); start Docker and retry") from exc
        return client

    def _resolve_or_build_image(self, client: Any) -> str:
        image = self.resolve_image()
        if self._config.image:
            self._require_local_image(client, image)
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

    def _require_local_image(self, client: Any, image: str) -> None:
        try:
            client.images.get(image)
        except Exception as exc:
            if _is_not_found(exc):
                raise SandboxImageMissingError(self._workspace.repository, self._workspace.run_id, image=image) from exc
            raise SandboxUnavailableError(f"cannot inspect sandbox image {image!r}: {exc}") from exc

    def _build_image(self, client: Any, tag: str) -> None:
        try:
            _, logs = client.images.build(
                path=str(self._workspace.repository),
                dockerfile=DOCKERFILE_NAME,
                tag=tag,
                rm=True,
                pull=False,
                labels={RUN_LABEL: self._workspace.run_id},
            )
            for _ in logs:
                pass
        except Exception as exc:
            raise SandboxBuildError(f"cannot build {self.dockerfile_path()} as {tag!r}: {exc}") from exc

    def _sweep_orphans(self, client: Any) -> None:
        try:
            containers = client.containers.list(
                all=True,
                filters={"label": f"{SANDBOX_LABEL}=1", "name": CONTAINER_NAME_PREFIX},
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
            container.remove(force=True, v=True)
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
        cleanup_done = threading.Event()
        started = time.monotonic()
        try:
            exec_id = client.api.exec_create(container.id, command.argv, stdout=True, stderr=True, tty=False)["Id"]
            stream = client.api.exec_start(exec_id, stream=True, demux=True)
        except Exception as exc:
            raise SandboxExecutionError(f"cannot start sandbox command {command.argv[0]!r}: {exc}") from exc

        def _expire() -> None:
            # Closing the stream stops the read; killing the container stops the process.
            timed_out.set()
            with contextlib.suppress(Exception):
                stream.close()
            try:
                with contextlib.suppress(Exception):
                    container.kill()
                with contextlib.suppress(Exception):
                    container.remove(force=True, v=True)
            finally:
                cleanup_done.set()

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
            if timed_out.is_set():
                cleanup_done.wait(_TERMINAL_CLEANUP_SECONDS)

        duration_ms = int((time.monotonic() - started) * 1000)
        stdout_text, stdout_truncated = stdout.render()
        stderr_text, stderr_truncated = stderr.render()
        if timed_out.is_set():
            if self._container is container:
                self._container = None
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

    def _abort_sync(self) -> None:
        container, self._container = self._container, None
        if container is None:
            return
        with contextlib.suppress(Exception):
            container.kill()
        with contextlib.suppress(Exception):
            container.remove(force=True, v=True)

    # ── files ─────────────────────────────────────────────────────────────

    def _read_text_sync(self, relative: str) -> str:
        container = self._container
        if container is None:
            raise SandboxNotStartedError("the sandbox container is not running; call start() first")
        target = str(PurePosixPath(WORKSPACE_MOUNT) / relative)
        try:
            stream, _ = container.get_archive(target)
        except Exception as exc:
            if _is_not_found(exc):
                raise SandboxInvalidError(f"sandbox path {relative!r} does not exist in the worktree") from exc
            raise SandboxExecutionError(f"cannot read {relative!r} from the sandbox: {exc}") from exc
        try:
            try:
                payload = self._read_archive(stream, relative)
            except SandboxInvalidError:
                raise
            except Exception as exc:
                raise SandboxExecutionError(f"cannot read {relative!r} from the sandbox: {exc}") from exc
        finally:
            with contextlib.suppress(Exception):
                stream.close()
        try:
            with tarfile.open(fileobj=io.BytesIO(payload), mode="r:*") as archive:
                members = archive.getmembers()
                if len(members) != 1 or not members[0].isfile():
                    raise SandboxInvalidError(f"sandbox path {relative!r} is not a single regular file")
                member = members[0]
                if PurePosixPath(member.name).name != PurePosixPath(relative).name:
                    raise SandboxInvalidError(f"sandbox path {relative!r} returned unexpected member {member.name!r}")
                if member.size > self._max_text_bytes:
                    raise SandboxInvalidError(
                        f"sandbox path {relative!r} exceeds the {self._max_text_bytes}-byte text cap"
                    )
                extracted = archive.extractfile(member)
                data = extracted.read(self._max_text_bytes + 1) if extracted is not None else b""
        except (tarfile.TarError, OSError) as exc:
            raise SandboxExecutionError(f"cannot unpack {relative!r} from the sandbox: {exc}") from exc
        if len(data) > self._max_text_bytes:
            raise SandboxInvalidError(f"sandbox path {relative!r} exceeds the {self._max_text_bytes}-byte text cap")
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise SandboxInvalidError(f"sandbox path {relative!r} is not UTF-8 text") from exc

    def _read_archive(self, stream: Any, relative: str) -> bytes:
        # The cap covers the tar wrapper; a huge file must not be buffered before its member size is known.
        limit = self._max_text_bytes + _TEXT_TAR_OVERHEAD
        payload = bytearray()
        for chunk in stream:
            payload += chunk
            if len(payload) > limit:
                raise SandboxInvalidError(f"sandbox path {relative!r} exceeds the {self._max_text_bytes}-byte text cap")
        return bytes(payload)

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
            container.remove(force=True, v=True)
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
