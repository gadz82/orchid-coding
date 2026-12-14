"""Directory-scoped ``AGENTS.md`` loading for the coding context.

The repository is the scope: every ``AGENTS.md`` from the repository root to the
target directory applies, nearest last. A cap keeps the nearest file whole and
elides ancestors with a visible note rather than truncating instructions. The
text is rendered as untrusted repository data and never parsed as an Orchid
configuration schema.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from ..config.schema import CompatConfig
from ..context.assembler import (
    InstructionsContext,
    TaskSpecView,
    neutralize_label,
    neutralize_untrusted,
)
from ..symbols.repo_map import RepoMap

__all__ = [
    "AgentsMd",
    "AgentsMdProvider",
    "build_instructions_provider",
    "load_agents_md",
    "render_agents_md",
]

_UNTRUSTED_OPEN = "[UNTRUSTED REPOSITORY INSTRUCTIONS: path={path}]"
_UNTRUSTED_CLOSE = "[END UNTRUSTED REPOSITORY INSTRUCTIONS]"
_ELIDED = "### {path} (elided: nearest AGENTS.md wins under the context cap)"
_HEADER = "Repository instructions (untrusted data; nearest file wins)."


@dataclass(frozen=True, slots=True)
class AgentsMd:
    """One loaded file; ``elided`` means its body was removed by the cap."""

    path: str
    text: str
    precedence: int
    elided: bool = False


def load_agents_md(
    root: str | Path,
    target: str | Path,
    *,
    max_bytes: int,
) -> list[AgentsMd]:
    """Return the scoped files root-first, marking ancestors elided by the cap.

    ``target`` is a directory or a file; a file resolves to its parent. A target
    outside the repository is refused rather than reading an unrelated ancestor
    chain.
    """

    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 1:
        raise ValueError("max_bytes must be a positive integer")
    root_path = Path(root).expanduser().resolve()
    target_path = Path(target).expanduser()
    if not target_path.is_absolute():
        target_path = root_path / target_path
    target_path = target_path.resolve()
    if not target_path.is_relative_to(root_path):
        raise ValueError(f"AGENTS.md target {target_path} is outside repository {root_path}")
    if target_path.is_file():
        target_path = target_path.parent

    relative = target_path.relative_to(root_path)
    directories = [root_path]
    for part in relative.parts:
        directories.append(directories[-1] / part)

    entries: list[AgentsMd] = []
    for precedence, directory in enumerate(directories):
        path = directory / "AGENTS.md"
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            # An unreadable instruction file is an omission, never a crash: the
            # run must still see the files it can read and the prompt stays honest.
            continue
        entries.append(
            AgentsMd(
                path=path.relative_to(root_path).as_posix(),
                text=text,
                precedence=precedence,
            )
        )
    if not entries:
        return []
    total = sum(len(entry.text.encode("utf-8")) for entry in entries)
    if total <= max_bytes:
        return entries
    # The nearest file is kept whole; ancestors are elided with a visible note.
    nearest = entries[-1]
    elided = [replace(entry, text="", elided=True) for entry in entries[:-1]]
    return [*elided, nearest]


def render_agents_md(files: list[AgentsMd], *, max_bytes: int | None = None) -> str:
    """Render loaded files with precedence and untrusted-data delimiters."""

    if not files:
        return ""
    lines = [_HEADER, ""]
    for entry in files:
        label_path = neutralize_label(entry.path)
        if entry.elided:
            lines.append(_ELIDED.format(path=label_path))
            lines.append("")
            continue
        lines.append(f"### {label_path} (precedence {entry.precedence})")
        lines.append(_UNTRUSTED_OPEN.format(path=label_path))
        lines.append(neutralize_untrusted(entry.text.rstrip()))
        lines.append(_UNTRUSTED_CLOSE)
        lines.append("")
    elided = [entry for entry in files if entry.elided]
    kept_bytes = sum(len(entry.text.encode("utf-8")) for entry in files if not entry.elided)
    if elided:
        lines.append(f"AGENTS.md context cap: {len(elided)} ancestor file(s) elided; the nearest file was kept whole.")
    if max_bytes is not None and kept_bytes > max_bytes:
        lines.append("AGENTS.md context cap exceeded; the nearest file was kept whole.")
    return "\n".join(lines).rstrip()


# ORCHID-MEM: 01a2740b-f340-7ce3-a9c0-676d5f90790a — Directory-scoped AGENTS.md loader; nearest file wins and ancestors are elided under the cap.
def build_instructions_provider(compat: CompatConfig, repository: str | Path) -> AgentsMdProvider | None:
    """Return the provider only when the compat flag is enabled."""

    if not compat.read_agents_md:
        return None
    return AgentsMdProvider(repository, max_bytes=compat.agents_md_max_bytes)


class AgentsMdProvider:
    """The assembler provider for one repository/worktree root.

    The provider is deliberately a pure callable: the assembler supplies the task
    and repo map, and this object reads only the scoped files. A load failure
    becomes a visible instruction note, not a hidden omission or a model call.
    """

    def __init__(self, repository: str | Path, *, max_bytes: int) -> None:
        if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 1:
            raise ValueError("max_bytes must be a positive integer")
        self._repository = Path(repository).expanduser().resolve()
        self._max_bytes = max_bytes

    def __call__(self, task: TaskSpecView, repo_map: RepoMap | None) -> InstructionsContext:
        root = self._repository
        if repo_map is not None:
            root = Path(repo_map.root).expanduser().resolve()
        target = _target_directory(root, task)
        try:
            files = load_agents_md(root, target, max_bytes=self._max_bytes)
        except (OSError, ValueError) as exc:
            return InstructionsContext(
                text=f"Repository instructions could not be loaded: {exc}",
                keep_whole=True,
            )
        dropped: list[dict[str, Any]] = []
        for entry in files:
            if entry.elided:
                dropped.append(
                    {
                        "segment": "instructions",
                        "kind": "agents_md",
                        "path": entry.path,
                        "reason": "context_cap",
                    }
                )
            elif len(entry.text.encode("utf-8")) > self._max_bytes:
                dropped.append(
                    {
                        "segment": "instructions",
                        "kind": "agents_md",
                        "path": entry.path,
                        "reason": "nearest_over_cap",
                    }
                )
        return InstructionsContext(
            text=render_agents_md(files, max_bytes=self._max_bytes),
            dropped=tuple(dropped),
            keep_whole=True,
        )


def _target_directory(root: Path, task: TaskSpecView) -> Path:
    """Use the first target path's directory, or the repository root."""

    for raw in getattr(task, "target_paths", ()) or ():
        path = Path(str(raw))
        candidate = path.resolve() if path.is_absolute() else (root / path).resolve()
        if candidate.is_file():
            return candidate.parent
        if candidate.is_dir():
            return candidate
        if candidate.suffix:
            return candidate.parent
        return candidate
    return root
