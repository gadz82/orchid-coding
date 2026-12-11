"""Coding roles, their prompts and the strict response parsers."""

from __future__ import annotations

from .prompts import (
    IMPLEMENTER_SCHEMA,
    PLANNER_SCHEMA,
    ImplementerMessage,
    PlannerMessage,
    PromptParseError,
    build_implementer_messages,
    build_planner_messages,
    parse_implementer_response,
    parse_planner_response,
)
from .roles import (
    ROLE_NAMES,
    CodingRole,
    CodingRoles,
    RoleAgentMissingError,
    RoleConfigError,
    RoleError,
    RoleName,
    assert_independent,
    resolve_roles,
)

__all__ = [
    "IMPLEMENTER_SCHEMA",
    "PLANNER_SCHEMA",
    "ROLE_NAMES",
    "CodingRole",
    "CodingRoles",
    "ImplementerMessage",
    "PlannerMessage",
    "PromptParseError",
    "RoleAgentMissingError",
    "RoleConfigError",
    "RoleError",
    "RoleName",
    "assert_independent",
    "build_implementer_messages",
    "build_planner_messages",
    "parse_implementer_response",
    "parse_planner_response",
    "resolve_roles",
]
