"""Skill activation: load a body, report command references and journal the use.

Activation is deliberately pure: it resolves the declared host tools and returns
the body plus any command references the operator did not declare. A skill never
executes a command and never changes the tool policy, target scope or approval
matrix. The catalog in :mod:`orchid_coding.skills.index` supplies the store
write, so this module stays free of I/O and model calls.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from ..compat.skill_md import OrchidSkill
from ..context.assembler import neutralize_label, neutralize_untrusted
from ..store.base import CodingSkillActivation, OrchidCodingStore

__all__ = [
    "SKILL_COMMAND_UNDECLARED",
    "SKILL_WORKSPACE_MANAGEMENT_REFUSED",
    "SkillActivation",
    "activate_skill",
    "command_references",
    "record_skill_activation",
]

_INLINE_CODE = re.compile(r"`([^`\n]+)`")
_FENCE = re.compile(r"```[^\n]*\n(.*?)```", re.DOTALL)
_COMMAND = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*$")
SKILL_COMMAND_UNDECLARED = "skill_command_undeclared"
SKILL_WORKSPACE_MANAGEMENT_REFUSED = "skill_workspace_management_refused"
_UNTRUSTED_OPEN = "[UNTRUSTED SKILL INSTRUCTIONS: path={path} skill={skill}]"
_UNTRUSTED_CLOSE = "[END UNTRUSTED SKILL INSTRUCTIONS]"


@dataclass(frozen=True, slots=True)
class SkillActivation:
    """The body and the declared-command audit for one activation."""

    skill: OrchidSkill
    body: str
    declared_commands: tuple[str, ...] = ()
    skipped_commands: tuple[str, ...] = ()
    refused: str | None = None

    @property
    def outcome(self) -> str:
        if self.refused:
            return "refused"
        return "partial" if self.skipped_commands else "activated"

    @property
    def issue_codes(self) -> tuple[str, ...]:
        """Typed codes for the report/CLI without turning a partial run into a failure."""

        codes: list[str] = []
        if self.refused:
            codes.append(SKILL_WORKSPACE_MANAGEMENT_REFUSED)
        if self.skipped_commands:
            codes.append(SKILL_COMMAND_UNDECLARED)
        return tuple(codes)

    @property
    def text(self) -> str:
        """Render the body as untrusted data with a path/name label."""

        if self.refused:
            return f"Skill {neutralize_label(self.skill.name)} was not activated: {neutralize_label(self.refused)}"
        label = _UNTRUSTED_OPEN.format(
            path=neutralize_label(self.skill.source.as_posix()),
            skill=neutralize_label(self.skill.name),
        )
        return f"{label}\n{neutralize_untrusted(self.body.rstrip())}\n{_UNTRUSTED_CLOSE}"


# ORCHID-MEM: 01a27437-3fbb-7f8a-816c-e6e378b07e96 — Pure skill activation: body as untrusted data, declared-command audit and no capability grant.
def activate_skill(
    skill: OrchidSkill,
    *,
    declared_tools: Mapping[str, Any] | None = None,
    allow_workspace_management: bool = False,
) -> SkillActivation:
    """Load one body and report undeclared command references without executing."""

    declared_names = _declared_names(declared_tools or {})
    if skill.manages_workspace and not allow_workspace_management:
        return SkillActivation(
            skill=skill,
            body="",
            declared_commands=declared_names,
            refused="workspace management is not allowed by the configured policy",
        )
    references = command_references(skill.body)
    skipped: list[str] = []
    for reference in references:
        token = reference.split(maxsplit=1)[0]
        if token not in declared_names:
            skipped.append(reference)
    return SkillActivation(
        skill=skill,
        body=skill.body,
        declared_commands=declared_names,
        skipped_commands=tuple(skipped),
    )


def command_references(body: str) -> tuple[str, ...]:
    """Extract deterministic command-like snippets from backticked code.

    Only inline code and fenced commands are considered. A path, flag or plain
    prose word is not a command reference, so the report does not turn every
    backticked identifier into an undeclared-command warning.
    """

    snippets: list[str] = []
    for match in _FENCE.finditer(body):
        snippets.extend(match.group(1).splitlines())
    snippets.extend(match.group(1) for match in _INLINE_CODE.finditer(body))
    references: list[str] = []
    seen: set[str] = set()
    for raw in snippets:
        line = raw.strip()
        if line.startswith("$ "):
            line = line[2:].strip()
        if not line:
            continue
        if " #" in line:
            line = line.split(" #", 1)[0].strip()
        if not line:
            continue
        parts = line.split(maxsplit=1)
        token = parts[0]
        if len(parts) == 1:
            # A lone backticked word is more often a symbol or prose than a
            # command; command references in skills carry at least one argument.
            continue
        if not _COMMAND.fullmatch(token):
            continue
        if "/" in token or token.startswith((".", "-")):
            continue
        if line not in seen:
            seen.add(line)
            references.append(line)
    return tuple(references)


async def record_skill_activation(
    activation: SkillActivation,
    *,
    store: OrchidCodingStore,
    run_id: str,
    task_id: str,
    clock: Callable[[], datetime] | None = None,
) -> CodingSkillActivation:
    """Persist one activation row; no body is stored, only its hash and outcome."""

    if not run_id or not run_id.strip():
        raise ValueError("run_id must be non-empty")
    if not task_id or not task_id.strip():
        raise ValueError("task_id must be non-empty")
    at = (clock or (lambda: datetime.now(UTC)))().astimezone(UTC).isoformat()
    row = CodingSkillActivation(
        id=uuid.uuid4().hex,
        run_id=run_id,
        task_id=task_id,
        skill=activation.skill.name,
        source_path=activation.skill.source.as_posix(),
        body_sha256=hashlib.sha256(activation.body.encode("utf-8")).hexdigest(),
        outcome=activation.outcome,
        skipped_commands=activation.skipped_commands,
        activated_at=at,
    )
    return await store.record_skill_activation(row)


def _declared_names(declared_tools: Mapping[str, Any]) -> tuple[str, ...]:
    names: set[str] = set()
    for name, value in declared_tools.items():
        names.add(str(name))
        prefix = getattr(value, "argv_prefix", None)
        if prefix is None and isinstance(value, Mapping):
            prefix = value.get("argv_prefix")
        if isinstance(prefix, str):
            names.add(prefix)
        elif isinstance(prefix, (list, tuple)) and prefix:
            names.add(str(prefix[0]))
    return tuple(sorted(names))
