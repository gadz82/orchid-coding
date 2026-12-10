"""Unit tests for host tool declarations, resolution, hashing and prefix matching."""

from __future__ import annotations

import hashlib
import os
import sys
from pathlib import Path

import pytest

from orchid_coding.config.schema import CodingConfig, HostToolConfig
from orchid_coding.host import (
    HostTool,
    HostToolHashMismatchError,
    HostToolNotDeclaredError,
    HostToolPolicy,
    HostToolPrefixMismatchError,
    HostToolUnavailableError,
)


def make_executable(directory: Path, name: str = "probe", body: str = "raise SystemExit(0)\n") -> Path:
    path = directory / name
    path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    path.chmod(0o755)
    return path


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def make_tool(
    executable: Path,
    *,
    name: str = "probe",
    prefix: tuple[str, ...] | None = None,
    sha256: str | None = None,
    **overrides: object,
) -> HostTool:
    data: dict[str, object] = {
        "name": name,
        "argv_prefix": prefix if prefix is not None else (executable.name,),
        "executable_sha256": sha256 if sha256 is not None else digest(executable),
    }
    data.update(overrides)
    return HostTool(**data)  # type: ignore[arg-type]


def make_policy(tools: list[HostTool], *, path: Path, **environment: str) -> HostToolPolicy:
    return HostToolPolicy(tools, environ={"PATH": str(path), **environment})


def test_host_tools_default_to_an_empty_list() -> None:
    assert CodingConfig(enabled=False).host_tools == []


