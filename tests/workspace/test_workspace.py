"""Lifecycle tests for the coding workspace on temporary git repositories."""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from orchid_coding.workspace import (
    OrchidWorkspace,
    WorkspaceExistsError,
    WorkspaceGit,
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


def test_create_uses_the_configured_branch_prefix(git: WorkspaceGit, worktree_root: Path) -> None:
    manager = WorkspaceGit(repository=git.repository, worktree_root=worktree_root, branch_prefix="runs/")

    workspace = manager.create(RUN_ID)

    assert workspace.branch == "runs/run-1"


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


def test_status_and_diff_are_repository_relative(git: WorkspaceGit) -> None:
    workspace = git.create(RUN_ID)
    (workspace.root / "src" / "app.py").write_text("value = 2\n", encoding="utf-8")
    (workspace.root / "src" / "new.py").write_text("created = True\n", encoding="utf-8")

    entries = git.status(workspace)
    by_path = {entry.path: entry for entry in entries}

    assert set(by_path) == {"src/app.py", "src/new.py"}
    assert by_path["src/app.py"].worktree_status == "M"
    assert by_path["src/new.py"].index_status == "?"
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
    assert "+value = 2" in disposal.diff
    assert not workspace.root.exists()
    assert _git(repository, "show", f"{BRANCH}:src/app.py") == "value = 2\n"
    assert str(workspace.root) not in _git(repository, "worktree", "list", "--porcelain")


def test_dispose_preserves_uncommitted_work_in_the_disposal_report(git: WorkspaceGit, repository: Path) -> None:
    workspace = git.create(RUN_ID)
    (workspace.root / "src" / "app.py").write_text("value = 3\n", encoding="utf-8")

    disposal = git.dispose(workspace)

    assert [entry.path for entry in disposal.status] == ["src/app.py"]
    assert "+value = 3" in disposal.diff
    assert not workspace.root.exists()
    # The branch keeps committed work only; the uncommitted change lives in disposal.diff.
    assert _git(repository, "rev-parse", BRANCH).strip() == workspace.base_sha


def test_missing_worktree_is_reported_as_workspace_lost(git: WorkspaceGit) -> None:
    workspace = git.create(RUN_ID)
    shutil.rmtree(workspace.root)

    with pytest.raises(WorkspaceLostError) as caught_status:
        git.status(workspace)
    assert caught_status.value.code == "workspace_lost"

    with pytest.raises(WorkspaceLostError) as caught_dispose:
        git.dispose(workspace)
    assert caught_dispose.value.code == "workspace_lost"


def test_child_worktree_blocks_disposal_and_keeps_the_branch(git: WorkspaceGit, repository: Path) -> None:
    workspace = git.create(RUN_ID)
    child = workspace.root / ".nested" / "child"
    _git(workspace.root, "worktree", "add", "-b", "child-branch", str(child))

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


def test_errors_publish_stable_codes() -> None:
    assert WorkspaceNotGitError.code == "workspace_not_git"
    assert WorkspaceExistsError.code == "workspace_exists"
    assert WorkspaceLostError.code == "workspace_lost"
    assert WorkspaceHasChildrenError.code == "workspace_has_children"
