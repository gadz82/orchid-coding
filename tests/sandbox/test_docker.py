"""Unit and Docker integration tests for the sandbox adapter."""

from __future__ import annotations

import ast
import asyncio
import contextlib
import os
import re
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from uuid import uuid4

import pytest

from orchid_coding.config.schema import SandboxConfig
from orchid_coding.sandbox import (
    SandboxImageMissingError,
    SandboxInvalidError,
    SandboxStartError,
    SandboxUnavailableError,
)
from orchid_coding.sandbox.docker import (
    MIN_CPUS,
    ORPHAN_TTL_SECONDS,
    RUN_LABEL,
    SANDBOX_LABEL,
    SHM_SIZE,
    OrchidDockerSandbox,
    _parse_created,
)
from orchid_coding.workspace import OrchidWorkspace

PACKAGE_ROOT = Path(__file__).resolve().parents[2] / "src" / "orchid_coding"
INTEGRATION_IMAGE_ENV = "ORCHID_CODING_TEST_IMAGE"
INTEGRATION_IMAGES = ("ubuntu:24.04", "debian:12-slim")
INTEGRATION_ALLOWLIST = [["true"], ["cat"], ["sleep"], ["dd"], ["sha256sum"]]
INTEGRATION_PULL_IMAGE = "debian:12-slim"
REPOSITORY_COMPONENT = re.compile(r"[a-z0-9]+(?:[._-][a-z0-9]+)*")


def make_workspace(
    tmp_path: Path,
    *,
    run_id: str | None = None,
    root: Path | None = None,
    repository: Path | None = None,
    create_root: bool = True,
) -> OrchidWorkspace:
    root = root if root is not None else tmp_path / "worktree"
    if create_root:
        root.mkdir(parents=True, exist_ok=True)
    repository = repository if repository is not None else tmp_path / "repository"
    repository.mkdir(parents=True, exist_ok=True)
    return OrchidWorkspace(
        root=root,
        repository=repository,
        base_ref="main",
        base_sha="0" * 40,
        branch="orchid-coding/test",
        run_id=run_id or f"test-{uuid4().hex[:10]}",
    )


def make_sandbox(
    workspace: OrchidWorkspace,
    *,
    image: str | None = "example/image:latest",
    **overrides: object,
) -> OrchidDockerSandbox:
    overrides.setdefault("allowlist", INTEGRATION_ALLOWLIST)
    config = SandboxConfig(image=image, **overrides)
    return OrchidDockerSandbox(workspace=workspace, config=config)


# ── image resolution and pure configuration ───────────────────────────────


def test_explicit_image_is_returned_without_touching_docker(tmp_path: Path) -> None:
    workspace = make_workspace(tmp_path)
    sandbox = make_sandbox(workspace, image="registry.example/sandbox:1")

    assert sandbox.resolve_image() == "registry.example/sandbox:1"


def test_dockerfile_coding_supplies_the_run_tag(tmp_path: Path) -> None:
    workspace = make_workspace(tmp_path)
    (workspace.repository / "Dockerfile.coding").write_text("FROM scratch\n", encoding="utf-8")
    sandbox = make_sandbox(workspace, image=None)

    assert sandbox.dockerfile_path() == workspace.repository / "Dockerfile.coding"
    assert sandbox.resolve_image() == sandbox.build_tag() == f"orchid-coding-{workspace.run_id}:sandbox"


def test_missing_image_names_both_ways_to_supply_one(tmp_path: Path) -> None:
    workspace = make_workspace(tmp_path)
    sandbox = make_sandbox(workspace, image=None)

    with pytest.raises(SandboxImageMissingError) as excinfo:
        sandbox.resolve_image()

    message = str(excinfo.value)
    assert excinfo.value.code == "sandbox_image_missing"
    assert "coding.sandbox.image" in message
    assert "Dockerfile.coding" in message


def test_a_run_id_that_cannot_name_a_container_is_refused(tmp_path: Path) -> None:
    workspace = make_workspace(tmp_path, run_id="bad/id")

    with pytest.raises(SandboxInvalidError):
        make_sandbox(workspace)


