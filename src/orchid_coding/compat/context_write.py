"""Managed-block writes for repository context files.

Repository instruction files are user-owned: a coding run may add or replace one
delimited managed block, never rewrite the whole file. Planning is a pure read
that returns a diff and does not touch disk. Applying a plan needs an explicit
high-risk ``agents_md_write`` approval, is bound to the proposal's run and path,
and journals the change as a context edit that the report lists separately from
code edits.
"""

from __future__ import annotations

import difflib
import hashlib
import os
import stat
import tempfile
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..store.base import CodingApproval, CodingEdit, OrchidCodingStore

__all__ = [
    "BEGIN_MARKER",
    "END_MARKER",
    "ContextWriteError",
    "ContextWriteProposal",
    "ContextWriteResult",
    "apply_context_write",
    "plan_context_write",
    "resolve_context_write_target",
]

BEGIN_MARKER = "<!-- ORCHID-CODING:BEGIN -->"
END_MARKER = "<!-- ORCHID-CODING:END -->"
_CONTEXT_FILES = frozenset({"AGENTS.md", "SKILL.md"})
_RESERVED_DIRECTORIES = frozenset({".orchid", ".knowledge"})


class ContextWriteError(RuntimeError):
    """A context write is malformed, out of scope or lacks approval."""

    code = "context_write_invalid"

    def __init__(self, detail: str, *, code: str = "context_write_invalid") -> None:
        self.code = code
        super().__init__(detail)


@dataclass(frozen=True, slots=True)
class ContextWriteProposal:
    """A dry-run plan; ``diff`` is what the operator approves."""

    run_id: str
    root: Path
    path: str
    before: str
    after: str
    diff: str
    before_sha256: str
    after_sha256: str

    @property
    def changed(self) -> bool:
        return self.after != self.before


@dataclass(frozen=True, slots=True)
class ContextWriteResult:
    """The applied file and its journal row, when a store was supplied."""

    proposal: ContextWriteProposal
    applied: bool
    edit: CodingEdit | None = None


def plan_context_write(
    root: str | Path,
    path: str | Path,
    content: str,
    *,
    run_id: str,
    allow_skill_workspace_management: bool = False,
) -> ContextWriteProposal:
    """Plan a managed-block write and return its diff without writing."""

    if not run_id or not run_id.strip():
        raise ContextWriteError("the proposal needs a run id")
    root_path = Path(root).expanduser().resolve()
    target, relative = resolve_context_write_target(
        root_path,
        path,
        allow_skill_workspace_management=allow_skill_workspace_management,
    )
    if BEGIN_MARKER in content or END_MARKER in content:
        raise ContextWriteError("the new content must not contain managed markers")
    before = _read_text(target)
    after = _replace_or_append(before, content)
    diff = _unified_diff(relative, before, after)
    return ContextWriteProposal(
        run_id=run_id,
        root=root_path,
        path=relative,
        before=before,
        after=after,
        diff=diff,
        before_sha256=_sha256_text(before),
        after_sha256=_sha256_text(after),
    )