def test_a_bare_program_name_resolves_on_path(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    executable = make_executable(bin_dir)
    policy = make_policy([make_tool(executable)], path=bin_dir)

    command = policy.resolve(["probe", "--flag", "value"])

    assert command.executable == executable.resolve()
    assert command.argv == (str(executable.resolve()), "--flag", "value")
    assert command.tool.name == "probe"
    assert command.cwd == "repository"
    assert policy.is_enabled("probe")
    assert policy.disabled == ()


def test_an_absolute_environment_variable_names_the_executable(tmp_path: Path) -> None:
    executable = make_executable(tmp_path, "outside-path")
    tool = make_tool(executable, prefix=("$P017_PROBE",))
    policy = HostToolPolicy([tool], environ={"P017_PROBE": str(executable)})

    command = policy.resolve(["$P017_PROBE", "build"])

    assert command.executable == executable.resolve()
    assert command.argv == (str(executable.resolve()), "build")


def test_a_relative_environment_variable_is_disabled(tmp_path: Path) -> None:
    executable = make_executable(tmp_path)
    tool = make_tool(executable, prefix=("${P017_PROBE}",))
    policy = HostToolPolicy([tool], environ={"P017_PROBE": f"bin/{executable.name}"})

    assert not policy.is_enabled("probe")
    assert policy.disabled[0].code == "host_tool_unavailable"
    with pytest.raises(HostToolUnavailableError) as excinfo:
        policy.resolve(["${P017_PROBE}"])

    assert "absolute" in str(excinfo.value)


def test_an_unset_environment_variable_is_disabled(tmp_path: Path) -> None:
    executable = make_executable(tmp_path)
    policy = HostToolPolicy([make_tool(executable, prefix=("$P017_PROBE",))], environ={})

    with pytest.raises(HostToolUnavailableError) as excinfo:
        policy.resolve(["$P017_PROBE"])

    assert "not set" in str(excinfo.value)


@pytest.mark.parametrize("prefix", [("bin/probe",), ("./probe",), ("/usr/local/bin/probe",)])
def test_a_worktree_relative_or_literal_path_is_refused(tmp_path: Path, prefix: tuple[str, ...]) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    executable = make_executable(bin_dir)
    policy = make_policy([make_tool(executable, prefix=prefix)], path=bin_dir)

    assert not policy.is_enabled("probe")
    with pytest.raises(HostToolUnavailableError) as excinfo:
        policy.resolve(list(prefix))

    assert "worktree-relative" in str(excinfo.value)


def test_a_relative_path_entry_on_path_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    make_executable(bin_dir)
    monkeypatch.chdir(tmp_path)
    tool = make_tool(bin_dir / "probe")
    policy = HostToolPolicy([tool], environ={"PATH": "bin"})

    with pytest.raises(HostToolUnavailableError) as excinfo:
        policy.resolve(["probe"])

    assert "relative path" in str(excinfo.value)


def test_an_unresolvable_program_is_disabled(tmp_path: Path) -> None:
    policy = HostToolPolicy(
        [HostTool(name="probe", argv_prefix=("missing-probe",), executable_sha256="0" * 64)],
        environ={"PATH": str(tmp_path)},
    )

    assert policy.declared[0].name == "probe"
    assert policy.enabled == ()
    assert policy.disabled[0].code == "host_tool_unavailable"
    with pytest.raises(HostToolUnavailableError):
        policy.resolve(["missing-probe"])


def test_a_hash_mismatch_at_load_disables_the_tool(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    executable = make_executable(bin_dir)
    policy = make_policy([make_tool(executable, sha256="1" * 64)], path=bin_dir)

    assert not policy.is_enabled("probe")
    with pytest.raises(HostToolHashMismatchError) as excinfo:
        policy.resolve(["probe"])

    assert excinfo.value.expected == "1" * 64
    assert excinfo.value.actual == digest(executable)
    assert "probe" in str(excinfo.value)


def test_a_binary_changed_after_load_is_rehashed_before_first_use(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    executable = make_executable(bin_dir)
    policy = make_policy([make_tool(executable)], path=bin_dir)
    assert policy.is_enabled("probe")

    with executable.open("ab") as handle:
        handle.write(b"\n# changed after the policy loaded\n")

    with pytest.raises(HostToolHashMismatchError):
        policy.resolve(["probe"])
    assert not policy.is_enabled("probe")
    # A disabled declaration stays disabled; the executable is not hashed again on every call.
    with pytest.raises(HostToolHashMismatchError):
        policy.resolve(["probe"])


def test_a_verified_binary_is_not_rehashed_on_later_calls(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    executable = make_executable(bin_dir)
    policy = make_policy([make_tool(executable)], path=bin_dir)
    assert policy.resolve(["probe"]).argv[0] == str(executable.resolve())

    with executable.open("ab") as handle:
        handle.write(b"\n# changed after first use\n")

    # The policy pins the binary for its lifetime; the first use was the verification.
    assert policy.resolve(["probe"]).argv[0] == str(executable.resolve())


def test_an_undeclared_executable_is_refused(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    policy = make_policy([make_tool(make_executable(bin_dir))], path=bin_dir)

    with pytest.raises(HostToolNotDeclaredError) as excinfo:
        policy.resolve(["rm", "-rf", str(tmp_path)])

    assert excinfo.value.code == "host_tool_not_declared"
    assert excinfo.value.tool == "rm"
    assert "coding.host_tools" in str(excinfo.value)


def test_empty_host_tools_refuses_everything(tmp_path: Path) -> None:
    policy = HostToolPolicy((), environ={"PATH": str(tmp_path)})

    assert policy.declared == ()
    assert policy.enabled == ()
    for argv in (["python", "-V"], ["git", "status"], ["true"]):
        with pytest.raises(HostToolNotDeclaredError):
            policy.resolve(argv)


def test_an_exec_form_string_is_refused(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    policy = make_policy([make_tool(make_executable(bin_dir))], path=bin_dir)

    with pytest.raises(HostToolNotDeclaredError) as excinfo:
        policy.resolve("probe -q")  # type: ignore[arg-type]

    assert "exec-form" in str(excinfo.value)


@pytest.mark.parametrize("argv", [[], (), [""], ["probe", "  "], ["probe", 1], [None]])
def test_empty_blank_or_non_string_argv_is_refused(tmp_path: Path, argv: object) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    policy = make_policy([make_tool(make_executable(bin_dir))], path=bin_dir)

    with pytest.raises(HostToolNotDeclaredError):
        policy.resolve(argv)  # type: ignore[arg-type]


def test_the_leading_arguments_must_match_the_exact_prefix(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    executable = make_executable(bin_dir)
    policy = make_policy([make_tool(executable, prefix=("probe", "serve"))], path=bin_dir)

    with pytest.raises(HostToolPrefixMismatchError) as excinfo:
        policy.resolve(["probe", "serve-other"])

    assert excinfo.value.code == "host_tool_prefix_mismatch"
    assert "probe serve" in str(excinfo.value)

    with pytest.raises(HostToolPrefixMismatchError):
        policy.resolve(["probe"])

    assert policy.resolve(["probe", "serve", "--port", "8080"]).argv[1:] == ("serve", "--port", "8080")


def test_a_wildcard_is_a_literal_argument_not_a_pattern(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    executable = make_executable(bin_dir)
    policy = make_policy([make_tool(executable, prefix=("probe", "*"))], path=bin_dir)

    with pytest.raises(HostToolPrefixMismatchError):
        policy.resolve(["probe", "anything"])
    assert policy.resolve(["probe", "*"]).argv[1] == "*"


def test_the_longest_matching_prefix_wins(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    executable = make_executable(bin_dir)
    generic = make_tool(executable, name="git", prefix=("probe",))
    specific = make_tool(executable, name="git-status", prefix=("probe", "status"))
    policy = make_policy([generic, specific], path=bin_dir)

    assert policy.resolve(["probe", "status"]).tool.name == "git-status"
    assert policy.resolve(["probe", "log"]).tool.name == "git"


def test_duplicate_names_between_declarations_are_rejected(tmp_path: Path) -> None:
    executable = make_executable(tmp_path)
    tool = make_tool(executable)

    with pytest.raises(ValueError, match="unique"):
        HostToolPolicy([tool, tool], environ={"PATH": str(tmp_path)})


def test_a_validated_config_entry_becomes_the_value_object(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    executable = make_executable(bin_dir)
    config = HostToolConfig(
        name="probe",
        argv_prefix=["probe"],
        executable_sha256=digest(executable),
        cwd="worktree",
        timeout_seconds=30,
        env_allowlist=["PATH", "HOME"],
        requires_approval=False,
    )

    policy = HostToolPolicy.from_configs([config], environ={"PATH": str(bin_dir)})
    tool = policy.declared[0]

    assert tool.argv_prefix == ("probe",)
    assert tool.cwd == "worktree"
    assert tool.timeout_seconds == 30.0
    assert tool.env_allowlist == ("PATH", "HOME")
    assert tool.requires_approval is False


def test_a_coding_config_with_no_host_tools_loads_an_empty_policy() -> None:
    policy = HostToolPolicy.from_config(CodingConfig(enabled=False), environ={})

    assert policy.declared == ()
    assert policy.enabled == ()


def test_the_environment_snapshot_is_read_only(tmp_path: Path) -> None:
    policy = HostToolPolicy((), environ={"PATH": str(tmp_path)})

    with pytest.raises(TypeError):
        policy.environ["PATH"] = "/elsewhere"  # type: ignore[index]


def test_value_object_normalises_lists_and_rejects_invalid_values(tmp_path: Path) -> None:
    executable = make_executable(tmp_path)
    tool = HostTool(
        name="probe",
        argv_prefix=["probe"],  # type: ignore[arg-type]
        executable_sha256=digest(executable).upper(),
        env_allowlist=["PATH"],  # type: ignore[arg-type]
    )

    assert tool.argv_prefix == ("probe",)
    assert tool.executable_sha256 == digest(executable)
    assert tool.env_allowlist == ("PATH",)

    with pytest.raises(ValueError):
        HostTool(name="", argv_prefix=("probe",), executable_sha256="0" * 64)
    with pytest.raises(ValueError):
        HostTool(name="probe", argv_prefix=(), executable_sha256="0" * 64)
    with pytest.raises(ValueError):
        HostTool(name="probe", argv_prefix=("probe",), executable_sha256="not-a-hash")
    with pytest.raises(ValueError):
        HostTool(name="probe", argv_prefix=("probe",), executable_sha256="0" * 64, cwd="elsewhere")
    with pytest.raises(ValueError):
        HostTool(name="probe", argv_prefix=("probe",), executable_sha256="0" * 64, timeout_seconds=0)
    with pytest.raises(ValueError):
        HostTool(name="probe", argv_prefix=("probe",), executable_sha256="0" * 64, env_allowlist=["1BAD"])


def test_an_unreadable_executable_is_disabled(tmp_path: Path) -> None:
    if os.name != "posix":
        pytest.skip("POSIX permission bits are required")
    executable = make_executable(tmp_path)
    tool = make_tool(executable)
    executable.chmod(0o000)
    try:
        policy = HostToolPolicy([tool], environ={"PATH": str(tmp_path)})

        assert not policy.is_enabled("probe")
        assert policy.disabled[0].code == "host_tool_unavailable"
    finally:
        executable.chmod(0o755)
