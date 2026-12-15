"""Compatibility loaders for repository context files."""

from __future__ import annotations

from .agents_md import (
    AgentsMd,
    AgentsMdProvider,
    build_instructions_provider,
    load_agents_md,
    render_agents_md,
)
from .context_write import (
    BEGIN_MARKER,
    END_MARKER,
    ContextWriteError,
    ContextWriteProposal,
    ContextWriteResult,
    apply_context_write,
    plan_context_write,
)
from .skill_md import (
    OrchidSkill,
    SkillError,
    SkillIndex,
    SkillIssue,
    discover_skills,
    load_skills,
    read_skill,
)

__all__ = [
    "BEGIN_MARKER",
    "END_MARKER",
    "AgentsMd",
    "AgentsMdProvider",
    "ContextWriteError",
    "ContextWriteProposal",
    "ContextWriteResult",
    "OrchidSkill",
    "SkillError",
    "SkillIndex",
    "SkillIssue",
    "apply_context_write",
    "build_instructions_provider",
    "discover_skills",
    "load_agents_md",
    "load_skills",
    "plan_context_write",
    "read_skill",
    "render_agents_md",
]
