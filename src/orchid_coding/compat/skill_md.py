"""Progressive-disclosure discovery for ``SKILL.md`` repositories.

A skill is repository content, not a plugin: only its name and description are
exposed until a caller activates it. The loader reads the declared paths
deterministically, treats malformed or oversized skills as visible issues, and
never grants a capability. The YAML skills mechanism is deliberately separate
from the Orchid agent configuration schema.
"""

from __future__ import annotations

import re
import stat
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from ..context.assembler import neutralize_label

__all__ = [
    "OrchidSkill",
    "SkillError",
    "SkillIndex",
    "SkillIssue",
    "discover_skills",
    "load_skills",
    "read_skill",
]

_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_MAX_RAW_BYTES = 1_048_576
_HEADER = "Skill index (untrusted repository data; name and description only)."


class SkillError(RuntimeError):
    """A malformed, oversized or unreadable skill file."""

    code = "skill_invalid"

    def __init__(self, path: str | Path, detail: str) -> None:
        self.path = str(path)
        super().__init__(f"{self.path}: {detail}")


@dataclass(frozen=True, slots=True)
class SkillIssue:
    """One skipped skill file, retained so discovery is not silently lossy."""

    path: str
    code: str
    detail: str


@dataclass(frozen=True, slots=True)
class OrchidSkill:
    """A discovered skill; ``body`` is loaded only when activation asks for it."""

    name: str
    description: str
    body: str
    source: Path
    resources: tuple[str, ...] = ()
    manages_workspace: bool = False


# ORCHID-MEM: 01a27437-3f52-7620-bc69-5e47a16127f9 — SKILL.md discovery: deterministic paths, frontmatter validation and a body-free prompt index.
@dataclass(frozen=True, slots=True)
class SkillIndex:
    """The prompt-visible index: names and descriptions, never bodies."""

    skills: tuple[tuple[str, str], ...] = ()
    issues: tuple[SkillIssue, ...] = ()

    @classmethod
    def from_skills(
        cls,
        skills: Sequence[OrchidSkill],
        issues: Sequence[SkillIssue] = (),
    ) -> SkillIndex:
        """Build an index from loaded skills and skip issues."""

        return cls(
            skills=tuple((skill.name, skill.description) for skill in skills),
            issues=tuple(issues),
        )

    def render(self, *, limit: int | None = None) -> str:
        """Render only name/description pairs, optionally capped by count."""

        if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 0):
            raise ValueError("limit must be a non-negative integer")
        entries = self.skills if limit is None else self.skills[:limit]
        lines = [_HEADER, ""]
        if not entries:
            lines.append("(no skills discovered)")
        else:
            for name, description in entries:
                lines.append(f"- {neutralize_label(name)}: {neutralize_label(description)}")
        if self.issues:
            lines.extend(["", "Skipped skills:", ""])
            for issue in self.issues:
                lines.append(f"- {neutralize_label(issue.path)} ({issue.code}): {neutralize_label(issue.detail)}")
        return "\n".join(lines).rstrip()

    def names(self) -> tuple[str, ...]:
        return tuple(name for name, _ in self.skills)


def load_skills(
    root: str | Path,
    paths: Sequence[str],
    *,
    max_body_bytes: int,
    allow_workspace_management: bool = False,
) -> tuple[OrchidSkill, ...]:
    """Discover skills from configured paths, skipping invalid files.

    The explicit :func:`read_skill` entry point raises :class:`SkillError`; the
    bulk loader reports the same failures through :func:`discover_skills`.
    """

    skills, _ = discover_skills(
        root,
        paths,
        max_body_bytes=max_body_bytes,
        allow_workspace_management=allow_workspace_management,
    )
    return skills


def discover_skills(
    root: str | Path,
    paths: Sequence[str],
    *,
    max_body_bytes: int,
    allow_workspace_management: bool = False,
) -> tuple[tuple[OrchidSkill, ...], tuple[SkillIssue, ...]]:
    """Return loaded skills and visible issues for every configured path."""

    _validate_cap(max_body_bytes)
    root_path = Path(root).expanduser().resolve()
    candidate_files = _candidate_files(root_path, paths)
    loaded: list[OrchidSkill] = []
    issues: list[SkillIssue] = []
    seen: dict[str, str] = {}
    for path in candidate_files:
        try:
            skill = read_skill(path, max_body_bytes=max_body_bytes)
        except SkillError as exc:
            issues.append(SkillIssue(path=exc.path, code=exc.code, detail=str(exc).split(": ", 1)[-1]))
            continue
        if skill.manages_workspace and not allow_workspace_management:
            issues.append(
                SkillIssue(
                    path=skill.source.as_posix(),
                    code="skill_workspace_management_refused",
                    detail="the skill declares workspace management but the operator did not allow it",
                )
            )
            continue
        if skill.name in seen:
            issues.append(
                SkillIssue(
                    path=skill.source.as_posix(),
                    code="skill_duplicate",
                    detail=f"skill {skill.name!r} was already discovered at {seen[skill.name]}",
                )
            )
            continue
        seen[skill.name] = skill.source.as_posix()
        loaded.append(skill)
    loaded.sort(key=lambda skill: (skill.name, skill.source.as_posix()))
    return tuple(loaded), tuple(issues)