@pytest.mark.parametrize("ttl", [-1, float("nan"), float("inf"), float("-inf"), True])
def test_an_unusable_orphan_ttl_is_refused(tmp_path: Path, ttl: object) -> None:
    workspace = make_workspace(tmp_path)

    with pytest.raises(SandboxInvalidError):
        OrchidDockerSandbox(
            workspace=workspace,
            config=SandboxConfig(image="example/image:latest"),
            orphan_ttl_seconds=ttl,  # type: ignore[arg-type]
        )


@pytest.mark.parametrize("memory", ["0g", "0b", "0.0m"])
def test_zero_memory_limit_is_refused(tmp_path: Path, memory: str) -> None:
    with pytest.raises(SandboxInvalidError):
        make_sandbox(make_workspace(tmp_path), memory=memory)


@pytest.mark.parametrize("cpus", [float("inf"), 0.001])
def test_unusable_cpu_limit_is_refused(tmp_path: Path, cpus: float) -> None:
    with pytest.raises(SandboxInvalidError):
        make_sandbox(make_workspace(tmp_path), cpus=cpus)


def test_the_cpu_floor_is_accepted(tmp_path: Path) -> None:
    options = make_sandbox(make_workspace(tmp_path), cpus=MIN_CPUS).container_options()

    assert options["nano_cpus"] == int(MIN_CPUS * 1_000_000_000)


async def test_a_missing_worktree_root_is_refused_before_docker(tmp_path: Path) -> None:
    root = tmp_path / "missing-worktree"
    workspace = make_workspace(tmp_path, root=root, create_root=False)
    sandbox = make_sandbox(workspace)

    with pytest.raises(SandboxStartError) as excinfo:
        await sandbox.start()

    assert "does not exist" in str(excinfo.value)
    assert not root.exists()


@pytest.mark.parametrize("kind", ["filesystem-root", "repository", "git-admin"])
def test_dangerous_worktree_roots_are_refused(tmp_path: Path, kind: str) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    if kind == "filesystem-root":
        root = Path("/")
    elif kind == "repository":
        root = repository
    else:
        root = repository / ".git"
        root.mkdir()
    workspace = make_workspace(tmp_path, root=root, repository=repository, create_root=False)

    with pytest.raises(SandboxStartError):
        make_sandbox(workspace)._validate_workspace_root()


@pytest.mark.parametrize(
    ("run_id", "expected"),
    [
        ("Run-01", "run-01"),
        ("Run.01", "run.01"),
        ("A..B", "a-b"),
        ("A-", "a"),
        ("A.B-C_D", "a.b-c_d"),
    ],
)
def test_build_tag_is_a_valid_lowercase_repository(tmp_path: Path, run_id: str, expected: str) -> None:
    sandbox = make_sandbox(make_workspace(tmp_path, run_id=run_id))

    repository = sandbox.build_tag().rsplit(":", 1)[0]

    assert repository == f"orchid-coding-{expected}"
    assert REPOSITORY_COMPONENT.fullmatch(repository)


def test_default_orphan_ttl_is_one_day() -> None:
    assert ORPHAN_TTL_SECONDS == 86_400


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2026-12-10T12:00:00.123456789Z", "2026-12-10T12:00:00.123456+00:00"),
        ("2026-12-10T12:00:00Z", "2026-12-10T12:00:00+00:00"),
        ("2026-12-10T12:00:00", "2026-12-10T12:00:00+00:00"),
    ],
)
def test_docker_timestamps_are_parsed(value: str, expected: str) -> None:
    parsed = _parse_created(value)

    assert parsed is not None
    assert parsed.isoformat() == expected


@pytest.mark.parametrize("value", ["", "not-a-date"])
def test_an_unparseable_container_age_is_skipped(value: str) -> None:
    assert _parse_created(value) is None


def test_a_unix_container_timestamp_is_parsed() -> None:
    parsed = _parse_created(0)

    assert parsed is not None
    assert parsed.isoformat() == "1970-01-01T00:00:00+00:00"


