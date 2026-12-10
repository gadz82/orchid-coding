"""Unit and Docker integration tests for the sandbox adapter."""

from __future__ import annotations

import ast
import contextlib
import os
import sys
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from uuid import uuid4

import pytest

from orchid_coding.config.schema import SandboxConfig
from orchid_coding.sandbox import (
    SandboxImageMissingError,
    SandboxInvalidError,
    SandboxUnavailableError,
)
from orchid_coding.sandbox.docker import ORPHAN_TTL_SECONDS, OrchidDockerSandbox, _parse_created
from orchid_coding.workspace import OrchidWorkspace

PACKAGE_ROOT = Path(__file__).resolve().parents[2] / "src" / "orchid_coding"
INTEGRATION_IMAGE_ENV = "ORCHID_CODING_TEST_IMAGE"
INTEGRATION_IMAGES = ("ubuntu:24.04", "debian:12-slim")
INTEGRATION_ALLOWLIST = [["true"], ["cat"], ["sleep"]]


def make_workspace(tmp_path: Path, *, run_id: str | None = None) -> OrchidWorkspace:
    root = tmp_path / "worktree"
    root.mkdir(exist_ok=True)
    repository = tmp_path / "repository"
    repository.mkdir(exist_ok=True)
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
    assert options["mem_limit"] == "4g"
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
    pytest.skip(f"no local sandbox image; set {INTEGRATION_IMAGE_ENV} to one that exists")


def _remove_container(client: object, name: str) -> None:
    try:
        container = client.containers.get(name)  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001 - cleanup is best effort
        return
    container.remove(force=True)


def _container_exists(client: object, name: str) -> bool:
    try:
        client.containers.get(name)  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001 - any lookup failure means the container is not usable
        return False
    return True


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
        assert host["NanoCpus"] == 2_000_000_000
        assert host["PidsLimit"] == 512
        assert host["Tmpfs"] == {"/tmp": "rw,size=256m"}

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
    sandbox = make_sandbox(workspace, image=docker_image)

    async with sandbox:
        await sandbox.write_text("notes/hello.txt", "héllo\n")

        assert await sandbox.read_text("notes/hello.txt") == "héllo\n"
        assert await sandbox.read_text("from-host.txt") == "host content\n"
        assert (workspace.root / "notes" / "hello.txt").read_text(encoding="utf-8") == "héllo\n"
        with pytest.raises(SandboxInvalidError):
            await sandbox.read_text("../escape.txt")
        with pytest.raises(SandboxInvalidError):
            await sandbox.write_text("/etc/escape.txt", "nope")


@pytest.mark.integration
async def test_a_command_that_exceeds_its_timeout_is_bounded(
    tmp_path: Path, docker_client: object, docker_image: str
) -> None:
    workspace = make_workspace(tmp_path)
    sandbox = make_sandbox(workspace, image=docker_image)

    async with sandbox:
        result = await sandbox.execute(["sleep", "10"], timeout=1.0)

        assert result.timed_out is True
        assert result.exit_code == 124
        assert result.duration_ms < 5000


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
async def test_an_old_orphan_is_swept_before_the_new_container_starts(
    tmp_path: Path, docker_client: object, docker_image: str
) -> None:
    workspace = make_workspace(tmp_path)
    orphan_name = f"orchid-coding-orphan-{uuid4().hex[:8]}"
    orphan = docker_client.containers.create(docker_image, entrypoint=["sleep", "60"], name=orphan_name, detach=True)
    orphan.start()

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