# ORCHID-MEM: 01a27437-3fef-7b53-a6c4-77b5f9057ef4 — Managed-block context writes: dry-run diff, high-risk approval and a separate context-edit journal.
async def apply_context_write(
    proposal: ContextWriteProposal,
    *,
    approval: CodingApproval | None,
    store: OrchidCodingStore | None = None,
    at: str | None = None,
) -> ContextWriteResult:
    """Apply a proposal after a matching high-risk approval; journal the edit."""

    if approval is None:
        raise ContextWriteError("an agents_md_write approval is required", code="context_write_approval_required")
    if approval.kind != "agents_md_write":
        raise ContextWriteError(
            f"approval kind {approval.kind!r} cannot write context files",
            code="context_write_approval_required",
        )
    if approval.decision != "approve" or approval.decided_at is None:
        raise ContextWriteError("the context write was not approved", code="context_write_approval_denied")
    if approval.run_id != proposal.run_id:
        raise ContextWriteError(
            f"the approval belongs to run {approval.run_id!r}, not {proposal.run_id!r}",
            code="context_write_approval_mismatch",
        )
    if _request_value(approval, "risk") != "high":
        raise ContextWriteError("context writes require a high-risk approval", code="context_write_approval_required")
    requested_path = _request_value(approval, "path")
    if requested_path != proposal.path:
        raise ContextWriteError(
            f"the approval names {requested_path!r}, not {proposal.path!r}",
            code="context_write_approval_mismatch",
        )
    approved_before = _request_value(approval, "before_sha256")
    approved_after = _request_value(approval, "after_sha256")
    if approved_before is None or approved_after is None:
        raise ContextWriteError(
            "the agents_md_write approval must bind before_sha256 and after_sha256",
            code="context_write_approval_mismatch",
        )
    if approved_before != proposal.before_sha256:
        raise ContextWriteError(
            "the context file no longer matches the baseline the approval covered",
            code="context_write_stale",
        )
    if approved_after != proposal.after_sha256:
        raise ContextWriteError(
            "the proposed context write does not match the approved plan",
            code="context_write_approval_mismatch",
        )
    approved_content = _request_value(approval, "context_content")
    if not isinstance(approved_content, str) or not approved_content.strip() or len(approved_content) > 20_000:
        raise ContextWriteError(
            "the agents_md_write approval must include the approved context content",
            code="context_write_approval_mismatch",
        )
    if not proposal.changed:
        return ContextWriteResult(proposal=proposal, applied=False)
    root_path = Path(proposal.root).expanduser().resolve()
    target, relative = resolve_context_write_target(root_path, proposal.path, allow_skill_workspace_management=True)
    if relative != proposal.path.replace("\\", "/"):
        raise ContextWriteError(
            "the context-write path must be the normalized repository-relative path",
            code="context_write_out_of_scope",
        )
    current = _read_text(target)
    if _sha256_text(current) != proposal.before_sha256:
        raise ContextWriteError(
            "the context file changed after the proposal was approved",
            code="context_write_stale",
        )
    _write_atomic(target, proposal.after, proposal.path)
    now = at or datetime.now(UTC).isoformat()
    edit = CodingEdit(
        id=uuid.uuid4().hex,
        run_id=approval.run_id,
        task_id=approval.task_id,
        path=proposal.path,
        anchor={
            "managed_block": True,
            "before_sha256": proposal.before_sha256,
            "after_sha256": proposal.after_sha256,
        },
        op="context_write",
        author="agent",
        applied_at=now,
        before_hash=proposal.before_sha256,
        after_hash=proposal.after_sha256,
        rationale="approved managed-block context write",
    )
    if store is not None:
        await store.record_edit(edit)
    return ContextWriteResult(proposal=proposal, applied=True, edit=edit)


def resolve_context_write_target(
    root: str | Path,
    path: str | Path,
    *,
    allow_skill_workspace_management: bool = False,
) -> tuple[Path, str]:
    """Validate a managed-block target path and enforce the SKILL.md flag."""

    root_path = Path(root).expanduser().resolve()
    target, relative = _resolve_target(root_path, path)
    if target.name == "SKILL.md" and not allow_skill_workspace_management:
        raise ContextWriteError(
            "SKILL.md writes require compat.allow_skill_workspace_management",
            code="context_write_skill_management_refused",
        )
    return target, relative


