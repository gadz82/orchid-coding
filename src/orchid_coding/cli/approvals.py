"""Inline approval rendering and the human editor correction path.

The REPL renders the pending request itself instead of delegating to Rich: a
machine-readable summary, the proposed diff, the affected edits and the risk are
all plain text, so the same render is testable and the CLI has no UI dependency.

An ``edit`` decision opens the configured editor on a temporary copy of each
affected file in its proposed post-apply state. The corrected content is turned
back into a module ``SymbolEdit`` whose anchor carries the current file hash, so
the real :class:`~orchid_coding.edit.applier.EditApplier` can refuse a stale
correction. The applied edit is journalled in ``coding_edits`` with
``author="human"`` and both hashes before the run resumes.
"""

from __future__ import annotations

import os
import shlex
import subprocess
import tempfile
import uuid
from collections.abc import Callable, Iterable
from dataclasses import asdict
from datetime import UTC
from pathlib import Path, PurePosixPath
from typing import Any, Protocol

from ..config.schema import TargetConfig
from ..edit.applier import EditApplier
from ..edit.ir import EditError, SymbolAnchor, SymbolEdit, sha256_text
from ..edit.registry import backend_for, backend_selector
from ..run.pause import CodingApprovalDecision, CodingApprovalRequest
from ..run.session import Clock, CodingRunResult, SystemClock
from ..store.base import CodingEdit, OrchidCodingStore
from .render import (
    ColorMode,
    render_diff,
    render_heading,
    render_metadata,
    render_prompt,
    render_risk,
)

__all__ = [
    "EditorRunner",
    "EditorUnavailable",
    "InlineApprovals",
    "render_request",
]

Prompt = Callable[[str], str]
Output = Callable[[str], None]
EditorRunner = Callable[[tuple[str, ...], Path], int]
ApplierFactory = Callable[[Path], Any]

_APPROVAL_ANSWERS = frozenset({"a", "approve", "r", "reject", "e", "edit", "q", "queue"})
_REJECT_CANCEL = frozenset({"q", "cancel"})
_TEMP_PROBE_BYTES = 8192


class EditorUnavailable(RuntimeError):
    """The configured editor cannot be started, so the run must stay paused."""

    code = "editor_unavailable"


class _ResumePort(Protocol):
    async def resume(self, run_id: str, decision: CodingApprovalDecision) -> CodingRunResult: ...


def render_request(request: CodingApprovalRequest, *, mode: ColorMode = "plain") -> str:
    """Render the approval request with semantic tokens and non-colour cues."""

    lines = [
        render_heading(f"approval required: {request.kind}", mode=mode),
        render_metadata(f"task: {request.task_id}", mode=mode),
        render_risk(request.risk, mode=mode),
        render_metadata(f"summary: {request.summary}", mode=mode),
    ]
    if request.edits:
        lines.append(render_heading("edits:", mode=mode))
        for edit in request.edits:
            symbol = edit.anchor.symbol or "<module>"
            lines.append(render_metadata(f"- {edit.anchor.file}: {edit.op} {symbol} ({edit.anchor.kind})", mode=mode))
            if edit.rationale:
                lines.append(render_metadata(f"  rationale: {edit.rationale}", mode=mode))
    else:
        lines.append(render_metadata("edits: (none; this approval is not an edit)", mode=mode))
    if request.diff.strip():
        lines.append(render_heading("proposed diff:", mode=mode))
        lines.append(render_diff(request.diff.rstrip(), mode=mode))
    else:
        lines.append(render_metadata("proposed diff: (no diff)", mode=mode))
    return "\n".join(lines)


