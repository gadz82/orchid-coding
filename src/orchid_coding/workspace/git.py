"""Git worktree lifecycle for one coding run.

Every git call is an exec-form argv list, so a branch, ref or path containing
shell metacharacters stays data. The adapter touches only the run worktree and
the repository's own worktree metadata; it never checks out into the target's
main working tree.

Diffs are read-only: external diff drivers and textconv filters are disabled
because the target repository is untrusted input. Status and diff results name
files in the POSIX, repository-relative form git itself emits.
"""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar

from .workspace import OrchidWorkspace

__all__ = [
    "DEFAULT_BRANCH_PREFIX",
    "WorkspaceDisposal",
    "WorkspaceError",
    "WorkspaceExistsError",
    "WorkspaceGit",
    "WorkspaceGitError",
    "WorkspaceHasChildrenError",
    "WorkspaceInvalidError",
    "WorkspaceLostError",
    "WorkspaceNotGitError",
    "WorkspaceStatusEntry",
]

DEFAULT_BRANCH_PREFIX = "orchid-coding/"
_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\Z")
_DROPPED_GIT_ENV = frozenset(
    {
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_COMMON_DIR",
        "GIT_DIR",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_WORK_TREE",
    }
)


class WorkspaceError(RuntimeError):
    """Base class for lifecycle failures; ``code`` is stable machine output."""

    code: ClassVar[str] = "workspace_error"


class WorkspaceNotGitError(WorkspaceError):
    """The declared target is not a git working tree, so worktrees cannot exist."""

    code: ClassVar[str] = "workspace_not_git"

    def __init__(self, repository: Path) -> None:
        self.repository = Path(repository)
        super().__init__(f"{self.repository} is not a git working tree; a coding run needs a worktree")


class WorkspaceExistsError(WorkspaceError):
    """The run identity is already taken by a worktree path or a branch."""

    code: ClassVar[str] = "workspace_exists"

    def __init__(self, root: Path, *, branch: str) -> None:
        self.root = Path(root)
        self.branch = branch
        super().__init__(f"workspace root {self.root} or run branch {branch!r} already exists; refusing to reuse it")


class WorkspaceLostError(WorkspaceError):
    """The worktree is gone or no longer registered, so resume cannot trust it."""

    code: ClassVar[str] = "workspace_lost"

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        super().__init__(f"workspace worktree {self.root} is missing or no longer registered")


class WorkspaceHasChildrenError(WorkspaceError):
    """Registered child worktrees would be orphaned by removing the parent."""

    code: ClassVar[str] = "workspace_has_children"

    def __init__(self, root: Path, children: tuple[Path, ...]) -> None:
        self.root = Path(root)
        self.children = tuple(Path(child) for child in children)
        names = ", ".join(str(child) for child in self.children)
        super().__init__(f"cannot dispose {self.root}: registered child worktree(s) remain: {names}")


class WorkspaceInvalidError(WorkspaceError):
    """The requested identity or ref cannot name a safe worktree or branch."""

    code: ClassVar[str] = "workspace_invalid"

    def __init__(self, detail: str) -> None:
        self.detail = detail
        super().__init__(detail)


class WorkspaceGitError(WorkspaceError):
    """A git invocation failed for a reason the lifecycle does not model."""

    code: ClassVar[str] = "workspace_git_failed"

    def __init__(
        self,
        detail: str,
        *,
        argv: tuple[str, ...] = (),
        returncode: int | None = None,
        stderr: str = "",
    ) -> None:
        self.argv = argv
        self.returncode = returncode
        self.stderr = stderr.strip()
        super().__init__(detail)


@dataclass(frozen=True, slots=True)
class WorkspaceStatusEntry:
    """One porcelain status entry; ``path`` is POSIX and repository-relative."""

    path: str
    index_status: str
    worktree_status: str
    original_path: str | None = None


@dataclass(frozen=True, slots=True)
class WorkspaceDisposal:
    """What a disposed workspace leaves behind: the kept branch and its changes.

    ``diff`` and ``status`` are captured before removal, so uncommitted step
    work survives in the run report even though the worktree is gone.
    """

    branch: str
    base_sha: str
    diff: str
    status: tuple[WorkspaceStatusEntry, ...]


@dataclass(frozen=True, slots=True)
class _RegisteredWorktree:
    path: Path
    branch: str | None
    bare: bool


