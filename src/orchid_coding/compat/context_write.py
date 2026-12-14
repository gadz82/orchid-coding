"""Managed-block writes for repository context files.

Repository instruction files are user-owned: a coding run may add or replace one
delimited managed block, never rewrite the whole file. Planning is a pure read
that returns a diff and does not touch disk. Applying a plan needs an explicit
high-risk ``agents_md_write`` approval and journals the change as a context edit,
which the report lists separately from code edits.
"""

from __future__ import annotations

import difflib
import hashlib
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
    allow_skill_workspace_management: bool = False,
) -> ContextWriteProposal:
    """Plan a managed-block write and return its diff without writing."""

    root_path = Path(root).expanduser().resolve()
    target, relative = _resolve_target(root_path, path)
    if target.name == "SKILL.md" and not allow_skill_workspace_management:
        raise ContextWriteError(
            "SKILL.md writes require compat.allow_skill_workspace_management",
            code="context_write_skill_management_refused",
        )
    if BEGIN_MARKER in content or END_MARKER in content:
        raise ContextWriteError("the new content must not contain managed markers")
    before = target.read_text(encoding="utf-8") if target.exists() else ""
    after = _replace_or_append(before, content)
    diff = _unified_diff(relative, before, after)
    return ContextWriteProposal(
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
    if approval.decision != "approve":
        raise ContextWriteError("the context write was not approved", code="context_write_approval_denied")
    if _request_value(approval, "risk") != "high":
        raise ContextWriteError("context writes require a high-risk approval", code="context_write_approval_required")
    requested_path = _request_value(approval, "path")
    if requested_path is not None and requested_path != proposal.path:
        raise ContextWriteError(
            f"the approval names {requested_path!r}, not {proposal.path!r}",
            code="context_write_approval_mismatch",
        )
    if not proposal.changed:
        return ContextWriteResult(proposal=proposal, applied=False)
    target = proposal.root / proposal.path
    current = target.read_text(encoding="utf-8") if target.exists() else ""
    if _sha256_text(current) != proposal.before_sha256:
        raise ContextWriteError(
            "the context file changed after the proposal was approved",
            code="context_write_stale",
        )
    temporary = target.with_name(f".{target.name}.orchid-tmp")
    temporary.write_text(proposal.after, encoding="utf-8")
    temporary.replace(target)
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


def _resolve_target(root: Path, path: str | Path) -> tuple[Path, str]:
    candidate = Path(path)
    if candidate.is_absolute():
        target = candidate.resolve()
    else:
        target = (root / candidate).resolve()
    if not target.is_relative_to(root):
        raise ContextWriteError("the context file is outside the repository", code="context_write_out_of_scope")
    if target.name not in _CONTEXT_FILES:
        raise ContextWriteError("only AGENTS.md and SKILL.md can be context-written")
    relative = target.relative_to(root)
    if any(part in _RESERVED_DIRECTORIES for part in relative.parts):
        raise ContextWriteError("context writes cannot touch .orchid or .knowledge", code="context_write_reserved")
    return target, relative.as_posix()


def _replace_or_append(before: str, content: str) -> str:
    block = f"{BEGIN_MARKER}\n{content.rstrip()}\n{END_MARKER}\n"
    if before.count(BEGIN_MARKER) != before.count(END_MARKER) or before.count(BEGIN_MARKER) > 1:
        raise ContextWriteError("the existing file has unbalanced or repeated managed markers")
    if BEGIN_MARKER in before:
        start = before.index(BEGIN_MARKER)
        end = before.index(END_MARKER, start) + len(END_MARKER)
        suffix = before[end:]
        suffix = suffix.removeprefix("\n")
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


def _request_value(approval: CodingApproval, name: str) -> Any:
    request = approval.request if isinstance(approval.request, Mapping) else {}
    return request.get(name)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
