"""Sandboxed coding run mode for the Orchid AI framework.

The curated public surface is the facade, the task and result values, the
approval values, the workspace and sandbox ports, the store port and the host
tool declaration. Adapters (SQLite, Docker, Typer) stay importable from their
modules without widening this list.
"""

from __future__ import annotations

from .facade import CodingFacadeError, OrchidCodingAgent
from .host.policy import HostTool
from .run.pause import CodingApprovalDecision, CodingApprovalRequest
from .run.session import CodingRunResult
from .run.task import CodingTaskSpec
from .sandbox.base import OrchidSandbox
from .store.base import OrchidCodingStore
from .workspace.workspace import OrchidWorkspace

__version__ = "0.1.0"

__all__ = [
    "CodingApprovalDecision",
    "CodingApprovalRequest",
    "CodingFacadeError",
    "CodingRunResult",
    "CodingTaskSpec",
    "HostTool",
    "OrchidCodingAgent",
    "OrchidCodingStore",
    "OrchidSandbox",
    "OrchidWorkspace",
    "__version__",
]
