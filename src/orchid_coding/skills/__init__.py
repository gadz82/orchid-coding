"""Progressive-disclosure skill discovery and activation."""

from __future__ import annotations

from .activation import (
    SkillActivation,
    activate_skill,
    command_references,
    record_skill_activation,
)
from .index import SkillCatalog, SkillNotFoundError

__all__ = [
    "SkillActivation",
    "SkillCatalog",
    "SkillNotFoundError",
    "activate_skill",
    "command_references",
    "record_skill_activation",
]