def test_container_options_lock_the_container_down(tmp_path: Path) -> None:
    workspace = make_workspace(tmp_path)
    options = make_sandbox(workspace).container_options()

    assert options["name"] == f"orchid-coding-{workspace.run_id}"
    assert options["read_only"] is True
    assert options["network_mode"] == "none"
    assert options["security_opt"] == ["no-new-privileges:true"]
    assert options["cap_drop"] == ["ALL"]
    assert "privileged" not in options
    assert options["mem_limit"] == 4 * 1024**3
    assert options["shm_size"] == SHM_SIZE == "256m"
    assert options["ulimits"] == [{"Name": "core", "Soft": 0, "Hard": 0}]
    assert options["labels"] == {SANDBOX_LABEL: "1", RUN_LABEL: workspace.run_id}
    assert options["nano_cpus"] == 2_000_000_000
    assert options["pids_limit"] == 512
    assert options["tmpfs"] == {"/tmp": "rw,size=256m"}
    assert options["working_dir"] == "/workspace"
    assert options["volumes"] == {
        str(workspace.root.resolve()): {"bind": "/workspace", "mode": "rw"},
    }
    assert all("docker.sock" not in mount for mount in options["volumes"])
    if hasattr(os, "getuid"):
        assert options["user"] == f"{os.getuid()}:{os.getgid()}"


def test_bridge_network_is_only_used_when_configured(tmp_path: Path) -> None:
    workspace = make_workspace(tmp_path)

    options = make_sandbox(workspace, network="bridge").container_options()

    assert options["network_mode"] == "bridge"


class _RecordingContainer:
    def __init__(self) -> None:
        self.removals: list[dict[str, object]] = []

    def remove(self, **kwargs: object) -> None:
        self.removals.append(kwargs)


class _RecordingClient:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


async def test_dispose_removes_volumes_and_closes_only_an_owned_client(tmp_path: Path) -> None:
    workspace = make_workspace(tmp_path)
    injected = _RecordingClient()
    container = _RecordingContainer()
    sandbox = OrchidDockerSandbox(
        workspace=workspace,
        config=SandboxConfig(image="example/image:latest"),
        client=injected,
    )
    sandbox._container = container
    sandbox._started = True

    await sandbox.dispose()

    assert container.removals == [{"force": True, "v": True}]
    assert injected.closed is False

    owned = _RecordingClient()
    owned_sandbox = OrchidDockerSandbox(workspace=workspace, config=SandboxConfig(image="example/image:latest"))
    owned_sandbox._client = owned
    owned_sandbox._owns_client = True

    await owned_sandbox.dispose()

    assert owned.closed is True


async def test_a_remote_docker_endpoint_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("docker")
    monkeypatch.setenv("DOCKER_HOST", "tcp://127.0.0.1:2375")
    sandbox = make_sandbox(make_workspace(tmp_path))

    with pytest.raises(SandboxUnavailableError) as excinfo:
        await sandbox.start()

    assert "local Docker socket" in str(excinfo.value)


async def test_missing_sdk_reports_the_install_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = make_workspace(tmp_path)
    sandbox = make_sandbox(workspace)

    def _missing(name: str, package: str | None = None) -> ModuleType:
        raise ModuleNotFoundError("No module named 'docker'", name="docker")

    monkeypatch.setattr("orchid_coding.sandbox.docker.importlib.import_module", _missing)

    with pytest.raises(SandboxUnavailableError) as excinfo:
        await sandbox.start()

    assert excinfo.value.code == "sandbox_unavailable"
    assert "pip install 'orchid-coding[docker]'" in str(excinfo.value)


# ── architecture boundaries ───────────────────────────────────────────────


def _source_files() -> Iterator[Path]:
    yield from sorted(PACKAGE_ROOT.rglob("*.py"))


