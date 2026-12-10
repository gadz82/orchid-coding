"""The immutable handle to a coding run's git worktree.

The value object carries identity only. Creating, diffing and disposing the
worktree belong to :mod:`orchid_coding.workspace.git`, which keeps this module
importable without a repository, a filesystem or a running git process.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

__all__ = ["OrchidWorkspace"]


@dataclass(frozen=True, slots=True)
class OrchidWorkspace:
    """Where one run reads and writes code, and where it started from."""

    root: Path
    repository: Path
    base_ref: str
    base_sha: str
    branch: str
    run_id: str