# ORCHID-MEM: 01a26996-01f8-7feb-bfbe-4c0514351422 — Inline approval renderer and editor correction through the real applier.
class InlineApprovals:
    """Ask one deterministic decision and record it through the facade."""

    def __init__(
        self,
        store: OrchidCodingStore,
        *,
        editor: str = "$EDITOR",
        target: TargetConfig | None = None,
        editor_runner: EditorRunner | None = None,
        applier_factory: ApplierFactory | None = None,
        output: Output = print,
        prompt: Prompt = input,
        clock: Clock | None = None,
        color_mode: ColorMode = "plain",
    ) -> None:
        self._store = store
        self._editor = editor
        self._target = target or TargetConfig()
        self._editor_runner = editor_runner or _run_editor
        self._applier_factory = applier_factory
        self._output = output
        self._prompt = prompt
        self._clock = clock or SystemClock()
        self._color_mode = color_mode

    def render_request(self, request: CodingApprovalRequest, *, mode: ColorMode | None = None) -> str:
        return render_request(request, mode=mode or self._color_mode)

    def render(self, request: CodingApprovalRequest) -> str:
        return self.render_request(request)

    async def handle(
        self,
        facade: _ResumePort,
        run_id: str,
        request: CodingApprovalRequest,
        *,
        workspace_path: Path | None = None,
    ) -> CodingRunResult | None:
        """Render, ask and resume; return ``None`` whenever the run stays paused."""

        self._output(self.render(request))
        while True:
            try:
                answer = self._prompt(
                    render_prompt(
                        "approval: [a]pprove, [r]eject, [e]dit, [q]uiet (leave paused): ",
                        mode=self._color_mode,
                    )
                )
            except (EOFError, KeyboardInterrupt):
                self._output("no approval answer was read; the run stays paused")
                return None
            choice = answer.strip().lower()
            if choice not in _APPROVAL_ANSWERS:
                self._output("choose approve, reject or edit (q leaves the run paused)")
                continue
            if choice in {"a", "approve"}:
                return await self._resume(facade, run_id, CodingApprovalDecision(decision="approve"))
            if choice in {"r", "reject"}:
                feedback = self._read_feedback()
                if feedback is None:
                    continue
                return await self._resume(
                    facade,
                    run_id,
                    CodingApprovalDecision(decision="reject", feedback=feedback),
                )
            if choice in {"e", "edit"}:
                corrected = await self._editor_correction(run_id, request, workspace_path)
                if corrected is None:
                    return None
                return await self._resume(
                    facade,
                    run_id,
                    CodingApprovalDecision(decision="edit", edits=corrected),
                )
            self._output("the run stays paused; use /approvals when you are ready")
            return None

    def _read_feedback(self) -> str | None:
        while True:
            try:
                feedback = self._prompt(
                    render_prompt("feedback for the next attempt (q cancels): ", mode=self._color_mode)
                )
            except (EOFError, KeyboardInterrupt):
                self._output("no feedback was read; the run stays paused")
                return None
            text = feedback.strip()
            if text.lower() in _REJECT_CANCEL:
                if text:
                    self._output("reject cancelled; the run stays paused")
                return None
            if text:
                return text
            self._output("reject needs feedback so the next attempt knows what to change")

    async def _resume(
        self,
        facade: _ResumePort,
        run_id: str,
        decision: CodingApprovalDecision,
    ) -> CodingRunResult | None:
        try:
            return await facade.resume(run_id, decision)
        except Exception as exc:  # noqa: BLE001 - a failed decision must leave the run resumable
            code = getattr(exc, "code", None) or "internal_error"
            self._output(f"resume failed ({code}): {exc}")
            return None

    async def _editor_correction(
        self,
        run_id: str,
        request: CodingApprovalRequest,
        workspace_path: Path | None,
    ) -> tuple[SymbolEdit, ...] | None:
        if not request.edits:
            self._output("this approval has no proposed edits; approve or reject instead")
            return None
        if workspace_path is None or not workspace_path.is_dir():
            self._output("cannot open the editor: the run worktree is missing; the run stays paused")
            return None
        argv = _editor_argv(self._editor)
        if argv is None:
            name = _editor_label(self._editor)
            self._output(f"cannot open an editor: {name} is not set or empty; the run stays paused")
            return None

        groups = _group_edits(request.edits)
        corrections: list[_Correction] = []
        changed = False
        with tempfile.TemporaryDirectory(prefix="orchid-coding-edit-") as temporary:
            for index, (relative, edits) in enumerate(groups.items(), start=1):
                safe = _safe_relative_path(relative)
                if safe is None:
                    self._output(
                        f"cannot edit {relative!r}: the path must be repository-relative and stay in the worktree; "
                        "the run stays paused"
                    )
                    return None
                path = workspace_path / safe
                if not path.is_file():
                    self._output(f"cannot edit {safe}: the file is missing from the worktree; the run stays paused")
                    return None
                try:
                    raw = path.read_bytes()
                    current = raw.decode("utf-8")
                except (OSError, UnicodeDecodeError) as exc:
                    self._output(f"cannot read {relative} as UTF-8: {exc}; the run stays paused")
                    return None
                proposed = _proposed_content(safe, current, edits, raw)
                if isinstance(proposed, EditorUnavailable):
                    self._output(proposed.args[0])
                    return None
                temp_path = Path(temporary) / _temp_name(index, safe)
                try:
                    temp_path.write_bytes(proposed.encode("utf-8"))
                except OSError as exc:
                    self._output(f"cannot stage {safe} for the editor: {exc}; the run stays paused")
                    return None
                try:
                    return_code = self._editor_runner(argv, temp_path)
                except OSError as exc:
                    self._output(
                        f"cannot start the editor ({_editor_label(self._editor)}): {exc}; the run stays paused"
                    )
                    return None
                if return_code != 0:
                    self._output(f"the editor exited with status {return_code}; the run stays paused")
                    return None
                try:
                    corrected = temp_path.read_bytes().decode("utf-8")
                except (OSError, UnicodeDecodeError) as exc:
                    self._output(f"cannot read the corrected {safe}: {exc}; the run stays paused")
                    return None
                if corrected == proposed:
                    corrections.append(_Correction(safe, current, corrected))
                    continue
                changed = True
                corrections.append(_Correction(safe, current, corrected))

        if not changed:
            self._output("the editor made no changes; the run stays paused (choose approve to accept the proposal)")
            return None

        try:
            applier = self._applier_for(workspace_path)
        except Exception as exc:  # noqa: BLE001 - an unavailable applier leaves the run paused
            self._output(f"cannot apply the correction: {exc}; the run stays paused")
            return None
        applied: list[SymbolEdit] = []
        for correction in corrections:
            edit = SymbolEdit(
                anchor=SymbolAnchor(
                    file=correction.file,
                    symbol="",
                    kind="module",
                    content_hash=sha256_text(correction.current),
                ),
                op="replace",
                new_text=correction.corrected,
                rationale="human correction from the editor",
            )
            try:
                result = applier.apply(edit)
            except Exception as exc:  # noqa: BLE001 - an applier failure leaves the run paused
                self._output(f"cannot apply the correction to {correction.file}: {exc}; the run stays paused")
                return None
            if not result.ok:
                self._output(
                    f"cannot apply the correction to {correction.file}: "
                    f"{result.error_code}: {result.error_detail}; the run stays paused"
                )
                return None
            try:
                await self._store.record_edit(
                    CodingEdit(
                        id=uuid.uuid4().hex,
                        run_id=run_id,
                        path=correction.file,
                        anchor=asdict(edit.anchor),
                        op=edit.op,
                        author="human",
                        applied_at=_now(self._clock),
                        task_id=request.task_id,
                        before_hash=result.before_sha,
                        after_hash=result.after_sha,
                        rationale=edit.rationale,
                    )
                )
            except Exception as exc:  # noqa: BLE001 - a missing journal entry must be reported, not hidden
                self._output(
                    f"the correction to {correction.file} was applied but could not be journalled: "
                    f"{exc}; the run stays paused"
                )
                return None
            applied.append(edit)
        return tuple(applied)

    def _applier_for(self, workspace_path: Path) -> Any:
        if self._applier_factory is not None:
            return self._applier_factory(workspace_path)
        return EditApplier(
            workspace_path,
            include=self._target.include,
            exclude=self._target.exclude,
            allow_delete=self._target.allow_delete,
            backend_selector=backend_selector(workspace_path),
        )