def _imports(path: Path) -> Iterator[tuple[str, bool]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name, False
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                yield node.module or "", True
            elif node.module:
                yield node.module, False


def test_docker_is_imported_lazily_and_only_by_the_adapter() -> None:
    adapter = PACKAGE_ROOT / "sandbox" / "docker.py"
    source = adapter.read_text(encoding="utf-8")

    assert 'importlib.import_module("docker")' in source

    offenders: list[str] = []
    for path in _source_files():
        for module, relative in _imports(path):
            if not relative and module.split(".")[0] == "docker":
                offenders.append(f"{path.relative_to(PACKAGE_ROOT)} imports {module}")
        if path != adapter and 'import_module("docker")' in path.read_text(encoding="utf-8"):
            offenders.append(f"{path.relative_to(PACKAGE_ROOT)} imports docker lazily")

    assert offenders == []


def test_the_sandbox_port_and_result_are_stdlib_only() -> None:
    for name in ("base.py", "policy.py", "result.py"):
        path = PACKAGE_ROOT / "sandbox" / name
        non_stdlib = [
            module
            for module, relative in _imports(path)
            if not relative and module.split(".")[0] not in sys.stdlib_module_names
        ]
        assert non_stdlib == [], f"{name} imports {non_stdlib}"


def test_the_reference_image_documents_its_minimal_toolchain() -> None:
    dockerfile = (PACKAGE_ROOT / "sandbox" / "images" / "reference" / "Dockerfile").read_text(encoding="utf-8")

    assert "FROM debian:" in dockerfile
    assert "coreutils" in dockerfile
    assert " git" in dockerfile
    assert "WORKDIR /workspace" in dockerfile


# ── Docker integration ────────────────────────────────────────────────────


@pytest.fixture(scope="session")
def docker_client() -> Iterator[object]:
    docker = pytest.importorskip("docker")
    try:
        client = docker.from_env()
        client.ping()
    except Exception as exc:  # noqa: BLE001 - the environment, not the code, decides
        pytest.skip(f"Docker daemon is not available: {exc}")
    yield client
    client.close()


@pytest.fixture(scope="session")
def docker_image(docker_client: object) -> str:
    candidates = [os.environ.get(INTEGRATION_IMAGE_ENV), *INTEGRATION_IMAGES]
    for candidate in candidates:
        if not candidate:
            continue
        try:
            docker_client.images.get(candidate)  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001, S112 - a missing local image is a skip, not a failure
            continue
        return candidate
    pull_candidate = os.environ.get(INTEGRATION_IMAGE_ENV) or INTEGRATION_PULL_IMAGE
    try:
        docker_client.images.pull(pull_candidate)  # type: ignore[attr-defined]
    except Exception as exc:  # noqa: BLE001 - the caller decides how loud the absence is
        message = f"no local sandbox image and the preflight pull of {pull_candidate!r} failed: {exc}"
        if os.environ.get("CI"):
            pytest.fail(message)
        pytest.skip(message)
    return pull_candidate


def _remove_container(client: object, name: str) -> None:
    try:
        container = client.containers.get(name)  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001 - cleanup is best effort
        return
    container.remove(force=True, v=True)


def _container_exists(client: object, name: str) -> bool:
    try:
        client.containers.get(name)  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001 - any lookup failure means the container is not usable
        return False
    return True


def _start_orphan(client: object, image: str, name: str, *, labels: dict[str, str] | None = None) -> object:
    container = client.containers.create(
        image,
        entrypoint=["sleep", "60"],
        name=name,
        detach=True,
        labels=labels,
    )
    container.start()
    return container


@pytest.mark.integration
async def test_container_flags_are_locked_down(tmp_path: Path, docker_client: object, docker_image: str) -> None:
    workspace = make_workspace(tmp_path)
    sandbox = make_sandbox(workspace, image=docker_image)

    async with sandbox:
        assert sandbox.container is not None
        attrs = sandbox.container.attrs
        host = attrs["HostConfig"]

        assert host["ReadonlyRootfs"] is True
        assert host["NetworkMode"] == "none"
        assert host["Privileged"] is False
        assert host["SecurityOpt"] == ["no-new-privileges:true"]
        assert host["CapDrop"] == ["ALL"]
        assert host["Memory"] == 4 * 1024**3
        assert host["ShmSize"] == 256 * 1024**2
        assert host["Ulimits"] == [{"Name": "core", "Soft": 0, "Hard": 0}]
        assert host["NanoCpus"] == 2_000_000_000
        assert host["PidsLimit"] == 512
        assert host["Tmpfs"] == {"/tmp": "rw,size=256m"}
        assert attrs["Config"]["Labels"][SANDBOX_LABEL] == "1"
        assert attrs["Config"]["Labels"][RUN_LABEL] == workspace.run_id

        workspace_mounts = [mount for mount in attrs["Mounts"] if mount["Destination"] == "/workspace"]
        assert len(workspace_mounts) == 1
        assert Path(workspace_mounts[0]["Source"]).resolve() == workspace.root.resolve()
        assert all("docker.sock" not in mount.get("Source", "") for mount in attrs["Mounts"])


@pytest.mark.integration
async def test_one_container_serves_two_commands(tmp_path: Path, docker_client: object, docker_image: str) -> None:
    workspace = make_workspace(tmp_path)
    (workspace.root / "README.md").write_text("hello from the worktree\n", encoding="utf-8")
    sandbox = make_sandbox(workspace, image=docker_image)

    async with sandbox:
        first = await sandbox.execute(["true"])
        container_id = sandbox.container.id
        second = await sandbox.execute(["cat", "README.md"])

        assert first.exit_code == 0
        assert second.exit_code == 0
        assert second.stdout == "hello from the worktree\n"
        assert sandbox.container.id == container_id


@pytest.mark.integration
async def test_the_container_has_no_network(tmp_path: Path, docker_client: object, docker_image: str) -> None:
    workspace = make_workspace(tmp_path)
    sandbox = make_sandbox(workspace, image=docker_image)

    async with sandbox:
        result = await sandbox.execute(["cat", "/proc/net/route"])

        assert result.exit_code == 0
        assert "00000000" not in result.stdout
        assert sandbox.container.attrs["HostConfig"]["NetworkMode"] == "none"


@pytest.mark.integration
async def test_output_is_capped_per_stream(tmp_path: Path, docker_client: object, docker_image: str) -> None:
    workspace = make_workspace(tmp_path)
    (workspace.root / "large.txt").write_text("head-" + ("a" * 2_000_000) + "-tail", encoding="utf-8")
    sandbox = make_sandbox(workspace, image=docker_image, max_output_bytes=4096)

    async with sandbox:
        result = await sandbox.execute(["cat", "large.txt"])

        encoded = result.stdout.encode("utf-8")
        assert result.exit_code == 0
        assert result.truncated is True
        assert len(encoded) <= 4096
        assert result.stdout.startswith("head-")
        assert result.stdout.endswith("-tail")
        assert "bytes elided" in result.stdout
        assert result.stderr == ""


@pytest.mark.integration
async def test_read_and_write_text_round_trip(tmp_path: Path, docker_client: object, docker_image: str) -> None:
    workspace = make_workspace(tmp_path)
    (workspace.root / "from-host.txt").write_text("host content\n", encoding="utf-8")
    (workspace.root / "binary.bin").write_bytes(b"\xff\xfe\x00")
    sandbox = make_sandbox(workspace, image=docker_image)

    async with sandbox:
        await sandbox.write_text("notes/hello.txt", "héllo\n")

        assert await sandbox.read_text("notes/hello.txt") == "héllo\n"
        assert await sandbox.read_text("from-host.txt") == "host content\n"
        assert (workspace.root / "notes" / "hello.txt").read_text(encoding="utf-8") == "héllo\n"
        for path in ("../escape.txt", "missing.txt", "notes", "binary.bin"):
            with pytest.raises(SandboxInvalidError):
                await sandbox.read_text(path)
        with pytest.raises(SandboxInvalidError):
            await sandbox.write_text("/etc/escape.txt", "nope")


@pytest.mark.integration
async def test_read_text_caps_the_decompressed_size(tmp_path: Path, docker_client: object, docker_image: str) -> None:
    workspace = make_workspace(tmp_path)
    (workspace.root / "large.txt").write_text("x" * 4096, encoding="utf-8")
    sandbox = OrchidDockerSandbox(
        workspace=workspace,
        config=SandboxConfig(image=docker_image, allowlist=INTEGRATION_ALLOWLIST),
        max_text_bytes=32,
    )

    async with sandbox:
        with pytest.raises(SandboxInvalidError, match="text cap"):
            await sandbox.read_text("large.txt")


@pytest.mark.integration
async def test_timeout_removes_the_container_and_its_process(
    tmp_path: Path, docker_client: object, docker_image: str
) -> None:
    workspace = make_workspace(tmp_path)
    sandbox = make_sandbox(workspace, image=docker_image)
    await sandbox.start()
    name = sandbox.container_name
    try:
        result = await sandbox.execute(["sleep", "30"], timeout=0.5)

        assert result.timed_out is True
        assert result.exit_code == 124
        assert result.duration_ms < 5000
        assert sandbox.container is None
        assert not _container_exists(docker_client, name)
        assert docker_client.containers.list(all=True, filters={"name": name}) == []

        recovered = await sandbox.execute(["true"])

        assert recovered.exit_code == 0
        assert sandbox.container is not None
    finally:
        await sandbox.dispose()


@pytest.mark.integration
async def test_timeout_stops_a_writer(tmp_path: Path, docker_client: object, docker_image: str) -> None:
    workspace = make_workspace(tmp_path)
    sandbox = make_sandbox(workspace, image=docker_image, allowlist=[["dd"]])
    flood = workspace.root / "flood.bin"
    await sandbox.start()
    try:
        result = await sandbox.execute(
            ["dd", "if=/dev/urandom", "of=flood.bin", "bs=1M", "count=1024", "status=none"],
            timeout=0.5,
        )

        assert result.timed_out is True
        deadline = time.monotonic() + 5
        while not flood.exists() and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        assert flood.exists(), "dd never created its output file"
        sizes = [flood.stat().st_size]
        for _ in range(2):
            await asyncio.sleep(0.5)
            sizes.append(flood.stat().st_size)
        assert sizes[0] > 0
        assert sizes[0] == sizes[1] == sizes[2]
    finally:
        await sandbox.dispose()
        with contextlib.suppress(FileNotFoundError):
            flood.unlink()


@pytest.mark.integration
async def test_timeout_stops_a_cpu_bound_process(tmp_path: Path, docker_client: object, docker_image: str) -> None:
    workspace = make_workspace(tmp_path)
    sandbox = make_sandbox(workspace, image=docker_image, allowlist=[["sha256sum"]])
    await sandbox.start()
    name = sandbox.container_name
    try:
        result = await sandbox.execute(["sha256sum", "/dev/zero"], timeout=0.5)

        assert result.timed_out is True
        assert result.exit_code == 124
        assert sandbox.container is None
        assert not _container_exists(docker_client, name)
    finally:
        await sandbox.dispose()


@pytest.mark.integration
async def test_cancellation_kills_the_container_and_the_next_command_recovers(
    tmp_path: Path, docker_client: object, docker_image: str
) -> None:
    workspace = make_workspace(tmp_path)
    sandbox = make_sandbox(workspace, image=docker_image, allowlist=[["sleep"], ["true"]])
    await sandbox.start()
    name = sandbox.container_name
    try:
        task = asyncio.create_task(sandbox.execute(["sleep", "30"]))
        await asyncio.sleep(0.5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert sandbox.container is None
        assert not _container_exists(docker_client, name)

        recovered = await sandbox.execute(["true"])

        assert recovered.exit_code == 0
        assert sandbox.container is not None
    finally:
        await sandbox.dispose()


@pytest.mark.integration
async def test_dispose_is_idempotent(tmp_path: Path, docker_client: object, docker_image: str) -> None:
    workspace = make_workspace(tmp_path)
    sandbox = make_sandbox(workspace, image=docker_image)
    await sandbox.start()
    name = sandbox.container_name
    container_id = sandbox.container.id

    await sandbox.dispose()
    await sandbox.dispose()

    assert docker_client.containers.list(all=True, filters={"id": container_id}) == []
    assert not _container_exists(docker_client, name)


@pytest.mark.integration
async def test_an_old_labelled_orphan_is_swept_before_the_new_container_starts(
    tmp_path: Path, docker_client: object, docker_image: str
) -> None:
    workspace = make_workspace(tmp_path)
    orphan_name = f"orchid-coding-orphan-{uuid4().hex[:8]}"
    orphan = _start_orphan(docker_client, docker_image, orphan_name, labels={SANDBOX_LABEL: "1"})

    sandbox = OrchidDockerSandbox(
        workspace=workspace,
        config=SandboxConfig(image=docker_image),
        orphan_ttl_seconds=0,
    )
    try:
        async with sandbox:
            assert not _container_exists(docker_client, orphan_name)
            assert sandbox.container is not None
            assert sandbox.container.id != orphan.id
    finally:
        _remove_container(docker_client, orphan_name)


@pytest.mark.integration
async def test_a_recent_labelled_container_survives_the_sweep(
    tmp_path: Path, docker_client: object, docker_image: str
) -> None:
    workspace = make_workspace(tmp_path)
    recent_name = f"orchid-coding-recent-{uuid4().hex[:8]}"
    _start_orphan(docker_client, docker_image, recent_name, labels={SANDBOX_LABEL: "1"})

    sandbox = OrchidDockerSandbox(
        workspace=workspace,
        config=SandboxConfig(image=docker_image),
        orphan_ttl_seconds=3600,
    )
    try:
        async with sandbox:
            assert _container_exists(docker_client, recent_name)
    finally:
        _remove_container(docker_client, recent_name)


@pytest.mark.integration
async def test_a_non_prefix_labelled_container_survives_the_sweep(
    tmp_path: Path, docker_client: object, docker_image: str
) -> None:
    workspace = make_workspace(tmp_path)
    unrelated_name = f"unrelated-{uuid4().hex[:8]}"
    _start_orphan(docker_client, docker_image, unrelated_name, labels={SANDBOX_LABEL: "1"})

    sandbox = OrchidDockerSandbox(
        workspace=workspace,
        config=SandboxConfig(image=docker_image),
        orphan_ttl_seconds=0,
    )
    try:
        async with sandbox:
            assert _container_exists(docker_client, unrelated_name)
    finally:
        _remove_container(docker_client, unrelated_name)


@pytest.mark.integration
async def test_an_unlabelled_prefix_container_survives_the_sweep(
    tmp_path: Path, docker_client: object, docker_image: str
) -> None:
    workspace = make_workspace(tmp_path)
    unlabelled_name = f"orchid-coding-unlabelled-{uuid4().hex[:8]}"
    _start_orphan(docker_client, docker_image, unlabelled_name)

    sandbox = OrchidDockerSandbox(
        workspace=workspace,
        config=SandboxConfig(image=docker_image),
        orphan_ttl_seconds=0,
    )
    try:
        async with sandbox:
            assert _container_exists(docker_client, unlabelled_name)
    finally:
        _remove_container(docker_client, unlabelled_name)


@pytest.mark.integration
async def test_a_missing_explicit_image_is_typed(tmp_path: Path, docker_client: object) -> None:
    workspace = make_workspace(tmp_path)
    image = f"orchid-coding-missing-{uuid4().hex[:8]}:latest"
    sandbox = make_sandbox(workspace, image=image)
    try:
        with pytest.raises(SandboxImageMissingError) as excinfo:
            await sandbox.start()

        assert excinfo.value.code == "sandbox_image_missing"
        assert image in str(excinfo.value)
        assert "docker pull" in str(excinfo.value)
        assert not _container_exists(docker_client, sandbox.container_name)
    finally:
        await sandbox.dispose()


@pytest.mark.integration
async def test_dockerfile_coding_is_built_once_per_run(
    tmp_path: Path, docker_client: object, docker_image: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = make_workspace(tmp_path)
    dockerfile = workspace.repository / "Dockerfile.coding"
    dockerfile.write_text(f"FROM {docker_image}\nRUN true\n", encoding="utf-8")

    first = OrchidDockerSandbox(
        workspace=workspace,
        config=SandboxConfig(image=None, allowlist=INTEGRATION_ALLOWLIST),
        client=docker_client,
    )
    try:
        async with first:
            await first.start()  # a second start must not rebuild
            assert first.container is not None
            assert first.container.attrs["Config"]["Image"] == first.build_tag()
            assert (await first.execute(["true"])).exit_code == 0
    finally:
        await first.dispose()

    second = OrchidDockerSandbox(
        workspace=workspace,
        config=SandboxConfig(image=None, allowlist=INTEGRATION_ALLOWLIST),
        client=docker_client,
    )

    def _unexpected_build(*args: object, **kwargs: object) -> None:
        raise AssertionError("the run tag already exists; the image must not be rebuilt")

    monkeypatch.setattr(docker_client.images, "build", _unexpected_build)  # type: ignore[attr-defined]
    try:
        async with second:
            assert (await second.execute(["true"])).exit_code == 0
    finally:
        await second.dispose()
        with contextlib.suppress(Exception):
            docker_client.images.remove(second.build_tag(), force=True)  # type: ignore[attr-defined]