def read_skill(path: str | Path, *, max_body_bytes: int) -> OrchidSkill:
    """Read one ``SKILL.md`` file; a malformed file is a typed error."""

    _validate_cap(max_body_bytes)
    source = Path(path).expanduser().resolve()
    try:
        info = source.stat()
    except OSError as exc:
        raise SkillError(source, f"could not be read: {exc}") from exc
    if not stat.S_ISREG(info.st_mode):
        raise SkillError(source, "not a regular file")
    if info.st_size > max_body_bytes + _MAX_RAW_BYTES:
        raise SkillError(source, f"file is {info.st_size} bytes; refusing an unbounded read")
    try:
        raw = source.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise SkillError(source, f"could not be read: {exc}") from exc
    frontmatter, body = _split_frontmatter(raw, source)
    name = frontmatter.get("name")
    description = frontmatter.get("description")
    if not isinstance(name, str) or not _NAME.fullmatch(name.strip()):
        raise SkillError(source, "name must be a non-empty slug (letters, digits, '_', '.', '-')")
    if not isinstance(description, str) or not description.strip():
        raise SkillError(source, "description must be a non-empty string")
    resources = _resources(frontmatter.get("resources"), source)
    manages_workspace = frontmatter.get("manages_workspace", False)
    if not isinstance(manages_workspace, bool):
        raise SkillError(source, "manages_workspace must be a boolean")
    if len(body.encode("utf-8")) > max_body_bytes:
        raise SkillError(
            source,
            f"body is {len(body.encode('utf-8'))} bytes, above the {max_body_bytes}-byte cap",
        )
    return OrchidSkill(
        name=name.strip(),
        description=description.strip(),
        body=body,
        source=source,
        resources=resources,
        manages_workspace=manages_workspace,
    )


def _split_frontmatter(raw: str, source: Path) -> tuple[dict[str, Any], str]:
    text = raw.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    if not text.startswith("---\n"):
        raise SkillError(source, "missing YAML frontmatter")
    end = text.find("\n---", 4)
    if end < 0:
        raise SkillError(source, "unterminated YAML frontmatter")
    frontmatter_text = text[4:end]
    body = text[end + 4 :].removeprefix("\n").strip()
    try:
        parsed = yaml.safe_load(frontmatter_text)
    except yaml.YAMLError as exc:
        raise SkillError(source, f"invalid YAML frontmatter: {exc}") from exc
    if not isinstance(parsed, dict):
        raise SkillError(source, "frontmatter must be a mapping")
    return parsed, body


def _resources(value: Any, source: Path) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not all(isinstance(item, str) and item.strip() for item in value):
        raise SkillError(source, "resources must be a list of non-empty strings")
    resources: list[str] = []
    for item in value:
        candidate = Path(item)
        if candidate.is_absolute() or ".." in candidate.parts:
            raise SkillError(source, "resources must be repository-relative paths")
        resources.append(candidate.as_posix())
    return tuple(resources)


def _candidate_files(root: Path, paths: Sequence[str]) -> tuple[Path, ...]:
    candidates: set[Path] = set()
    relative_candidates: set[Path] = set()
    for raw in paths:
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError("skill paths must be non-empty strings")
        declared = Path(raw).expanduser()
        explicit_absolute = declared.is_absolute()
        lexical = declared if explicit_absolute else root / declared
        path = lexical.resolve()
        if path.is_relative_to(root):
            relative = path.relative_to(root)
            if any(part in {".orchid", ".knowledge"} for part in relative.parts):
                raise ValueError(f"skill path {raw!r} is inside a reserved directory")
        elif not explicit_absolute:
            raise ValueError(f"relative skill path {raw!r} escapes repository {root}")
        discovered: list[Path] = []
        if path.is_file():
            discovered.append(path)
        elif path.is_dir():
            discovered.extend(path.glob("SKILL.md"))
            discovered.extend(path.glob("*/SKILL.md"))
        candidates.update(discovered)
        if not explicit_absolute:
            relative_candidates.update(discovered)
    for candidate in relative_candidates:
        resolved = candidate.resolve()
        if not resolved.is_relative_to(root):
            raise ValueError(f"skill path {candidate} resolves outside repository {root}")
        relative = resolved.relative_to(root)
        if any(part in {".orchid", ".knowledge"} for part in relative.parts):
            raise ValueError(f"skill path {candidate} resolves inside a reserved directory")
    return tuple(sorted(candidates, key=lambda item: item.as_posix()))


def _validate_cap(max_body_bytes: int) -> None:
    if isinstance(max_body_bytes, bool) or not isinstance(max_body_bytes, int) or max_body_bytes < 1:
        raise ValueError("max_body_bytes must be a positive integer")