class _Correction:
    __slots__ = ("corrected", "current", "file")

    def __init__(self, file: str, current: str, corrected: str) -> None:
        self.file = file
        self.current = current
        self.corrected = corrected


def _safe_relative_path(file: str) -> str | None:
    if not file or "\x00" in file or "\\" in file:
        return None
    pure = PurePosixPath(file)
    if pure.is_absolute() or any(part == ".." for part in pure.parts):
        return None
    relative = pure.as_posix()
    if relative in {"", "."}:
        return None
    return relative


def _group_edits(edits: Iterable[SymbolEdit]) -> dict[str, list[SymbolEdit]]:
    groups: dict[str, list[SymbolEdit]] = {}
    for edit in edits:
        groups.setdefault(edit.anchor.file, []).append(edit)
    return groups


def _proposed_content(
    relative: str,
    current: str,
    edits: Iterable[SymbolEdit],
    raw: bytes,
) -> str | EditorUnavailable:
    source = current
    try:
        for edit in edits:
            backend = backend_for(relative, head=raw[:_TEMP_PROBE_BYTES])
            source = backend.apply(source, edit, relative)
    except EditError as exc:
        return EditorUnavailable(f"cannot prepare {relative} for the editor: {exc.code}: {exc.detail}")
    except (OSError, ValueError) as exc:
        return EditorUnavailable(f"cannot prepare {relative} for the editor: {exc}")
    return source


def _temp_name(index: int, relative: str) -> str:
    name = Path(relative).name
    return f"{index:03d}-{name}"


def _editor_argv(editor: str) -> tuple[str, ...] | None:
    value = editor.strip()
    if value.startswith("${") and value.endswith("}"):
        value = os.environ.get(value[2:-1], "").strip()
    elif value.startswith("$"):
        value = os.environ.get(value[1:], "").strip()
    if not value:
        return None
    try:
        argv = shlex.split(value)
    except ValueError:
        return None
    return tuple(argv) if argv else None


def _editor_label(editor: str) -> str:
    value = editor.strip()
    if value.startswith("${") and value.endswith("}"):
        return value
    if value.startswith("$"):
        return value
    return repr(value)


def _run_editor(argv: tuple[str, ...], path: Path) -> int:
    completed = subprocess.run([*argv, str(path)], check=False)
    return completed.returncode


def _now(clock: Clock) -> str:
    now = clock.now()
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    return now.astimezone(UTC).isoformat(timespec="microseconds")
