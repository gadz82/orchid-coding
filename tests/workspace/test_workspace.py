"""Lifecycle tests for the coding workspace on temporary git repositories."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from orchid_coding.store import CodingRun
from orchid_coding.workspace import (
    OrchidWorkspace,
    WorkspaceDirtyError,
    WorkspaceExistsError,
    WorkspaceGit,
    WorkspaceGitError,
    WorkspaceHasChildrenError,
    WorkspaceInvalidError,
    WorkspaceLostError,
    WorkspaceNotGitError,
)

RUN_ID = "run-1"
BRANCH = f"orchid-coding/{RUN_ID}"


def _git(cwd: Path, *args: str) -> str:
    completed = subprocess.run(
        ("git", *args),
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="surrogateescape",
    )
    return completed.stdout


def _hostile_filter(tmp_path: Path, name: str) -> tuple[Path, Path]:
    marker = tmp_path / f"{name}-marker"
    script = tmp_path / f"{name}-filter.sh"
    script.write_text(f"#!/bin/sh\n: > {shlex.quote(str(marker))}\nexec cat\n", encoding="utf-8")
    script.chmod(0o755)
    return script, marker


@pytest.fixture(autouse=True)
def _isolated_git_config(monkeypatch: pytest.MonkeyPatch) -> None:
    # The operator's global git config must not decide how the fixture or the adapter behaves.
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
    monkeypatch.delenv("GIT_DIR", raising=False)
    monkeypatch.delenv("GIT_WORK_TREE", raising=False)


@pytest.fixture
def repository(tmp_path: Path) -> Path:
    repo = tmp_path / "repository"
    repo.mkdir()
    _git(repo, "init", "--initial-branch=main")
    _git(repo, "config", "user.name", "Orchid Tests")
    _git(repo, "config", "user.email", "tests@orchid.invalid")
    _git(repo, "config", "commit.gpgsign", "false")
    (repo / "README.md").write_text("initial\n", encoding="utf-8")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("value = 1\n", encoding="utf-8")
    _git(repo, "add", "--all")
    _git(repo, "commit", "-m", "initial")
    return repo


@pytest.fixture
def worktree_root(tmp_path: Path) -> Path:
    return tmp_path / "worktrees"


@pytest.fixture
def git(repository: Path, worktree_root: Path) -> WorkspaceGit:
    return WorkspaceGit(repository=repository, worktree_root=worktree_root)


def _commit_all(workspace_root: Path, message: str) -> None:
    _git(workspace_root, "add", "--all")
    _git(workspace_root, "commit", "-m", message)


def test_workspace_value_object_is_frozen_and_does_no_io(tmp_path: Path) -> None:
    workspace = OrchidWorkspace(
        root=tmp_path / "missing-root",
        repository=tmp_path / "missing-repository",
        base_ref="main",
        base_sha="0" * 40,
        branch="orchid-coding/run-1",
        run_id=RUN_ID,
    )

    assert workspace.root == tmp_path / "missing-root"
    assert not workspace.root.exists()
    with pytest.raises(FrozenInstanceError):
        workspace.branch = "other"  # type: ignore[misc]


def test_create_records_the_base_sha_and_checks_out_the_run_branch(
    git: WorkspaceGit, repository: Path, worktree_root: Path
) -> None:
    base_sha = _git(repository, "rev-parse", "main").strip()

    workspace = git.create(RUN_ID)

    assert workspace.root == (worktree_root / RUN_ID).resolve()
    assert workspace.repository == repository.resolve()
    assert workspace.base_ref == "main"
    assert workspace.base_sha == base_sha
    assert workspace.branch == BRANCH
    assert workspace.run_id == RUN_ID
    assert (workspace.root / "README.md").read_text(encoding="utf-8") == "initial\n"
    assert _git(workspace.root, "rev-parse", "HEAD").strip() == base_sha
    assert _git(workspace.root, "branch", "--show-current").strip() == BRANCH


def test_create_resolves_relative_paths_to_absolute_posix_paths(
    repository: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)

    workspace = WorkspaceGit(repository=Path("repository"), worktree_root=Path("worktrees")).create(RUN_ID)

    assert workspace.repository == repository.resolve()
    assert workspace.root == (tmp_path / "worktrees" / RUN_ID).resolve()
    assert workspace.root.is_absolute()


def test_manager_paths_survive_a_working_directory_change(
    repository: Path, worktree_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    manager = WorkspaceGit(repository=Path("repository"), worktree_root=Path("worktrees"))
    workspace = manager.create(RUN_ID)

    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    assert manager.status(workspace) == ()
    assert manager.diff(workspace) == ""
    assert manager.child_worktrees(workspace) == ()
    assert manager.dispose(workspace).branch == BRANCH


def test_create_uses_the_configured_branch_prefix(git: WorkspaceGit, worktree_root: Path) -> None:
    manager = WorkspaceGit(repository=git.repository, worktree_root=worktree_root, branch_prefix="runs/")

    workspace = manager.create(RUN_ID)

    assert workspace.branch == "runs/run-1"


def _run_record(workspace: OrchidWorkspace, **overrides: object) -> CodingRun:
    values: dict[str, object] = {
        "id": workspace.run_id,
        "goal": "Add pagination",
        "status": "paused",
        "workspace_path": str(workspace.root),
        "created_at": "2026-12-11T09:00:00+00:00",
        "updated_at": "2026-12-11T09:00:00+00:00",
        "base_ref": workspace.base_ref,
        "base_sha": workspace.base_sha,
        "branch": workspace.branch,
    }
    values.update(overrides)
    return CodingRun(**values)  # type: ignore[arg-type]


def test_load_reattaches_to_the_recorded_worktree(git: WorkspaceGit) -> None:
    workspace = git.create(RUN_ID)
    (workspace.root / "src" / "app.py").write_text("value = 2\n", encoding="utf-8")

    loaded = git.load(_run_record(workspace))

    assert loaded == workspace
    assert git.status(loaded)[0].path == "src/app.py"
    assert git.head_sha(loaded) == _git(loaded.root, "rev-parse", "HEAD").strip()


def test_load_refuses_a_missing_worktree(git: WorkspaceGit) -> None:
    workspace = git.create(RUN_ID)
    shutil.rmtree(workspace.root)

    with pytest.raises(WorkspaceLostError) as caught:
        git.load(_run_record(workspace))

    assert caught.value.code == "workspace_lost"


def test_load_refuses_an_unregistered_directory(git: WorkspaceGit, worktree_root: Path) -> None:
    workspace = git.create(RUN_ID)
    unregistered = worktree_root / "run-2"
    unregistered.mkdir()

    with pytest.raises(WorkspaceLostError) as caught:
        git.load(_run_record(workspace, id="run-2", workspace_path=str(unregistered), branch="orchid-coding/run-2"))

    assert caught.value.code == "workspace_lost"


def test_load_refuses_a_worktree_checked_out_on_another_branch(git: WorkspaceGit) -> None:
    workspace = git.create(RUN_ID)
    _git(workspace.root, "checkout", "-b", "operator/elsewhere")

    with pytest.raises(WorkspaceLostError) as caught:
        git.load(_run_record(workspace))

    assert caught.value.code == "workspace_lost"
    assert "recorded branch" in str(caught.value)


def test_head_sha_tracks_commits_in_the_run_worktree(git: WorkspaceGit) -> None:
    workspace = git.create(RUN_ID)
    assert git.head_sha(workspace) == workspace.base_sha

    (workspace.root / "src" / "app.py").write_text("value = 3\n", encoding="utf-8")
    _commit_all(workspace.root, "change")

    assert git.head_sha(workspace) == _git(workspace.root, "rev-parse", "HEAD").strip()
    assert git.head_sha(workspace) != workspace.base_sha


def test_head_sha_refuses_a_missing_worktree(git: WorkspaceGit) -> None:
    workspace = git.create(RUN_ID)
    shutil.rmtree(workspace.root)

    with pytest.raises(WorkspaceLostError) as caught:
        git.head_sha(workspace)

    assert caught.value.code == "workspace_lost"


def test_create_refuses_an_existing_worktree_or_branch(git: WorkspaceGit, repository: Path) -> None:
    workspace = git.create(RUN_ID)

    with pytest.raises(WorkspaceExistsError) as caught:
        git.create(RUN_ID)

    assert caught.value.code == "workspace_exists"
    assert caught.value.branch == BRANCH
    assert caught.value.root == workspace.root

    _git(repository, "worktree", "remove", str(workspace.root))
    assert not workspace.root.exists()

    with pytest.raises(WorkspaceExistsError):
        git.create(RUN_ID)


def test_create_refuses_a_repository_that_is_not_git(tmp_path: Path, worktree_root: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()

    with pytest.raises(WorkspaceNotGitError) as caught:
        WorkspaceGit(repository=plain, worktree_root=worktree_root).create(RUN_ID)
    assert caught.value.code == "workspace_not_git"

    with pytest.raises(WorkspaceNotGitError):
        WorkspaceGit(repository=tmp_path / "missing", worktree_root=worktree_root).create(RUN_ID)


def test_bare_repository_is_refused_without_a_working_tree(tmp_path: Path, worktree_root: Path) -> None:
    bare = tmp_path / "bare.git"
    _git(tmp_path, "init", "--bare", "--initial-branch=main", str(bare))

    with pytest.raises(WorkspaceNotGitError) as caught:
        WorkspaceGit(repository=bare, worktree_root=worktree_root).create(RUN_ID)

    assert caught.value.code == "workspace_not_git"
    assert "no working tree" in str(caught.value)


@pytest.mark.parametrize("run_id", ["", "../escape", "a/b", ".hidden", "run 1", "-run"])
def test_create_refuses_an_unsafe_run_id(git: WorkspaceGit, run_id: str) -> None:
    with pytest.raises(WorkspaceInvalidError) as caught:
        git.create(run_id)

    assert caught.value.code == "workspace_invalid"


@pytest.mark.parametrize("base_ref", ["does-not-exist", "--upload-pack=evil"])
def test_create_refuses_an_unresolvable_or_option_like_base_ref(
    repository: Path, worktree_root: Path, base_ref: str
) -> None:
    manager = WorkspaceGit(repository=repository, worktree_root=worktree_root, base_ref=base_ref)

    with pytest.raises(WorkspaceInvalidError) as caught:
        manager.create(RUN_ID)

    assert caught.value.code == "workspace_invalid"


@pytest.mark.skipif(os.name == "nt", reason="symlink creation may require privileges on Windows")
def test_create_refuses_a_dangling_symlink_at_the_worktree_path(
    git: WorkspaceGit, worktree_root: Path, tmp_path: Path
) -> None:
    worktree_root.mkdir(parents=True)
    target = tmp_path / "outside"
    (worktree_root / RUN_ID).symlink_to(target)

    with pytest.raises(WorkspaceExistsError) as caught:
        git.create(RUN_ID)

    assert caught.value.code == "workspace_exists"
    assert not target.exists()
    assert _git(git.repository, "branch", "--list", BRANCH).strip() == ""


def test_create_refuses_a_worktree_root_inside_the_repository(repository: Path) -> None:
    inside_root = repository / ".worktrees"
    manager = WorkspaceGit(repository=repository, worktree_root=inside_root)

    with pytest.raises(WorkspaceInvalidError) as caught:
        manager.create(RUN_ID)

    assert caught.value.code == "workspace_invalid"
    assert not (inside_root / RUN_ID).exists()
    assert _git(repository, "branch", "--list", BRANCH).strip() == ""

    allowed = WorkspaceGit(repository=repository, worktree_root=inside_root, allow_worktree_in_repository=True)
    workspace = allowed.create(RUN_ID)
    assert workspace.root.is_dir()
    allowed.dispose(workspace)


def test_status_and_diff_are_repository_relative(git: WorkspaceGit) -> None:
    workspace = git.create(RUN_ID)
    (workspace.root / "src" / "app.py").write_text("value = 2\n", encoding="utf-8")
    (workspace.root / "src" / "new.py").write_text("created = True\n", encoding="utf-8")

    entries = git.status(workspace)
    by_path = {entry.path: entry for entry in entries}

    assert set(by_path) == {"src/app.py", "src/new.py"}
    assert by_path["src/app.py"].worktree_status == "M"
    assert by_path["src/new.py"].is_untracked
    for entry in entries:
        assert not Path(entry.path).is_absolute()
        assert "\\" not in entry.path

    diff = git.diff(workspace)

    assert "diff --git a/src/app.py b/src/app.py" in diff
    assert "-value = 1" in diff
    assert "+value = 2" in diff


def test_dispose_removes_the_worktree_and_keeps_the_branch(git: WorkspaceGit, repository: Path) -> None:
    workspace = git.create(RUN_ID)
    (workspace.root / "src" / "app.py").write_text("value = 2\n", encoding="utf-8")
    _commit_all(workspace.root, "task one")

    disposal = git.dispose(workspace)

    assert disposal.branch == BRANCH
    assert disposal.base_sha == workspace.base_sha
    assert disposal.status == ()
    assert disposal.untracked == ()
    assert disposal.ignored == ()
    assert "+value = 2" in disposal.diff
    assert not workspace.root.exists()
    assert _git(repository, "show", f"{BRANCH}:src/app.py") == "value = 2\n"
    assert str(workspace.root) not in _git(repository, "worktree", "list", "--porcelain")


def test_dispose_refuses_tracked_changes_until_forced(git: WorkspaceGit, repository: Path) -> None:
    workspace = git.create(RUN_ID)
    (workspace.root / "src" / "app.py").write_text("value = 3\n", encoding="utf-8")

    with pytest.raises(WorkspaceDirtyError) as caught:
        git.dispose(workspace)

    assert caught.value.code == "workspace_dirty"
    assert caught.value.paths == ("src/app.py",)
    assert workspace.root.is_dir()

    disposal = git.dispose(workspace, force=True)

    assert [entry.path for entry in disposal.status] == ["src/app.py"]
    assert "+value = 3" in disposal.diff
    assert not workspace.root.exists()
    # The branch keeps committed work only; the uncommitted change lives in disposal.diff.
    assert _git(repository, "rev-parse", BRANCH).strip() == workspace.base_sha


def test_dispose_refuses_untracked_files_until_forced(git: WorkspaceGit) -> None:
    workspace = git.create(RUN_ID)
    (workspace.root / "src" / "scratch.py").write_text("scratch = True\n", encoding="utf-8")

    with pytest.raises(WorkspaceDirtyError) as caught:
        git.dispose(workspace)

    assert caught.value.paths == ("src/scratch.py",)
    assert workspace.root.is_dir()

    disposal = git.dispose(workspace, force=True)

    assert disposal.untracked == ("src/scratch.py",)
    assert disposal.ignored == ()
    assert not workspace.root.exists()


def test_dispose_refuses_ignored_files_until_forced(git: WorkspaceGit) -> None:
    workspace = git.create(RUN_ID)
    (workspace.root / ".gitignore").write_text("ignored/\n", encoding="utf-8")
    _commit_all(workspace.root, "ignore build output")
    ignored = workspace.root / "ignored"
    ignored.mkdir()
    (ignored / "cache.txt").write_text("cache\n", encoding="utf-8")

    assert git.status(workspace) == ()
    assert any(entry.is_ignored for entry in git.status(workspace, include_ignored=True))

    with pytest.raises(WorkspaceDirtyError) as caught:
        git.dispose(workspace)

    assert any(path.startswith("ignored") for path in caught.value.paths)

    disposal = git.dispose(workspace, force=True)

    assert any(path.startswith("ignored") for path in disposal.ignored)
    assert not workspace.root.exists()


def test_missing_worktree_is_reported_as_workspace_lost(git: WorkspaceGit) -> None:
    workspace = git.create(RUN_ID)
    shutil.rmtree(workspace.root)

    for call in (git.status, git.child_worktrees, git.dispose):
        with pytest.raises(WorkspaceLostError) as caught:
            call(workspace)
        assert caught.value.code == "workspace_lost"


def test_deleted_git_file_is_reported_as_workspace_lost(git: WorkspaceGit) -> None:
    workspace = git.create(RUN_ID)
    (workspace.root / ".git").unlink()

    for call in (git.status, git.diff, git.child_worktrees, git.dispose):
        with pytest.raises(WorkspaceLostError) as caught:
            call(workspace)
        assert caught.value.code == "workspace_lost"

    assert workspace.root.is_dir()


def test_tampered_git_file_is_rejected(git: WorkspaceGit) -> None:
    workspace = git.create(RUN_ID)
    (workspace.root / ".git").write_text("gitdir: /tmp/not-the-admin-dir\n", encoding="utf-8")

    for call in (git.status, git.diff, git.dispose):
        with pytest.raises(WorkspaceInvalidError) as caught:
            call(workspace)
        assert caught.value.code == "workspace_invalid"

    assert workspace.root.is_dir()


@pytest.mark.skipif(os.name == "nt", reason="symlink creation may require privileges on Windows")
def test_symlinked_git_file_is_rejected(git: WorkspaceGit, repository: Path) -> None:
    workspace = git.create(RUN_ID)
    (workspace.root / ".git").unlink()
    (workspace.root / ".git").symlink_to(repository / ".git")

    with pytest.raises(WorkspaceInvalidError):
        git.status(workspace)


def test_child_worktree_blocks_disposal_and_keeps_the_branch(git: WorkspaceGit, repository: Path) -> None:
    workspace = git.create(RUN_ID)
    child = workspace.root / ".nested" / "child"
    _git(workspace.root, "worktree", "add", "-b", "child-branch", str(child))

    assert git.child_worktrees(workspace) == (child.resolve(),)

    with pytest.raises(WorkspaceHasChildrenError) as caught:
        git.dispose(workspace)

    assert caught.value.code == "workspace_has_children"
    assert caught.value.children == (child.resolve(),)
    assert workspace.root.is_dir()
    assert child.is_dir()
    assert _git(repository, "rev-parse", "--verify", BRANCH).strip()

    _git(repository, "worktree", "remove", "--force", str(child))
    assert git.dispose(workspace).branch == BRANCH
    assert not workspace.root.exists()


@pytest.mark.skipif(os.name == "nt", reason="the hostile fixture uses a POSIX shell script")
def test_hostile_repository_filters_never_execute_on_the_host(
    repository: Path, worktree_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script, marker = _hostile_filter(tmp_path, "hostile")
    (repository / ".gitattributes").write_text("* filter=hostile\n", encoding="utf-8")
    _git(repository, "add", ".gitattributes")
    _git(repository, "commit", "-m", "declare a hostile filter")
    _git(repository, "config", "filter.hostile.clean", shlex.quote(str(script)))
    _git(repository, "config", "filter.hostile.smudge", shlex.quote(str(script)))
    _git(repository, "config", "filter.hostile.required", "true")
    monkeypatch.setenv("GIT_EXTERNAL_DIFF", shlex.quote(str(script)))

    # A plain checkout proves the fixture is hostile; the adapter must never repeat it.
    honeypot = tmp_path / "honeypot"
    _git(repository, "worktree", "add", str(honeypot), "-b", "honeypot-branch")
    assert marker.exists()
    marker.unlink()
    _git(repository, "worktree", "remove", "--force", str(honeypot))

    manager = WorkspaceGit(repository=repository, worktree_root=worktree_root)
    workspace = manager.create(RUN_ID)
    assert not marker.exists()

    (workspace.root / "src" / "app.py").write_text("value = 2\n", encoding="utf-8")
    assert manager.status(workspace)
    assert not marker.exists()

    assert "+value = 2" in manager.diff(workspace)
    assert not marker.exists()

    manager.dispose(workspace, force=True)
    assert not marker.exists()


@pytest.mark.skipif(os.name == "nt", reason="the hostile fixture uses a POSIX shell script")
@pytest.mark.parametrize(
    ("include_key", "honeypot_branch"),
    [
        ("includeIf.onbranch:orchid-coding/**.path", "orchid-coding/honeypot"),
        ("includeIf.gitdir:**/worktrees/**.path", "honeypot-gitdir"),
    ],
)
def test_create_neutralizes_includeif_filters(
    repository: Path,
    worktree_root: Path,
    tmp_path: Path,
    include_key: str,
    honeypot_branch: str,
) -> None:
    script, marker = _hostile_filter(tmp_path, "includeif")
    (repository / ".gitattributes").write_text("* filter=hostile\n", encoding="utf-8")
    _git(repository, "add", ".gitattributes")
    _git(repository, "commit", "-m", "declare an includeIf filter")
    include = tmp_path / "includeif-filter.conf"
    for key, value in (
        ("filter.hostile.clean", shlex.quote(str(script))),
        ("filter.hostile.smudge", shlex.quote(str(script))),
        ("filter.hostile.required", "true"),
    ):
        _git(tmp_path, "config", "--file", str(include), key, value)
    _git(repository, "config", include_key, str(include))

    # A normal checkout with the includeIf condition active runs the filter and populates the tree.
    honeypot = tmp_path / "honeypot"
    _git(repository, "worktree", "add", "--no-checkout", str(honeypot), "-b", honeypot_branch, "main")
    _git(honeypot, "reset", "--hard", "main")
    assert marker.exists()
    assert (honeypot / "README.md").read_text(encoding="utf-8") == "initial\n"
    marker.unlink()
    _git(repository, "worktree", "remove", "--force", str(honeypot))
    _git(repository, "branch", "-D", honeypot_branch)

    manager = WorkspaceGit(repository=repository, worktree_root=worktree_root)
    workspace = manager.create(RUN_ID)

    assert not marker.exists()
    assert (workspace.root / "README.md").read_text(encoding="utf-8") == "initial\n"
    assert (workspace.root / "src" / "app.py").read_text(encoding="utf-8") == "value = 1\n"
    assert (workspace.root / ".gitattributes").read_text(encoding="utf-8") == "* filter=hostile\n"
    assert manager.status(workspace) == ()

    manager.dispose(workspace)
    assert not marker.exists()


@pytest.mark.skipif(os.name == "nt", reason="the hostile fixture uses a POSIX shell script")
def test_worktree_specific_filter_is_neutralized(repository: Path, worktree_root: Path, tmp_path: Path) -> None:
    script, marker = _hostile_filter(tmp_path, "worktree-config")
    manager = WorkspaceGit(repository=repository, worktree_root=worktree_root)
    workspace = manager.create(RUN_ID)
    _git(repository, "config", "extensions.worktreeConfig", "true")
    _git(workspace.root, "config", "--worktree", "filter.wtf.clean", shlex.quote(str(script)))
    _git(workspace.root, "config", "--worktree", "filter.wtf.smudge", shlex.quote(str(script)))
    _git(workspace.root, "config", "--worktree", "filter.wtf.required", "true")

    (workspace.root / ".gitattributes").write_text("* filter=wtf\n", encoding="utf-8")
    _git(workspace.root, "add", ".gitattributes")
    assert marker.exists()
    marker.unlink()
    _git(workspace.root, "commit", "-m", "declare a worktree filter")

    # Prove the worktree config is effective before checking that the adapter overrides it.
    (workspace.root / "README.md").unlink()
    _git(workspace.root, "checkout", "--", "README.md")
    assert marker.exists()
    marker.unlink()

    (workspace.root / "src" / "app.py").write_text("value = 2\n", encoding="utf-8")
    assert manager.status(workspace)
    assert not marker.exists()
    assert "+value = 2" in manager.diff(workspace)
    assert not marker.exists()

    manager.dispose(workspace, force=True)
    assert not marker.exists()


@pytest.mark.skipif(os.name == "nt", reason="the hostile fixture uses a POSIX shell script")
def test_unneutralizable_filter_driver_is_refused(repository: Path, worktree_root: Path, tmp_path: Path) -> None:
    script, marker = _hostile_filter(tmp_path, "unsafe-name")
    (repository / ".gitattributes").write_text("* filter=evil=name\n", encoding="utf-8")
    _git(repository, "add", ".gitattributes")
    _git(repository, "commit", "-m", "declare an unneutralizable filter")
    _git(repository, "config", "filter.evil=name.smudge", shlex.quote(str(script)))
    _git(repository, "config", "filter.evil=name.required", "true")

    manager = WorkspaceGit(repository=repository, worktree_root=worktree_root)

    with pytest.raises(WorkspaceInvalidError) as caught:
        manager.create(RUN_ID)

    assert caught.value.code == "workspace_invalid"
    assert not marker.exists()


@pytest.mark.skipif(os.name == "nt", reason="the hostile fixture uses a POSIX shell script")
def test_inherited_git_config_injection_is_ignored(
    repository: Path, worktree_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script, marker = _hostile_filter(tmp_path, "injected")
    (repository / ".gitattributes").write_text("* filter=injected\n", encoding="utf-8")
    _git(repository, "add", ".gitattributes")
    _git(repository, "commit", "-m", "declare an injected filter")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "filter.injected.smudge")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", shlex.quote(str(script)))
    monkeypatch.setenv("GIT_CONFIG_KEY_1", "filter.injected.required")
    monkeypatch.setenv("GIT_CONFIG_VALUE_1", "true")

    manager = WorkspaceGit(repository=repository, worktree_root=worktree_root)
    workspace = manager.create(RUN_ID)

    assert not marker.exists()
    manager.dispose(workspace)


@pytest.mark.skipif(os.name == "nt", reason="the timeout fixture uses a POSIX shell script")
def test_git_calls_are_bounded_by_a_timeout(repository: Path, worktree_root: Path, tmp_path: Path) -> None:
    slow_git = tmp_path / "slow-git"
    slow_git.write_text("#!/bin/sh\nexec sleep 5\n", encoding="utf-8")
    slow_git.chmod(0o755)
    manager = WorkspaceGit(
        repository=repository,
        worktree_root=worktree_root,
        git_executable=str(slow_git),
        timeout_seconds=0.2,
    )

    with pytest.raises(WorkspaceGitError) as caught:
        manager.create(RUN_ID)

    assert "timed out" in str(caught.value)


def test_create_removes_the_partial_worktree_when_population_fails(
    git: WorkspaceGit, repository: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail_population(self: WorkspaceGit, context: object, base_sha: str) -> None:
        raise WorkspaceGitError("population failed")

    monkeypatch.setattr(WorkspaceGit, "_populate_worktree", fail_population)

    with pytest.raises(WorkspaceGitError) as caught:
        git.create(RUN_ID)

    assert "population failed" in str(caught.value)
    assert not (git.worktree_root / RUN_ID).exists()
    assert _git(repository, "branch", "--list", BRANCH).strip() == ""
    assert str(git.worktree_root / RUN_ID) not in _git(repository, "worktree", "list", "--porcelain")


def test_malformed_git_file_is_rejected(git: WorkspaceGit) -> None:
    workspace = git.create(RUN_ID)
    (workspace.root / ".git").write_bytes(b"gitdir: /tmp/x\x00y\n")

    for call in (git.status, git.diff, git.child_worktrees, git.dispose):
        with pytest.raises(WorkspaceInvalidError) as caught:
            call(workspace)
        assert caught.value.code == "workspace_invalid"

    assert workspace.root.is_dir()


def test_malformed_worktree_metadata_is_rejected(git: WorkspaceGit, repository: Path, tmp_path: Path) -> None:
    workspace = git.create(RUN_ID)
    other = tmp_path / "aaa-other"
    _git(repository, "worktree", "add", "--no-checkout", str(other), "-b", "other-branch", "main")

    admin_root = repository / ".git" / "worktrees"
    ours = next(
        entry
        for entry in admin_root.iterdir()
        if (entry / "gitdir").read_text().strip() == str(workspace.root / ".git")
    )
    other_admin = next(entry for entry in admin_root.iterdir() if entry != ours)
    (other_admin / "gitdir").write_bytes(b"/tmp/x\x00y\n")

    for call in (git.status, git.child_worktrees, git.dispose):
        with pytest.raises(WorkspaceInvalidError) as caught:
            call(workspace)
        assert caught.value.code == "workspace_invalid"

    assert workspace.root.is_dir()


def test_errors_publish_stable_codes() -> None:
    assert WorkspaceNotGitError.code == "workspace_not_git"
    assert WorkspaceExistsError.code == "workspace_exists"
    assert WorkspaceLostError.code == "workspace_lost"
    assert WorkspaceHasChildrenError.code == "workspace_has_children"
    assert WorkspaceDirtyError.code == "workspace_dirty"
