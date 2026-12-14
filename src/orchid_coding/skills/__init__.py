"""Progressive-disclosure skill discovery and activation."""

from __future__ import annotations

from .activation import (
    SKILL_COMMAND_UNDECLARED,
    SKILL_WORKSPACE_MANAGEMENT_REFUSED,
    SkillActivation,
    activate_skill,
    command_references,
    record_skill_activation,
)
from .index import SkillCatalog, SkillNotFoundError

__all__ = [
    "SKILL_COMMAND_UNDECLARED",
    "SKILL_WORKSPACE_MANAGEMENT_REFUSED",
    "SkillActivation",
    "SkillCatalog",
    "SkillNotFoundError",
    "activate_skill",
    "command_references",
    "record_skill_activation",
]
