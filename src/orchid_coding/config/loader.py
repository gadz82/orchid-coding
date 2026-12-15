"""Load, merge, validate and resolve the optional ``coding:`` configuration.

Precedence is nearest-first: the repository file overrides the user file.
Relative path fields are resolved against the file that declared them *before*
the layers merge, so a user-layer path never inherits the repository directory.

Quota is validated against the resolved agents: every role agent's primary
model and optional fallback model must be a key in the model-id-keyed
``quota.models`` matrix.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from orchid_ai.config.errors import OrchidConfigError
from orchid_ai.config.loader import interpolate_env
from orchid_ai.config.schema import OrchidLLMConfig
from pydantic import ValidationError

from .globs import compile_pattern, has_glob_magic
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

_ROLE_NAMES = ("planner", "implementer", "verifier", "reviewer")
_FRAMEWORK_DEFAULT_MODEL = OrchidLLMConfig().model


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
    applied: bool = False
    detail: str = ""


@dataclass(frozen=True)
class LoadedCodingConfig:
    """The effective configuration and the layers that produced it."""

    config: CodingConfig
    source_path: Path | None
    layers: tuple[ConfigLayer, ...]
    warnings: tuple[str, ...] = ()
    merged_document: Mapping[str, Any] = field(default_factory=dict)

    def resolution_lines(self) -> tuple[str, ...]:
        lines = ["coding configuration"]
        lines.append(f"  effective: {self.source_path}" if self.source_path else "  effective: (none)")
        for layer in self.layers:
            if layer.name == "defaults":
                state = "applied for omitted keys" if layer.applied else "not used"
                lines.append(f"  defaults: built-in defaults ({state})")
                continue
            if layer.applied:
                state = "applied"
            elif layer.present:
                state = "present without coding block"
            else:
                state = "absent"
            lines.append(f"  {layer.name}: {layer.path} ({state})")
        lines.append("  effective values:")
        lines.append(f"    workspace.repository: {self.config.workspace.repository}")
        lines.append(f"    workspace.worktree_root: {self.config.workspace.worktree_root}")
        lines.append(f"    store.path: {self.config.store.path}")
        lines.append(f"    sandbox.network: {self.config.sandbox.network}")
        lines.append(f"    target.include: {list(self.config.target.include)!r}")
        limits = ", ".join(f"{name}={value}" for name, value in self.config.limits.model_dump().items())
        lines.append(f"    limits: {limits}")
        lines.append(f"    quota.windows: {', '.join(self.config.quota.windows)}")
        quota_models = (
            ", ".join(f"{name} ({config.role})" for name, config in sorted(self.config.quota.models.items())) or "none"
        )
        lines.append(f"    quota.models: {quota_models}")
        host_tools = (
            ", ".join(f"{tool.name} (sha256 pinned: {tool.executable_sha256[:12]})" for tool in self.config.host_tools)
            or "none"
        )
        lines.append(f"    host_tools: {host_tools}")
        compat = self.config.compat
        for name in CompatConfig.model_fields:
            value = getattr(compat, name)
            stage = "active" if name in CompatConfig.ACTIVE_FIELDS else "inert"
            lines.append(f"    compat.{name}: {value!r} ({compat.v1_marker}, {stage})")
        if self.warnings:
            lines.append("  warnings:")
            for warning in self.warnings:
                lines.append(f"    {warning}")
        return tuple(lines)

    def render_resolution(self) -> str:
        return "\n".join(self.resolution_lines())


def load_coding_config(
    path: str | Path | None = None,
    *,
    repository: str | Path | None = None,
    home: str | Path | None = None,
    agent_names: Iterable[str] | None = None,
    validate_targets: bool = True,
) -> LoadedCodingConfig:
    """Load the coding configuration from an explicit file or the nearest layer.

    ``repository`` is both the discovery start when ``path`` is absent and an
    override of ``workspace.repository`` in every case. ``agent_names``
    overrides the ``agents:`` keys for role validation; when it is ``None`` the
    effective ``agents:`` section is authoritative and must contain every role
    agent. ``validate_targets`` is an explicit test seam: production callers
    leave it ``True`` so literal include paths and glob syntax are checked.
    Target semantics and role/quota checks are skipped when ``coding.enabled``
    is false; structural Pydantic validation still runs.
    """

    home_path = _absolute(Path(home) if home is not None else Path.home(), base=Path.cwd())
    search_root = _absolute(Path(repository) if repository is not None else Path.cwd(), base=Path.cwd())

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

    merged_document: dict[str, Any] = {}
    for _, document in reversed(documents):
        merged_document = _deep_merge(merged_document, document)

    if "decisions" in merged_document:
        raise CodingConfigError(
            "a top-level 'decisions:' block is a v1 contract and is not supported in v0; "
            "remove it from the coding configuration"
        )

    coding_blocks: list[dict[str, Any]] = []
    source_path: Path | None = None
    for document_path, document in documents:
        if "coding" not in document:
            continue
        coding = document["coding"]
        if not isinstance(coding, Mapping):
            raise CodingConfigError(f"the 'coding:' block in {document_path} must be a mapping of configuration keys")
        if source_path is None:
            source_path = document_path
        coding_blocks.append(_resolve_layer_paths(coding, base_dir=document_path.parent, home=home_path))
    if source_path is None:
        searched = ", ".join(str(document_path) for document_path, _ in documents)
        raise CodingConfigError(f"no 'coding:' block found in {searched}")

    merged_coding: dict[str, Any] = {}
    for block in reversed(coding_blocks):
        merged_coding = _deep_merge(merged_coding, block)

    try:
        merged_document = _interpolate_non_coding_document(merged_document)
    except OrchidConfigError as exc:
        raise CodingConfigError(f"invalid environment reference in the configuration: {exc}") from exc

    try:
        config = CodingConfig.model_validate(merged_coding)
    except ValidationError as exc:
        raise CodingConfigError(f"invalid coding configuration: {_format_validation_error(exc)}") from exc

    if config.enabled:
        if agent_names is not None:
            resolved_agent_names = {str(name) for name in agent_names}
        else:
            resolved_agent_names = _agent_names(merged_document.get("agents"))
        _require_role_agents(config, resolved_agent_names)

        if "quota" in merged_coding:
            _require_quota_models(config, merged_document)

    config = _resolve_effective_paths(config, base_dir=source_path.parent, home=home_path)
    if repository is not None:
        config = config.model_copy(
            update={"workspace": config.workspace.model_copy(update={"repository": search_root})}
        )

    if config.enabled and validate_targets:
        warnings = _validate_target_includes(config.target.include, config.workspace.repository)
    else:
        warnings = []

    coding_paths = {
        document_path for document_path, document in documents if isinstance(document.get("coding"), Mapping)
    }
    resolved_layers = [
        ConfigLayer(
            "defaults",
            None,
            False,
            applied=True,
            detail="applied for omitted keys",
        )
        if layer.name == "defaults"
        else ConfigLayer(
            layer.name,
            layer.path,
            layer.present,
            has_coding=layer.path in coding_paths,
            applied=layer.present and layer.path in coding_paths,
        )
        for layer in layers
    ]
    return LoadedCodingConfig(
        config=config,
        source_path=source_path,
        layers=tuple(resolved_layers),
        warnings=tuple(warnings),
        merged_document=dict(merged_document),
    )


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


def _require_role_agents(config: CodingConfig, agent_names: Iterable[str]) -> None:
    if config.roles is None:
        return
    names = {str(name) for name in agent_names}
    known = ", ".join(sorted(names)) or "none"
    for role in _ROLE_NAMES:
        role_config = getattr(config.roles, role)
        if role_config is None:
            continue
        agent = role_config.agent
        if agent not in names:
            raise CodingConfigError(
                f"coding.roles.{role}.agent {agent!r} is not defined in the agents: section; known agents: {known}"
            )


def _require_quota_models(config: CodingConfig, merged_document: Mapping[str, Any]) -> None:
    if config.roles is None:
        return
    agents = merged_document.get("agents")
    if not isinstance(agents, Mapping):
        raise CodingConfigError(
            "coding.quota.models requires an agents: section to resolve every role agent's llm.model and fallback_model"
        )
    defaults = merged_document.get("defaults")
    for role in _ROLE_NAMES:
        role_config = getattr(config.roles, role)
        if role_config is None:
            continue
        agent_name = role_config.agent
        entry = agents.get(agent_name)
        model, fallback = _resolved_agent_models(entry if isinstance(entry, Mapping) else {}, defaults)
        if model not in config.quota.models:
            raise CodingConfigError(
                f"coding.quota.models is missing model {model!r} used by coding.roles.{role}.agent {agent_name!r}"
            )
        if fallback is not None and fallback not in config.quota.models:
            raise CodingConfigError(
                f"coding.quota.models is missing fallback_model {fallback!r} used by "
                f"coding.roles.{role}.agent {agent_name!r}"
            )


def _resolved_agent_models(agent: Mapping[str, Any], defaults: Any) -> tuple[str, str | None]:
    llm = agent.get("llm")
    if isinstance(llm, Mapping):
        return _model_name(llm.get("model")) or _FRAMEWORK_DEFAULT_MODEL, _model_name(llm.get("fallback_model"))
    default_llm = defaults.get("llm") if isinstance(defaults, Mapping) else None
    if isinstance(default_llm, Mapping):
        return (
            _model_name(default_llm.get("model")) or _FRAMEWORK_DEFAULT_MODEL,
            _model_name(default_llm.get("fallback_model")),
        )
    return _FRAMEWORK_DEFAULT_MODEL, None


def _model_name(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value
    return None


def _resolve_layer_paths(coding: Mapping[str, Any], *, base_dir: Path, home: Path) -> dict[str, Any]:
    resolved = dict(coding)
    workspace = resolved.get("workspace")
    if isinstance(workspace, Mapping):
        workspace = dict(workspace)
        for key in ("repository", "worktree_root"):
            value = workspace.get(key)
            if isinstance(value, (str, Path)):
                workspace[key] = str(_resolve_path(Path(value), base_dir=base_dir, home=home))
        resolved["workspace"] = workspace
    store = resolved.get("store")
    if isinstance(store, Mapping):
        store = dict(store)
        value = store.get("path")
        if isinstance(value, (str, Path)):
            store["path"] = str(_resolve_path(Path(value), base_dir=base_dir, home=home))
        resolved["store"] = store
    return resolved


def _resolve_effective_paths(config: CodingConfig, *, base_dir: Path, home: Path) -> CodingConfig:
    workspace = config.workspace.model_copy(
        update={
            "repository": _resolve_path(config.workspace.repository, base_dir=base_dir, home=home),
            "worktree_root": _resolve_path(config.workspace.worktree_root, base_dir=base_dir, home=home),
        }
    )
    store = config.store.model_copy(update={"path": _resolve_path(config.store.path, base_dir=base_dir, home=home)})
    return config.model_copy(update={"workspace": workspace, "store": store})


def _validate_target_includes(patterns: list[str], repository: Path) -> list[str]:
    warnings: list[str] = []
    if not repository.is_dir():
        return warnings
    for pattern in patterns:
        matcher = compile_pattern(pattern)
        if not has_glob_magic(pattern):
            if not (repository / pattern).is_file():
                raise CodingConfigError(
                    f"target.include entry {pattern!r} is not a regular file under {repository}; "
                    "directories are not expanded"
                )
            continue
        if not _any_file_matches(repository, matcher):
            warnings.append(f"target.include entry {pattern!r} currently matches no file under {repository}")
    return warnings


def _any_file_matches(repository: Path, matcher: Any) -> bool:
    try:
        for candidate in repository.rglob("*"):
            if candidate.is_file() and matcher.match(candidate.relative_to(repository).as_posix()):
                return True
    except OSError:
        return False
    return False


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


def _interpolate_non_coding_document(document: Mapping[str, Any]) -> dict[str, Any]:
    """Resolve env placeholders outside ``coding``; host tools own their syntax."""

    def walk(value: Any) -> Any:
        if isinstance(value, str):
            return interpolate_env(value)
        if isinstance(value, Mapping):
            return {key: walk(item) for key, item in value.items()}
        if isinstance(value, list):
            return [walk(item) for item in value]
        return value

    return {key: (value if key == "coding" else walk(value)) for key, value in document.items()}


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
