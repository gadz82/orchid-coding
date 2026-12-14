"""Skill catalog: discovery, prompt index and activation journaling.

The catalog is the only object a run needs. It keeps the prompt-facing index
free of bodies, resolves a skill by name only when an activation happens, and
writes one ``coding_skill_activations`` row through the store port. It never
executes a skill command and never writes ``.orchid/`` or ``.knowledge/``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from ..compat.skill_md import (
    OrchidSkill,
    SkillIndex,
    SkillIssue,
    discover_skills,
)
from ..config.schema import CompatConfig
from ..store.base import OrchidCodingStore
from .activation import SkillActivation, activate_skill, record_skill_activation

__all__ = [
    "SkillActivation",
    "SkillCatalog",
    "SkillNotFoundError",
    "activate_skill",
    "record_skill_activation",
]


class SkillNotFoundError(LookupError):
    """The requested skill is not in this catalog."""

    code = "skill_not_found"


# ORCHID-MEM: 01a27437-3f87-78bb-8a9f-faab20f1ff1d — Skill catalog: name/description index, lazy activation and the activation journal.
@dataclass(frozen=True, slots=True)
class SkillCatalog:
    """Discovered skills, their prompt index and the activation bridge."""

    skills: tuple[OrchidSkill, ...]
    index: SkillIndex
    issues: tuple[SkillIssue, ...] = ()
    allow_workspace_management: bool = False

    @classmethod
    def from_config(cls, root: str | Path, compat: CompatConfig) -> SkillCatalog:
        """Discover only when ``compat.read_skill_md`` is enabled."""

        if not compat.read_skill_md:
            return cls(
                skills=(),
                index=SkillIndex(),
                allow_workspace_management=compat.allow_skill_workspace_management,
            )
        return cls.discover(
            root,
            compat.skill_paths,
            max_body_bytes=compat.skill_body_max_bytes,
            allow_workspace_management=compat.allow_skill_workspace_management,
        )

    @classmethod
    def discover(
        cls,
        root: str | Path,
        paths: Sequence[str],
        *,
        max_body_bytes: int,
        allow_workspace_management: bool = False,
    ) -> SkillCatalog:
        skills, issues = discover_skills(
            root,
            paths,
            max_body_bytes=max_body_bytes,
            allow_workspace_management=allow_workspace_management,
        )
        return cls(
            skills=skills,
            index=SkillIndex.from_skills(skills, issues),
            issues=issues,
            allow_workspace_management=allow_workspace_management,
        )

    def render(self, *, limit: int | None = None) -> str:
        """Render the prompt-visible index; bodies stay out of the prompt."""

        return self.index.render(limit=limit)

    def get(self, name: str) -> OrchidSkill:
        for skill in self.skills:
            if skill.name == name:
                return skill
        raise SkillNotFoundError(f"skill {name!r} was not discovered")

    async def activate(
        self,
        name: str,
        *,
        store: OrchidCodingStore,
        run_id: str,
        task_id: str,
        declared_tools: Mapping[str, Any] | None = None,
        allow_workspace_management: bool | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> SkillActivation:
        """Load one body and journal the activation through the store."""

        skill = self.get(name)
        effective = (
            self.allow_workspace_management if allow_workspace_management is None else allow_workspace_management
        )
        activation = activate_skill(
            skill,
            declared_tools=declared_tools,
            allow_workspace_management=effective,
        )
        await record_skill_activation(
            activation,
            store=store,
            run_id=run_id,
            task_id=task_id,
            clock=clock,
        )
        return activation
