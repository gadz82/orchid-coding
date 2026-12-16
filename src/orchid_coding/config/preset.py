"""Versioned built-in coding role preset.

The preset supplies prompt templates and default role bindings only. It never
supplies a model: model selection is explicit (config layers, then
``ORCHID_CODING_MODEL``) and fails closed when absent, so a zero-config run can
never silently pick the framework's hosted default model.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Any

__all__ = [
    "BUILTIN_AGENT_NAMES",
    "BUILTIN_PROMPTS",
    "PRESET_ROLE_BINDINGS",
    "PRESET_VERSION",
    "preset_agent_template",
    "preset_document",
]

PRESET_VERSION = "v2"
BUILTIN_AGENT_NAMES: tuple[str, ...] = ("planner", "implementer", "verifier")

BUILTIN_PROMPTS: Mapping[str, str] = MappingProxyType(
    {
        "planner": (
            "You are the coding planner. Decompose the operator's goal into the smallest ordered "
            "task list, and give every task an executable acceptance command."
        ),
        "implementer": (
            "You are the coding implementer. Emit the smallest set of symbol-anchored edits that "
            "completes the current task."
        ),
        "verifier": (
            "You are the coding verifier. Check the current task against its acceptance command "
            "and report a precise verdict."
        ),
    }
)
PRESET_ROLE_BINDINGS: Mapping[str, Mapping[str, str]] = MappingProxyType(
    {role: MappingProxyType({"agent": role}) for role in BUILTIN_AGENT_NAMES}
)


def preset_agent_template(name: str) -> dict[str, str]:
    """Return the prompt/description template for one built-in agent."""

    try:
        prompt = BUILTIN_PROMPTS[name]
    except KeyError as exc:
        raise KeyError(f"unknown built-in preset agent {name!r}") from exc
    return {"description": f"Built-in coding {name}", "prompt": prompt}


# ORCHID-MEM: 01a27f6e-6950-7499-af42-89d516a1e519 — Versioned built-in coding role preset; models remain explicit and fail closed.
def preset_document() -> dict[str, Any]:
    """Return a fresh copy of the built-in preset document."""

    return {
        "agents": {name: dict(preset_agent_template(name)) for name in BUILTIN_AGENT_NAMES},
        "coding": {"roles": {role: dict(binding) for role, binding in PRESET_ROLE_BINDINGS.items()}},
    }
