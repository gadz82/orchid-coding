"""Load, merge, validate and resolve the optional ``coding:`` configuration.

Precedence is nearest-first: the repository file overrides the user file. Every
relative path resolves against the highest-precedence configuration file, so a
run started from a repository does not depend on the caller's working directory.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from .schema import CodingConfig, CompatConfig

__all__ = [
    "REPOSITORY_CONFIG_NAMES",
    "USER_CONFIG_NAMES",
    "CodingConfigError",
    "ConfigLayer",
    "LoadedCodingConfig",
    "load_coding_config",
]

REPOSITORY_CONFIG_NAMES: tuple[str, ...] = (".orchid-coding.yaml", ".orchid-coding.yml")
USER_CONFIG_NAMES: tuple[Path, ...] = (
    Path(".orchid/coding/agents.yaml"),
    Path(".orchid/coding/agents.yml"),
)

_ROLE_NAMES = ("planner", "implementer", "verifier")


class CodingConfigError(ValueError):
    """A configuration failure carrying the stable ``config_invalid`` code."""

    code = "config_invalid"

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code


@dataclass(frozen=True)
class ConfigLayer:
    """One source in the resolution chain."""

    name: str
    path: Path | None
    present: bool
    has_coding: bool = False

    @property
    def applied(self) -> bool:
        return self.present and self.has_coding


@dataclass(frozen=True)
class LoadedCodingConfig:
    """The effective configuration and the layers that produced it."""

    config: CodingConfig
    source_path: Path | None
    layers: tuple[ConfigLayer, ...]

    def resolution_lines(self) -> tuple[str, ...]:
        lines = ["coding configuration"]
        lines.append(f"  effective: {self.source_path}" if self.source_path else "  effective: (none)")
        for layer in self.layers:
            if layer.name == "defaults":
                state = "applied" if layer.applied else "not used"
                lines.append(f"  defaults: built-in defaults ({state})")
                continue
            if layer.applied:
                state = "applied"
            elif layer.present:
                state = "present without coding block"
            else:
                state = "absent"
            lines.append(f"  {layer.name}: {layer.path} ({state})")
        compat_keys = ", ".join(CompatConfig.model_fields)
        lines.append(f"  compat: {compat_keys} ({self.config.compat.v1_marker}, inert)")
        return tuple(lines)

    def render_resolution(self) -> str:
        return "\n".join(self.resolution_lines())


def load_coding_config(
    path: str | Path | None = None,
    *,
    repository: str | Path | None = None,
    home: str | Path | None = None,
    agent_names: Collection[str] | None = None,
) -> LoadedCodingConfig:
    """Load the coding configuration from an explicit file or the nearest layer.

    ``repository`` is both the discovery start when ``path`` is absent and the
    workspace override when the caller needs a different target than the file.
    ``agent_names`` overrides the ``agents:`` keys used to validate role agents.
    """

    home_path = _absolute(Path(home) if home is not None else Path.home(), base=Path.cwd())
    search_root = _absolute(Path(repository) if repository is not None else Path.cwd(), base=Path.cwd())

    documents: list[tuple[Path, dict[str, Any]]]
    if path is not None:
        config_path = _absolute(Path(path), base=Path.cwd())
        if not config_path.is_file():
            raise CodingConfigError(f"configuration file not found: {config_path}")
        documents = [(config_path, _read_yaml(config_path))]
        layers = [
            ConfigLayer("file", config_path, True, has_coding=_has_coding(documents[0][1])),
            ConfigLayer("defaults", None, False),
        ]
    else:
        layers = _discover_layers(search_root, home_path)
        documents = [(layer.path, _read_yaml(layer.path)) for layer in layers if layer.path and layer.present]
        if not documents:
            raise CodingConfigError(
                "no coding configuration found; create "
                f"{search_root / REPOSITORY_CONFIG_NAMES[0]} or "
                f"{home_path / USER_CONFIG_NAMES[0]}"
            )

    documents_by_path = {document_path: document for document_path, document in documents}
    layers = [
        ConfigLayer(
            layer.name,
            layer.path,
            layer.present,
            has_coding=_has_coding(documents_by_path[layer.path]) if layer.path in documents_by_path else False,
        )
        for layer in layers
    ]

    merged: dict[str, Any] = {}
    for _, document in reversed(documents):
        merged = _deep_merge(merged, document)

    coding_block = merged.get("coding")
    if coding_block is None:
        searched = ", ".join(str(document_path) for document_path, _ in documents)
        raise CodingConfigError(f"no 'coding:' block found in {searched}")
    if not isinstance(coding_block, Mapping):
        raise CodingConfigError("the 'coding:' block must be a mapping of configuration keys")

    try:
        config = CodingConfig.model_validate(dict(coding_block))
    except ValidationError as exc:
        raise CodingConfigError(f"invalid coding configuration: {_format_validation_error(exc)}") from exc

    resolved_agent_names = (
        {str(name) for name in agent_names} if agent_names is not None else _agent_names(merged.get("agents"))
    )
    if resolved_agent_names:
        _require_role_agents(config, resolved_agent_names)

    source_path = documents[0][0]
    config = _resolve_paths(
        config,
        base_dir=source_path.parent,
        home=home_path,
        repository_override=search_root if path is None and repository is not None else None,
    )
    return LoadedCodingConfig(config=config, source_path=source_path, layers=tuple(layers))


def _discover_layers(search_root: Path, home: Path) -> list[ConfigLayer]:
    layers: list[ConfigLayer] = []
    for name in REPOSITORY_CONFIG_NAMES:
        candidate = (search_root / name).resolve()
        layers.append(ConfigLayer("repository", candidate, candidate.is_file()))
    for relative in USER_CONFIG_NAMES:
        candidate = (home / relative).resolve()
        layers.append(ConfigLayer("user", candidate, candidate.is_file()))
    layers.append(ConfigLayer("defaults", None, False))
    return layers


def _agent_names(section: Any) -> set[str]:
    if section is None:
        return set()
    if isinstance(section, Mapping):
        return {str(name) for name in section}
    if isinstance(section, list):
        names: set[str] = set()
        for entry in section:
            if isinstance(entry, Mapping) and entry.get("name"):
                names.add(str(entry["name"]))
        return names
    return set()


def _require_role_agents(config: CodingConfig, agent_names: Collection[str]) -> None:
    if config.roles is None:
        return
    known = ", ".join(sorted(agent_names)) or "none"
    for role in _ROLE_NAMES:
        agent = getattr(config.roles, role).agent
        if agent not in agent_names:
            raise CodingConfigError(
                f"coding.roles.{role}.agent {agent!r} is not defined in the agents: section; known agents: {known}"
            )


def _resolve_paths(
    config: CodingConfig,
    *,
    base_dir: Path,
    home: Path,
    repository_override: Path | None,
) -> CodingConfig:
    repository = repository_override if repository_override is not None else config.workspace.repository
    workspace = config.workspace.model_copy(
        update={
            "repository": _resolve_path(repository, base_dir=base_dir, home=home),
            "worktree_root": _resolve_path(config.workspace.worktree_root, base_dir=base_dir, home=home),
        }
    )
    store = config.store.model_copy(update={"path": _resolve_path(config.store.path, base_dir=base_dir, home=home)})
    return config.model_copy(update={"workspace": workspace, "store": store})


def _resolve_path(path: Path, *, base_dir: Path, home: Path) -> Path:
    expanded = _expand_tilde(Path(path), home)
    if not expanded.is_absolute():
        expanded = base_dir / expanded
    return expanded.resolve()


def _expand_tilde(path: Path, home: Path) -> Path:
    text = str(path)
    if text == "~":
        return home
    if text.startswith(("~/", "~\\")):
        return home / text[2:]
    return path


def _absolute(path: Path, *, base: Path) -> Path:
    expanded = path.expanduser()
    if not expanded.is_absolute():
        expanded = base / expanded
    return expanded.resolve()


def _has_coding(document: Mapping[str, Any]) -> bool:
    return isinstance(document.get("coding"), Mapping)


def _deep_merge(base: Mapping[str, Any], overlay: Mapping[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in overlay.items():
        current = merged.get(key)
        if isinstance(current, Mapping) and isinstance(value, Mapping):
            merged[key] = _deep_merge(current, value)
        else:
            merged[key] = value
    return merged


def _read_yaml(path: Path) -> dict[str, Any]:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise CodingConfigError(f"invalid YAML in {path}: {exc}") from exc
    except OSError as exc:
        raise CodingConfigError(f"cannot read configuration file {path}: {exc}") from exc
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise CodingConfigError(f"configuration root in {path} must be a mapping")
    return dict(raw)


def _format_validation_error(exc: ValidationError) -> str:
    parts: list[str] = []
    for error in exc.errors():
        location = ".".join(str(part) for part in error["loc"])
        message = error["msg"]
        parts.append(f"{location}: {message}" if location else message)
    return "; ".join(parts)
