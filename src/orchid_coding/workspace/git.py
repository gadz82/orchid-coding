"""Git worktree lifecycle for one coding run.

Trust boundary: the parent process environment is trusted for ``PATH``, the git
binary and the neutral ``cat`` used as a filter. The target repository's config,
attributes, hooks, filters and content are untrusted: filter drivers are
discovered and overridden before any command that reads worktree content, hooks
and fsmonitor are disabled, inherited git-config injection variables are
dropped, and status/diff run against the admin directory derived from the parent
repository's worktree metadata rather than from ``<root>/.git``.

Bare repositories are not supported: a coding run needs a working tree, so they
are refused with ``workspace_not_git`` instead of pretending a worktree exists.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar

from .workspace import OrchidWorkspace

if TYPE_CHECKING:
    from ..store.base import CodingRun

__all__ = [
    "DEFAULT_BRANCH_PREFIX",
    "GIT_TIMEOUT_SECONDS",
    "WorkspaceDirtyError",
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
GIT_TIMEOUT_SECONDS = 300.0
_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\Z")
_FILTER_KEY = re.compile(r"^filter\..*\.(clean|smudge|process|required)$")
_FILTER_KEYS = frozenset({"clean", "smudge", "process", "required"})
# A command-line config key splits on '=', so a driver containing one cannot be overridden safely.
_SAFE_FILTER_DRIVER = re.compile(r"[A-Za-z0-9._-]+\Z")
_DROPPED_GIT_ENV = frozenset(
    {
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_ASKPASS",
        "GIT_ATTR_NOSYSTEM",
        "GIT_CEILING_DIRECTORIES",
        "GIT_COMMON_DIR",
        "GIT_CONFIG",
        "GIT_CONFIG_COUNT",
        "GIT_CONFIG_GLOBAL",
        "GIT_CONFIG_NOSYSTEM",
        "GIT_CONFIG_PARAMETERS",
        "GIT_CONFIG_SYSTEM",
        "GIT_DIFF_OPTS",
        "GIT_DIR",
        "GIT_DISCOVERY_ACROSS_FILESYSTEM",
        "GIT_EDITOR",
        "GIT_EXTERNAL_DIFF",
        "GIT_GLOB_PATHSPECS",
        "GIT_ICASE_PATHSPECS",
        "GIT_INDEX_FILE",
        "GIT_LITERAL_PATHSPECS",
        "GIT_NAMESPACE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_PAGER",
        "GIT_PROXY_COMMAND",
        "GIT_QUARANTINE_PATH",
        "GIT_REPLACE_REF_BASE",
        "GIT_SEQUENCE_EDITOR",
        "GIT_SSH",
        "GIT_SSH_COMMAND",
        "GIT_WORK_TREE",
        "SSH_ASKPASS",
    }
)
_DROPPED_GIT_ENV_PREFIXES = ("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")


class WorkspaceError(RuntimeError):
    """Base class for lifecycle failures; ``code`` is stable machine output."""

    code: ClassVar[str] = "workspace_error"


class WorkspaceNotGitError(WorkspaceError):
    """The declared target is not a git working tree, so worktrees cannot exist."""

    code: ClassVar[str] = "workspace_not_git"

    def __init__(self, repository: Path, *, reason: str | None = None) -> None:
        self.repository = Path(repository)
        detail = reason or "is not a git working tree; a coding run needs a worktree"
        super().__init__(f"{self.repository} {detail}")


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

    def __init__(self, root: Path, *, reason: str | None = None) -> None:
        self.root = Path(root)
        detail = reason or "is missing or no longer registered"
        super().__init__(f"workspace worktree {self.root} {detail}")


class WorkspaceHasChildrenError(WorkspaceError):
    """Registered child worktrees would be orphaned by removing the parent."""

    code: ClassVar[str] = "workspace_has_children"

    def __init__(self, root: Path, children: tuple[Path, ...]) -> None:
        self.root = Path(root)
        self.children = tuple(Path(child) for child in children)
        names = ", ".join(str(child) for child in self.children)
        super().__init__(f"cannot dispose {self.root}: registered child worktree(s) remain: {names}")


class WorkspaceDirtyError(WorkspaceError):
    """Disposal would discard tracked, untracked or ignored work."""

    code: ClassVar[str] = "workspace_dirty"

    def __init__(self, root: Path, paths: tuple[str, ...]) -> None:
        self.root = Path(root)
        self.paths = tuple(paths)
        preview = ", ".join(self.paths[:5])
        suffix = ", ..." if len(self.paths) > 5 else ""
        super().__init__(
            f"workspace {self.root} has {len(self.paths)} uncommitted path(s): {preview}{suffix}; "
            "pass force=True to discard them"
        )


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

    @property
    def is_ignored(self) -> bool:
        return self.index_status == "!" and self.worktree_status == "!"

    @property
    def is_untracked(self) -> bool:
        return self.index_status == "?" and self.worktree_status == "?"


@dataclass(frozen=True, slots=True)
class WorkspaceDisposal:
    """What a disposed workspace leaves behind: the kept branch and its changes.

    ``diff`` and ``status`` are captured before removal. A forced disposal
    removes tracked, untracked and ignored work; the diff carries tracked text,
    while ``untracked`` and ``ignored`` name the paths whose contents are not
    captured. The branch itself is never deleted.
    """

    branch: str
    base_sha: str
    diff: str
    status: tuple[WorkspaceStatusEntry, ...]
    untracked: tuple[str, ...] = ()
    ignored: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class _RegisteredWorktree:
    path: Path
    branch: str | None
    bare: bool


@dataclass(frozen=True, slots=True)
class _WorkspaceContext:
    repository: Path
    root: Path
    admin_dir: Path
    common_dir: Path
    filter_overrides: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class WorkspaceGit:
    """Create, inspect and dispose a run worktree of one target repository."""

    repository: Path
    worktree_root: Path
    base_ref: str = "main"
    branch_prefix: str = DEFAULT_BRANCH_PREFIX
    git_executable: str = "git"
    timeout_seconds: float = GIT_TIMEOUT_SECONDS
    allow_worktree_in_repository: bool = False

    def __post_init__(self) -> None:
        # A later chdir must not silently retarget git at another repository or worktree root.
        object.__setattr__(self, "repository", _absolute(Path(self.repository)))
        object.__setattr__(self, "worktree_root", _absolute(Path(self.worktree_root)))
        if not self.timeout_seconds > 0:
            raise WorkspaceInvalidError("timeout_seconds must be positive")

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
        overrides = self._filter_overrides(self._filter_drivers(repository))
        branch = self.branch_for(run_id)
        self._require_valid_branch(repository, branch, overrides)
        base_ref = self._safe_revision(self.base_ref, "base ref")
        base_sha = self._resolve_commit(repository, base_ref, overrides)
        candidate = self.worktree_root / run_id
        if os.path.lexists(candidate):
            raise WorkspaceExistsError(candidate, branch=branch)
        root = _absolute(candidate)
        if not root.is_relative_to(self.worktree_root):
            raise WorkspaceInvalidError(f"workspace root {root} escapes the configured worktree root")
        if root == repository or root.is_relative_to(repository / ".git"):
            raise WorkspaceInvalidError(f"workspace root {root} must not be the repository or its git directory")
        if not self.allow_worktree_in_repository and root.is_relative_to(repository):
            raise WorkspaceInvalidError(
                f"workspace root {root} is inside the target repository; set allow_worktree_in_repository to opt in"
            )
        if self._branch_exists(repository, branch, overrides):
            raise WorkspaceExistsError(root, branch=branch)

        add_args = ("worktree", "add", "--no-checkout", str(root), "-b", branch, base_sha)
        completed = self._run(add_args, cwd=repository, overrides=overrides, allow_failure=True)
        if completed.returncode != 0:
            # A concurrent run may have won the branch or the path after the pre-checks.
            if os.path.lexists(root) or self._branch_exists(repository, branch, overrides):
                raise WorkspaceExistsError(root, branch=branch)
            raise self._failure(self._git_argv(add_args, overrides=overrides), completed)

        workspace = OrchidWorkspace(
            root=root,
            repository=repository,
            base_ref=base_ref,
            base_sha=base_sha,
            branch=branch,
            run_id=run_id,
        )
        try:
            # Filters can be selected by includeIf conditions that only match the new
            # branch/gitdir, so populate only after re-enumerating in the worktree context.
            context = self._prepare_workspace(workspace)
            self._populate_worktree(context, base_sha)
        except Exception as exc:
            try:
                cleanup_error = self._discard_partial_worktree(repository, root, branch, overrides)
            except (OSError, RuntimeError, ValueError, WorkspaceError) as cleanup_exc:
                raise WorkspaceGitError(f"create failed for {root}: {exc}; cleanup failed: {cleanup_exc}") from exc
            if cleanup_error:
                raise WorkspaceGitError(f"create failed for {root}: {exc}; cleanup failed: {cleanup_error}") from exc
            raise
        return workspace

    def load(self, run: CodingRun) -> OrchidWorkspace:
        """Re-attach to the worktree a previous attempt recorded.

        The run row is the only trusted description of the worktree: the path
        must still be registered under this adapter's worktree root, its
        ``.git`` link must point at the registered admin directory and the
        recorded branch must still be checked out. A missing or repurposed
        worktree raises ``workspace_lost``; silently recreating it would run
        edits against a tree the operator never reviewed.
        """

        if not run.workspace_path:
            raise WorkspaceInvalidError(f"run {run.id!r} has no recorded workspace path")
        root = _absolute(Path(run.workspace_path))
        try:
            repository = self._require_repository()
        except WorkspaceNotGitError as exc:
            raise WorkspaceLostError(root, reason="is gone together with its target repository") from exc
        branch = run.branch or self.branch_for(run.id)
        workspace = OrchidWorkspace(
            root=root,
            repository=repository,
            base_ref=run.base_ref or self.base_ref,
            base_sha=run.base_sha or "",
            branch=branch,
            run_id=run.id,
        )
        context = self._prepare_workspace(workspace)
        self._require_checked_out_branch(context, branch)
        return workspace

    def head_sha(self, workspace: OrchidWorkspace) -> str:
        """Return the commit the worktree currently has checked out.

        The read uses the same hardened plumbing as ``status`` and ``diff``:
        untrusted filters are overridden, hooks and fsmonitor are disabled, and
        the admin directory comes from the registered worktree metadata rather
        than from the worktree's own ``.git`` link.
        """

        context = self._prepare_workspace(workspace)
        completed = self._run(
            ("rev-parse", "--verify", "HEAD"),
            cwd=context.root,
            overrides=context.filter_overrides,
            git_dir=context.admin_dir,
            work_tree=context.root,
        )
        value = completed.stdout.strip()
        if not re.fullmatch(r"[0-9a-fA-F]{40,64}", value):
            raise WorkspaceGitError(f"git reported an invalid HEAD for {context.root}: {value!r}")
        return value

    def status(self, workspace: OrchidWorkspace, *, include_ignored: bool = False) -> tuple[WorkspaceStatusEntry, ...]:
        """List changed paths, including untracked files and optionally ignored paths."""

        context = self._prepare_workspace(workspace)
        return self._status(context, include_ignored=include_ignored)

    def diff(self, workspace: OrchidWorkspace) -> str:
        """Render tracked changes against ``base_sha``; untracked paths appear in status."""

        context = self._prepare_workspace(workspace)
        return self._diff(context, workspace.base_sha)

    def child_worktrees(self, workspace: OrchidWorkspace) -> tuple[Path, ...]:
        """List worktrees registered under the run worktree, in git's order."""

        context = self._prepare_workspace(workspace)
        return self._child_worktrees(context)

    def dispose(self, workspace: OrchidWorkspace, *, force: bool = False) -> WorkspaceDisposal:
        """Remove the worktree and keep its branch, refusing dirty work by default.

        ``force=True`` discards tracked, untracked and ignored work. Tracked text
        remains in ``diff``; untracked and ignored contents are not captured and
        are reported by path in ``untracked``/``ignored``.
        """

        context = self._prepare_workspace(workspace)
        children = self._child_worktrees(context)
        if children:
            raise WorkspaceHasChildrenError(context.root, children)
        status = self._status(context, include_ignored=True)
        if status and not force:
            raise WorkspaceDirtyError(context.root, tuple(entry.path for entry in status))
        diff = self._diff(context, workspace.base_sha)
        untracked = tuple(entry.path for entry in status if entry.is_untracked)
        ignored = tuple(entry.path for entry in status if entry.is_ignored)

        remove_args = ["worktree", "remove"]
        if force:
            remove_args.append("--force")
        remove_args.append(str(context.root))
        args = tuple(remove_args)
        completed = self._run(
            args,
            cwd=context.repository,
            overrides=context.filter_overrides,
            git_dir=context.common_dir,
            allow_failure=True,
        )
        if completed.returncode != 0:
            if not context.root.exists():
                raise WorkspaceLostError(workspace.root)
            raise self._failure(
                self._git_argv(args, overrides=context.filter_overrides, git_dir=context.common_dir), completed
            )
        return WorkspaceDisposal(
            branch=workspace.branch,
            base_sha=workspace.base_sha,
            diff=diff,
            status=status,
            untracked=untracked,
            ignored=ignored,
        )

    def _populate_worktree(self, context: _WorkspaceContext, base_sha: str) -> None:
        base_sha = self._safe_revision(base_sha, "base sha")
        self._run(
            ("reset", "--hard", base_sha),
            cwd=context.root,
            overrides=context.filter_overrides,
            git_dir=context.admin_dir,
            work_tree=context.root,
        )

    def _discard_partial_worktree(
        self,
        repository: Path,
        root: Path,
        branch: str,
        overrides: tuple[str, ...],
    ) -> str | None:
        problems: list[str] = []
        if os.path.lexists(root):
            args = ("worktree", "remove", "--force", "--force", str(root))
            completed = self._run(args, cwd=repository, overrides=overrides, allow_failure=True)
            if completed.returncode != 0:
                if root.is_dir() and not root.is_symlink():
                    shutil.rmtree(root, ignore_errors=True)
                if os.path.lexists(root):
                    problems.append(f"worktree {root} could not be removed")
                pruned = self._run(("worktree", "prune"), cwd=repository, overrides=overrides, allow_failure=True)
                if pruned.returncode != 0:
                    problems.append("worktree prune failed")
        if self._branch_exists(repository, branch, overrides):
            completed = self._run(("branch", "-D", branch), cwd=repository, overrides=overrides, allow_failure=True)
            if completed.returncode != 0 or self._branch_exists(repository, branch, overrides):
                problems.append(f"branch {branch!r} could not be deleted")
        return "; ".join(problems) or None

    def _status(self, context: _WorkspaceContext, *, include_ignored: bool) -> tuple[WorkspaceStatusEntry, ...]:
        args = ["status", "--porcelain=v1", "-z", "--untracked-files=all"]
        if include_ignored:
            args.append("--ignored=matching")
        completed = self._run(
            tuple(args),
            cwd=context.root,
            overrides=context.filter_overrides,
            git_dir=context.admin_dir,
            work_tree=context.root,
        )
        return _parse_status(completed.stdout)

    def _diff(self, context: _WorkspaceContext, base_sha: str) -> str:
        base_sha = self._safe_revision(base_sha, "base sha")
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
            cwd=context.root,
            overrides=context.filter_overrides,
            git_dir=context.admin_dir,
            work_tree=context.root,
        )
        return completed.stdout

    def _child_worktrees(self, context: _WorkspaceContext) -> tuple[Path, ...]:
        return tuple(
            record.path
            for record in self._registered_worktrees(context.repository, context.filter_overrides)
            if record.path != context.root and record.path.is_relative_to(context.root)
        )

    def _prepare_workspace(self, workspace: OrchidWorkspace) -> _WorkspaceContext:
        repository = self._require_repository()
        self._require_matching_repository(workspace, repository)
        source_drivers = self._filter_drivers(repository)
        overrides = self._filter_overrides(source_drivers)
        root = _absolute(workspace.root)
        if not root.is_relative_to(self.worktree_root):
            raise WorkspaceInvalidError(f"workspace root {root} is outside the configured worktree root")
        if root == repository:
            raise WorkspaceInvalidError("the repository root is not a run worktree")
        if not root.is_dir():
            raise WorkspaceLostError(workspace.root)
        registered = self._registered_worktrees(repository, overrides)
        if root not in {record.path for record in registered}:
            raise WorkspaceLostError(workspace.root)
        git_file = root / ".git"
        if git_file.is_symlink() or (git_file.exists() and not git_file.is_file()):
            raise WorkspaceInvalidError(f"{git_file} is not a regular gitdir file")
        if not git_file.exists():
            raise WorkspaceLostError(workspace.root)
        common_dir = self._common_dir(repository, overrides)
        admin_dir = self._expected_admin_dir(common_dir, git_file)
        if admin_dir is None or not admin_dir.is_dir():
            raise WorkspaceLostError(workspace.root)
        self._verify_git_file(git_file, admin_dir)
        # The run worktree can carry its own worktree config; treat those drivers as untrusted too.
        worktree_drivers = self._filter_drivers(root, git_dir=admin_dir, work_tree=root)
        if not worktree_drivers.issubset(source_drivers):
            overrides = self._filter_overrides(source_drivers | worktree_drivers)
        return _WorkspaceContext(
            repository=repository,
            root=root,
            admin_dir=admin_dir,
            common_dir=common_dir,
            filter_overrides=overrides,
        )

    def _require_matching_repository(self, workspace: OrchidWorkspace, repository: Path) -> None:
        if _absolute(workspace.repository) != repository:
            raise WorkspaceInvalidError(
                f"workspace repository {workspace.repository} is not the adapter repository {repository}"
            )

    def _require_repository(self) -> Path:
        repository = self.repository
        if not repository.is_dir():
            raise WorkspaceNotGitError(self.repository)
        completed = self._run(("rev-parse", "--show-toplevel"), cwd=repository, allow_failure=True)
        if completed.returncode != 0:
            if self._is_bare_repository(repository):
                raise WorkspaceNotGitError(
                    self.repository,
                    reason="is a bare repository with no working tree; a coding run needs a worktree",
                )
            raise WorkspaceNotGitError(self.repository)
        top_level_value = completed.stdout.strip()
        if not top_level_value:
            raise WorkspaceNotGitError(self.repository)
        top_level = _absolute_from(repository, top_level_value)
        if not top_level.is_dir():
            raise WorkspaceNotGitError(self.repository)
        return top_level

    def _is_bare_repository(self, repository: Path) -> bool:
        completed = self._run(("rev-parse", "--is-bare-repository"), cwd=repository, allow_failure=True)
        return completed.returncode == 0 and completed.stdout.strip() == "true"

    def _require_valid_branch(self, repository: Path, branch: str, overrides: tuple[str, ...]) -> None:
        if branch.startswith("-") or any(character.isspace() or character == "\0" for character in branch):
            raise WorkspaceInvalidError(f"branch {branch!r} is not a valid git branch name")
        completed = self._run(
            ("check-ref-format", "--branch", branch),
            cwd=repository,
            overrides=overrides,
            allow_failure=True,
        )
        if completed.returncode != 0:
            raise WorkspaceInvalidError(f"branch {branch!r} is not a valid git branch name")

    def _require_checked_out_branch(self, context: _WorkspaceContext, expected: str) -> None:
        completed = self._run(
            ("rev-parse", "--abbrev-ref", "HEAD"),
            cwd=context.root,
            overrides=context.filter_overrides,
            git_dir=context.admin_dir,
            work_tree=context.root,
        )
        actual = completed.stdout.strip()
        if actual != expected:
            raise WorkspaceLostError(
                context.root,
                reason=f"is checked out on {actual!r}, not the recorded branch {expected!r}",
            )

    def _safe_revision(self, value: str, label: str) -> str:
        if not value or value.startswith("-") or any(character.isspace() or character == "\0" for character in value):
            raise WorkspaceInvalidError(f"{label} {value!r} cannot be passed safely to git")
        return value

    def _resolve_commit(self, repository: Path, base_ref: str, overrides: tuple[str, ...]) -> str:
        completed = self._run(
            ("rev-parse", "--verify", "--quiet", f"{base_ref}^{{commit}}"),
            cwd=repository,
            overrides=overrides,
            allow_failure=True,
        )
        if completed.returncode != 0:
            raise WorkspaceInvalidError(f"base ref {base_ref!r} does not resolve to a commit in {repository}")
        return completed.stdout.strip()

    def _branch_exists(self, repository: Path, branch: str, overrides: tuple[str, ...]) -> bool:
        completed = self._run(
            ("rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"),
            cwd=repository,
            overrides=overrides,
            allow_failure=True,
        )
        return completed.returncode == 0

    def _common_dir(self, repository: Path, overrides: tuple[str, ...]) -> Path:
        completed = self._run(("rev-parse", "--git-common-dir"), cwd=repository, overrides=overrides)
        value = completed.stdout.strip()
        if not value:
            raise WorkspaceGitError("git reported an empty common directory")
        common_dir = _absolute_from(repository, value)
        if not common_dir.is_dir():
            raise WorkspaceGitError(f"git common directory {common_dir} is missing")
        return common_dir

    def _expected_admin_dir(self, common_dir: Path, git_file: Path) -> Path | None:
        # `worktree list --porcelain` has no gitdir field; each admin directory records
        # its worktree in a gitdir file inside the parent repository's trusted metadata.
        worktrees_dir = common_dir / "worktrees"
        if not worktrees_dir.is_dir():
            return None
        target = _absolute(git_file)
        try:
            entries = sorted(worktrees_dir.iterdir())
        except OSError as exc:
            raise WorkspaceInvalidError(f"worktree metadata {worktrees_dir} is unreadable: {exc}") from exc
        for entry in entries:
            if not entry.is_dir():
                continue
            gitdir_file = entry / "gitdir"
            try:
                value = gitdir_file.read_text(encoding="utf-8", errors="surrogateescape").strip()
            except OSError:
                continue
            if value and _absolute_from(entry, value) == target:
                return _absolute(entry)
        return None

    def _verify_git_file(self, git_file: Path, admin_dir: Path) -> None:
        try:
            content = git_file.read_text(encoding="utf-8", errors="surrogateescape").strip()
        except OSError as exc:
            raise WorkspaceLostError(git_file.parent) from exc
        if not content.startswith("gitdir:"):
            raise WorkspaceInvalidError(f"{git_file} does not name a gitdir")
        declared = content.partition(":")[2].strip()
        if not declared or _absolute_from(git_file.parent, declared) != admin_dir:
            raise WorkspaceInvalidError(f"{git_file} does not point at the registered admin directory {admin_dir}")

    def _filter_drivers(
        self,
        cwd: Path,
        *,
        git_dir: Path | None = None,
        work_tree: Path | None = None,
    ) -> set[str]:
        # A filter is a repository-configured host command; command-line config must win.
        args = ("config", "--name-only", "--get-regexp", _FILTER_KEY.pattern)
        completed = self._run(
            args,
            cwd=cwd,
            git_dir=git_dir,
            work_tree=work_tree,
            allow_failure=True,
        )
        if completed.returncode not in {0, 1}:
            raise self._failure(
                self._git_argv(args, git_dir=git_dir, work_tree=work_tree),
                completed,
            )
        drivers: set[str] = set()
        for line in completed.stdout.splitlines():
            prefix, separator, key = line.rpartition(".")
            if separator and prefix.startswith("filter.") and key.lower() in _FILTER_KEYS:
                driver = prefix[len("filter.") :]
                if driver:
                    drivers.add(driver)
        return drivers

    def _filter_overrides(self, drivers: set[str]) -> tuple[str, ...]:
        overrides: list[str] = []
        for driver in sorted(drivers):
            if not _SAFE_FILTER_DRIVER.fullmatch(driver):
                raise WorkspaceInvalidError(
                    f"filter driver {driver!r} cannot be neutralized safely; refusing the repository"
                )
            overrides.extend(("-c", f"filter.{driver}.clean=cat"))
            overrides.extend(("-c", f"filter.{driver}.smudge=cat"))
            overrides.extend(("-c", f"filter.{driver}.process="))
            overrides.extend(("-c", f"filter.{driver}.required=false"))
        return tuple(overrides)

    def _registered_worktrees(self, repository: Path, overrides: tuple[str, ...]) -> tuple[_RegisteredWorktree, ...]:
        completed = self._run(
            ("worktree", "list", "--porcelain", "-z"),
            cwd=repository,
            overrides=overrides,
        )
        return _parse_worktrees(completed.stdout)

    def _run(
        self,
        args: tuple[str, ...],
        *,
        cwd: Path,
        overrides: tuple[str, ...] = (),
        git_dir: Path | None = None,
        work_tree: Path | None = None,
        allow_failure: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        argv = self._git_argv(args, overrides=overrides, git_dir=git_dir, work_tree=work_tree)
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
                stdin=subprocess.DEVNULL,
                timeout=self.timeout_seconds,
            )
        except subprocess.TimeoutExpired as exc:
            raise WorkspaceGitError(
                f"git argv {argv!r} timed out after {self.timeout_seconds:g}s",
                argv=argv,
            ) from exc
        except OSError as exc:
            raise WorkspaceGitError(f"cannot execute git argv {argv!r}: {exc}", argv=argv) from exc
        if not allow_failure and completed.returncode != 0:
            raise self._failure(argv, completed)
        return completed

    def _git_argv(
        self,
        args: tuple[str, ...],
        *,
        overrides: tuple[str, ...] = (),
        git_dir: Path | None = None,
        work_tree: Path | None = None,
    ) -> tuple[str, ...]:
        argv = [self.git_executable, "-c", f"core.hooksPath={os.devnull}", "-c", "core.fsmonitor=false"]
        argv.extend(overrides)
        if git_dir is not None:
            argv.append(f"--git-dir={git_dir}")
        if work_tree is not None:
            argv.append(f"--work-tree={work_tree}")
        argv.extend(args)
        return tuple(argv)

    def _failure(self, argv: tuple[str, ...], completed: subprocess.CompletedProcess[str]) -> WorkspaceGitError:
        stderr = (completed.stderr or "").strip()
        suffix = f": {stderr}" if stderr else ""
        return WorkspaceGitError(
            f"git argv {argv!r} failed with exit code {completed.returncode}{suffix}",
            argv=argv,
            returncode=completed.returncode,
            stderr=completed.stderr or "",
        )


def _absolute(path: Path) -> Path:
    try:
        return Path(path).expanduser().resolve(strict=False)
    except (OSError, RuntimeError, ValueError) as exc:
        raise WorkspaceInvalidError(f"path {path!r} cannot be resolved") from exc


def _absolute_from(base: Path, value: str) -> Path:
    try:
        path = Path(value).expanduser()
        return _absolute(path if path.is_absolute() else base / path)
    except WorkspaceInvalidError:
        raise
    except (OSError, RuntimeError, ValueError) as exc:
        raise WorkspaceInvalidError(f"git reported a path that cannot be resolved: {value!r}") from exc


def _git_environment() -> dict[str, str]:
    # Inherited git config injection is untrusted; only the parent PATH and binaries are trusted.
    env = {
        name: value
        for name, value in os.environ.items()
        if name.upper() not in _DROPPED_GIT_ENV and not name.upper().startswith(_DROPPED_GIT_ENV_PREFIXES)
    }
    env.update(
        {
            "GIT_ATTR_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_SYSTEM": os.devnull,
            "GIT_OPTIONAL_LOCKS": "0",
            "GIT_TERMINAL_PROMPT": "0",
        }
    )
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
