"""Trusted host tools: policy, exact-prefix matching, execution and audit.

The policy imports only the standard library at runtime; the executor depends on
the store port, not on a database adapter. Importing this package never creates
a process or opens a database.
"""

from __future__ import annotations

from .executor import (
    ApprovalHook,
    HostToolApproval,
    HostToolApprovalDeniedError,
    HostToolApprovalRequest,
    HostToolExecutor,
    HostToolResult,
    HostToolTimeoutError,
)
from .policy import (
    DisabledHostTool,
    HostTool,
    HostToolCommand,
    HostToolError,
    HostToolHashMismatchError,
    HostToolNotDeclaredError,
    HostToolPolicy,
    HostToolPrefixMismatchError,
    HostToolUnavailableError,
)

__all__ = [
    "ApprovalHook",
    "DisabledHostTool",
    "HostTool",
    "HostToolApproval",
    "HostToolApprovalDeniedError",
    "HostToolApprovalRequest",
    "HostToolCommand",
    "HostToolError",
    "HostToolExecutor",
    "HostToolHashMismatchError",
    "HostToolNotDeclaredError",
    "HostToolPolicy",
    "HostToolPrefixMismatchError",
    "HostToolResult",
    "HostToolTimeoutError",
    "HostToolUnavailableError",
]