def _resolve_target(root: Path, path: str | Path) -> tuple[Path, str]:
    candidate = Path(path)
    if _has_symlink_component(root, candidate):
        raise ContextWriteError(
            f"{candidate} traverses a symlink; refusing to write through it",
            code="context_write_out_of_scope",
        )
    lexical = Path(os.path.abspath(candidate if candidate.is_absolute() else root / candidate))
    try:
        resolved = lexical.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise ContextWriteError(f"the context path cannot be resolved: {exc}") from exc
    if not resolved.is_relative_to(root):
        raise ContextWriteError("the context file is outside the repository", code="context_write_out_of_scope")
    if resolved.name not in _CONTEXT_FILES:
        raise ContextWriteError("only AGENTS.md and SKILL.md can be context-written")
    relative = resolved.relative_to(root)
    if any(part in _RESERVED_DIRECTORIES for part in relative.parts):
        raise ContextWriteError("context writes cannot touch .orchid or .knowledge", code="context_write_reserved")
    if resolved != lexical:
        # A symlink in any component would make the bytes written differ from
        # the path the operator approved, so no path with a symlink is written.
        raise ContextWriteError(
            f"{lexical} traverses a symlink ({lexical} -> {resolved})",
            code="context_write_out_of_scope",
        )
    if resolved.exists() and not resolved.is_file():
        raise ContextWriteError(f"{resolved.name} is not a regular file", code="context_write_invalid")
    return resolved, relative.as_posix()


def _has_symlink_component(root: Path, candidate: Path) -> bool:
    if candidate.is_absolute():
        try:
            relative = candidate.relative_to(root)
        except ValueError:
            return False
    else:
        relative = candidate
    current = root
    for part in relative.parts:
        if part in {"", "."}:
            continue
        if part == "..":
            current = current.parent
            continue
        current = current / part
        try:
            if current.is_symlink():
                return True
        except OSError:
            return True
    return False


def _replace_or_append(before: str, content: str) -> str:
    block = f"{BEGIN_MARKER}\n{content.rstrip()}\n{END_MARKER}\n"
    if before.count(BEGIN_MARKER) != before.count(END_MARKER) or before.count(BEGIN_MARKER) > 1:
        raise ContextWriteError("the existing file has unbalanced or repeated managed markers")
    if BEGIN_MARKER in before:
        start = before.index(BEGIN_MARKER)
        end = before.index(END_MARKER)
        if end < start:
            raise ContextWriteError("the existing file has unbalanced managed markers")
        suffix = before[end + len(END_MARKER) :].removeprefix("\n")
        return before[:start] + block + suffix
    prefix = before
    if prefix and not prefix.endswith("\n"):
        prefix += "\n"
    if prefix:
        prefix += "\n"
    return prefix + block


def _unified_diff(relative: str, before: str, after: str) -> str:
    before_lines = before.splitlines(keepends=True)
    after_lines = after.splitlines(keepends=True)
    return "".join(
        difflib.unified_diff(
            before_lines,
            after_lines,
            fromfile=f"a/{relative}",
            tofile=f"b/{relative}",
        )
    )


def _read_text(path: Path) -> str:
    if path.exists() and not path.is_file():
        raise ContextWriteError(f"{path.name} is not a regular file", code="context_write_invalid")
    try:
        raw = path.read_bytes() if path.exists() else b""
    except OSError as exc:
        raise ContextWriteError(f"{path.name} could not be read: {exc}") from exc
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ContextWriteError(f"{path.name} is not valid UTF-8: {exc}") from exc


def _write_atomic(path: Path, text: str, relative: str) -> None:
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except OSError:
        mode = 0o600
    try:
        descriptor, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    except OSError as exc:
        raise ContextWriteError(f"{relative} could not be staged for writing: {exc}") from exc
    temporary = Path(temp_name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(text.encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
        try:
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        except OSError:
            # A directory fsync is a durability bonus; the replace already happened.
            pass
    except OSError as exc:
        raise ContextWriteError(f"{relative} could not be replaced atomically: {exc}") from exc
    finally:
        if temporary.exists():
            try:
                temporary.unlink()
            except OSError:
                pass


def _request_value(approval: CodingApproval, name: str) -> Any:
    request = approval.request if isinstance(approval.request, Mapping) else {}
    return request.get(name)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