@dataclass(frozen=True, slots=True)
class WorkspaceGit:
    """Create, inspect and dispose a run worktree of one target repository."""

    repository: Path
    worktree_root: Path
    base_ref: str = "main"
    branch_prefix: str = DEFAULT_BRANCH_PREFIX
    git_executable: str = "git"

    def branch_for(self, run_id: str) -> str:
        """Return the run branch after refusing ids that are not one path segment."""

        if not _RUN_ID.fullmatch(run_id):
            raise WorkspaceInvalidError(
                f"run id {run_id!r} must be one path segment of letters, digits, '.', '_' or '-'"
            )
        return f"{self.branch_prefix}{run_id}"

    def create(self, run_id: str) -> OrchidWorkspace:
        """Create the run worktree from ``base_ref`` and record its base sha."""

        repository = self._require_repository()
        branch = self.branch_for(run_id)
        self._require_valid_branch(repository, branch)
        base_ref = self._safe_revision(self.base_ref, "base ref")
        base_sha = self._resolve_commit(repository, base_ref)
        root = self._root_for(run_id)
        if root == repository or root.is_relative_to(repository / ".git"):
            raise WorkspaceInvalidError(f"workspace root {root} must not be the repository or its git directory")
        if os.path.lexists(root):
            raise WorkspaceExistsError(root, branch=branch)
        if self._branch_exists(repository, branch):
            raise WorkspaceExistsError(root, branch=branch)

        completed = self._run(
            ("worktree", "add", str(root), "-b", branch, base_sha), cwd=repository, allow_failure=True
        )
        if completed.returncode != 0:
            # A concurrent run may have won the branch or the path after the pre-checks.
            if os.path.lexists(root) or self._branch_exists(repository, branch):
                raise WorkspaceExistsError(root, branch=branch)
            raise self._failure(("worktree", "add", str(root), "-b", branch, base_sha), completed)

        return OrchidWorkspace(
            root=root,
            repository=repository,
            base_ref=base_ref,
            base_sha=base_sha,
            branch=branch,
            run_id=run_id,
        )

    def status(self, workspace: OrchidWorkspace) -> tuple[WorkspaceStatusEntry, ...]:
        """List changed paths in the worktree, including untracked files."""

        self._require_worktree(workspace)
        completed = self._run(
            ("status", "--porcelain=v1", "-z", "--untracked-files=all"),
            cwd=Path(workspace.root),
        )
        return _parse_status(completed.stdout)

    def diff(self, workspace: OrchidWorkspace) -> str:
        """Render tracked changes against ``base_sha``; untracked paths appear in status."""

        self._require_worktree(workspace)
        base_sha = self._safe_revision(workspace.base_sha, "base sha")
        completed = self._run(
            (
                "diff",
                "--no-color",
                "--no-ext-diff",
                "--no-textconv",
                "--src-prefix=a/",
                "--dst-prefix=b/",
                base_sha,
                "--",
            ),
            cwd=Path(workspace.root),
        )
        return completed.stdout

    def child_worktrees(self, workspace: OrchidWorkspace) -> tuple[Path, ...]:
        """List worktrees registered under the run worktree, in git's order."""

        repository = self._require_repository()
        self._require_matching_repository(workspace, repository)
        root = _absolute(workspace.root)
        return tuple(
            record.path
            for record in self._registered_worktrees(repository)
            if record.path != root and record.path.is_relative_to(root)
        )

    def dispose(self, workspace: OrchidWorkspace) -> WorkspaceDisposal:
        """Remove the worktree and keep its branch, refusing while children remain.

        Disposal is terminal, so the diff and status are captured before a
        forced removal: an uncommitted step must not strand the worktree, and
        the caller already owns the run's branch as the artefact of record.
        """

        repository = self._require_worktree(workspace)
        children = self.child_worktrees(workspace)
        if children:
            raise WorkspaceHasChildrenError(workspace.root, children)
        status = self.status(workspace)
        diff = self.diff(workspace)
        root = _absolute(workspace.root)
        completed = self._run(("worktree", "remove", "--force", str(root)), cwd=repository, allow_failure=True)
        if completed.returncode != 0:
            if not root.exists():
                raise WorkspaceLostError(workspace.root)
            raise self._failure(("worktree", "remove", "--force", str(root)), completed)
        return WorkspaceDisposal(branch=workspace.branch, base_sha=workspace.base_sha, diff=diff, status=status)

    def _root_for(self, run_id: str) -> Path:
        return _absolute(Path(self.worktree_root).expanduser() / run_id)

    def _require_repository(self) -> Path:
        repository = _absolute(Path(self.repository).expanduser())
        if not repository.is_dir():
            raise WorkspaceNotGitError(self.repository)
        completed = self._run(("rev-parse", "--show-toplevel"), cwd=repository, allow_failure=True)
        if completed.returncode != 0:
            raise WorkspaceNotGitError(self.repository)
        top_level_value = completed.stdout.strip()
        if not top_level_value:
            raise WorkspaceNotGitError(self.repository)
        top_level = _absolute(Path(top_level_value))
        if not top_level.is_dir():
            raise WorkspaceNotGitError(self.repository)
        return top_level

    def _require_matching_repository(self, workspace: OrchidWorkspace, repository: Path) -> None:
        if _absolute(workspace.repository) != repository:
            raise WorkspaceInvalidError(
                f"workspace repository {workspace.repository} is not the adapter repository {repository}"
            )

    def _require_worktree(self, workspace: OrchidWorkspace) -> Path:
        repository = self._require_repository()
        self._require_matching_repository(workspace, repository)
        root = _absolute(workspace.root)
        if root == repository:
            raise WorkspaceInvalidError("the repository root is not a run worktree")
        if not root.is_dir():
            raise WorkspaceLostError(workspace.root)
        if root not in {record.path for record in self._registered_worktrees(repository)}:
            raise WorkspaceLostError(workspace.root)
        return repository

    def _require_valid_branch(self, repository: Path, branch: str) -> None:
        if branch.startswith("-") or any(character.isspace() or character == "\0" for character in branch):
            raise WorkspaceInvalidError(f"branch {branch!r} is not a valid git branch name")
        completed = self._run(("check-ref-format", "--branch", branch), cwd=repository, allow_failure=True)
        if completed.returncode != 0:
            raise WorkspaceInvalidError(f"branch {branch!r} is not a valid git branch name")

    def _safe_revision(self, value: str, label: str) -> str:
        if not value or value.startswith("-") or any(character.isspace() or character == "\0" for character in value):
            raise WorkspaceInvalidError(f"{label} {value!r} cannot be passed safely to git")
        return value

    def _resolve_commit(self, repository: Path, base_ref: str) -> str:
        completed = self._run(
            ("rev-parse", "--verify", "--quiet", f"{base_ref}^{{commit}}"),
            cwd=repository,
            allow_failure=True,
        )
        if completed.returncode != 0:
            raise WorkspaceInvalidError(f"base ref {base_ref!r} does not resolve to a commit in {repository}")
        return completed.stdout.strip()

    def _branch_exists(self, repository: Path, branch: str) -> bool:
        completed = self._run(
            ("rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"),
            cwd=repository,
            allow_failure=True,
        )
        return completed.returncode == 0

    def _registered_worktrees(self, repository: Path) -> tuple[_RegisteredWorktree, ...]:
        completed = self._run(("worktree", "list", "--porcelain", "-z"), cwd=repository)
        return _parse_worktrees(completed.stdout)

    def _run(
        self,
        args: tuple[str, ...],
        *,
        cwd: Path,
        allow_failure: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        argv = self._git_argv(args)
        try:
            completed = subprocess.run(
                argv,
                cwd=str(cwd),
                check=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="surrogateescape",
                env=_git_environment(),
            )
        except OSError as exc:
            raise WorkspaceGitError(f"cannot execute git argv {argv!r}: {exc}", argv=argv) from exc
        if not allow_failure and completed.returncode != 0:
            raise self._failure(args, completed)
        return completed

    def _git_argv(self, args: tuple[str, ...]) -> tuple[str, ...]:
        # The target repository is untrusted input: its hooks and fsmonitor must not run in the host.
        return (
            self.git_executable,
            "-c",
            f"core.hooksPath={os.devnull}",
            "-c",
            "core.fsmonitor=false",
            *args,
        )

    def _failure(self, args: tuple[str, ...], completed: subprocess.CompletedProcess[str]) -> WorkspaceGitError:
        argv = self._git_argv(args)
        stderr = (completed.stderr or "").strip()
        suffix = f": {stderr}" if stderr else ""
        return WorkspaceGitError(
            f"git argv {argv!r} failed with exit code {completed.returncode}{suffix}",
            argv=argv,
            returncode=completed.returncode,
            stderr=completed.stderr or "",
        )


def _absolute(path: Path) -> Path:
    return Path(path).expanduser().resolve(strict=False)


def _git_environment() -> dict[str, str]:
    env = {name: value for name, value in os.environ.items() if name not in _DROPPED_GIT_ENV}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _parse_status(output: str) -> tuple[WorkspaceStatusEntry, ...]:
    entries: list[WorkspaceStatusEntry] = []
    fields = output.split("\0")
    index = 0
    while index < len(fields):
        record = fields[index]
        index += 1
        if not record or len(record) < 4:
            continue
        original_path: str | None = None
        if (record[0] in {"R", "C"} or record[1] in {"R", "C"}) and index < len(fields):
            original_path = fields[index]
            index += 1
        entries.append(
            WorkspaceStatusEntry(
                path=record[3:],
                index_status=record[0],
                worktree_status=record[1],
                original_path=original_path,
            )
        )
    return tuple(entries)


def _parse_worktrees(output: str) -> tuple[_RegisteredWorktree, ...]:
    records: list[_RegisteredWorktree] = []
    current: dict[str, str] = {}
    for field in output.split("\0"):
        if field:
            key, _, value = field.partition(" ")
            current[key] = value
            continue
        if current.get("worktree"):
            records.append(
                _RegisteredWorktree(
                    path=_absolute(Path(current["worktree"])),
                    branch=current.get("branch"),
                    bare="bare" in current,
                )
            )
        current = {}
    return tuple(records)
