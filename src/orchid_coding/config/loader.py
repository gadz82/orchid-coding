"""Load, merge, validate and resolve the optional ``coding:`` configuration.

Without an explicit path the repository file overrides the user file and both
override the versioned built-in preset per key; an explicit path is the only
config source merged over the preset. Relative path fields are resolved against
the file that declared them before the layers merge, so a user-layer path never
inherits the repository directory.

Model selection is explicit and fails closed: role model comes from the selected
config layer, then the user layer, then ``ORCHID_CODING_MODEL``; the framework
default model is never chosen implicitly. Missing models are reported as
diagnostics (so the deterministic ask lane can load) and fail closed in run
composition. Quota is validated against the resolved role models and fallbacks.
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from orchid_ai.config.errors import OrchidConfigError
from orchid_ai.config.loader import interpolate_env
from pydantic import ValidationError

from ..decisions.decision_points import register_coding_decision_points
from .globs import compile_pattern, has_glob_magic
from .preset import PRESET_VERSION, preset_document
from .schema import CodingConfig, CompatConfig

__all__ = [
    "PRESET_VERSION",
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
_ENV_MODEL = "ORCHID_CODING_MODEL"

# Coding decision points must exist before framework config validation references them.
register_coding_decision_points()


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
    resolved_models: Mapping[str, str] = field(default_factory=dict)
    missing_models: tuple[str, ...] = ()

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
        models = ", ".join(f"{role}={model}" for role, model in sorted(self.resolved_models.items())) or "none"
        lines.append(f"    models: {models}")
        if self.missing_models:
            missing = ", ".join(self.missing_models)
            lines.append(
                f"    missing models: {missing} (set agents.<role>.llm.model or {_ENV_MODEL} before starting a task)"
            )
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
    env: Mapping[str, str] | None = None,
) -> LoadedCodingConfig:
    """Load the coding configuration from an explicit file or layered sources.

    With an explicit ``path`` that file is the only source and must contain a
    ``coding:`` block; it is merged over the built-in preset. Without a path the
    repository and user layers are merged over the preset (an absent layer is
    fine, including both layers absent for a zero-config run). ``repository``
    is both the discovery start and an override of ``workspace.repository``.
    ``agent_names`` overrides the ``agents:`` keys for role validation.
    ``validate_targets`` is an explicit test seam. Missing role models are
    reported as ``missing_models`` so the deterministic ask lane can still load;
    run composition fails closed with ``model_not_configured``.
    """

    home_path = _absolute(Path(home) if home is not None else Path.home(), base=Path.cwd())
    search_root = _absolute(Path(repository) if repository is not None else Path.cwd(), base=Path.cwd())
    explicit = path is not None

    if explicit:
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

    merged_explicit: dict[str, Any] = {}
    for _, document in reversed(documents):
        merged_explicit = _deep_merge(merged_explicit, document)

    try:
        merged_document: dict[str, Any] = _interpolate_non_coding_document(merged_explicit)
    except OrchidConfigError as exc:
        raise CodingConfigError(f"invalid environment reference in the configuration: {exc}") from exc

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
    if source_path is None and explicit:
        searched = ", ".join(str(document_path) for document_path, _ in documents)
        raise CodingConfigError(f"no 'coding:' block found in {searched}")

    merged_coding: dict[str, Any] = {}
    for block in reversed(coding_blocks):
        merged_coding = _deep_merge(merged_coding, block)
    if merged_coding.get("enabled", True) is not False:
        merged_coding, merged_document = _apply_preset_defaults(merged_coding, merged_document)

    try:
        config = CodingConfig.model_validate(merged_coding)
    except ValidationError as exc:
        raise CodingConfigError(f"invalid coding configuration: {_format_validation_error(exc)}") from exc

    resolved_models: dict[str, str] = {}
    missing_models: tuple[str, ...] = ()
    if config.enabled:
        if agent_names is not None:
            resolved_agent_names = {str(name) for name in agent_names}
        else:
            resolved_agent_names = _agent_names(merged_document.get("agents"))
        _require_role_agents(config, resolved_agent_names)
        resolved_models, missing_models = _resolve_role_models(
            config,
            merged_document,
            layer_documents=documents,
            env=env,
        )
        if "quota" in merged_coding:
            _require_quota_models(config, merged_document, resolved_models)

    if config.enabled and config.council is not None and config.council.enabled:
        _validate_enabled_council(
            config,
            merged_document,
            layer_documents=documents,
            env=env,
            quota_configured="quota" in merged_coding,
        )

    if "decisions" in merged_document or "decision_models" in merged_document:
        _validate_decisions_block(merged_document)

    if config.enabled:
        _validate_enabled_review(
            config,
            merged_document,
            layer_documents=documents,
            env=env,
            quota_configured="quota" in merged_coding,
        )

    base_dir = source_path.parent if source_path is not None else search_root
    config = _resolve_effective_paths(config, base_dir=base_dir, home=home_path)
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
        resolved_models=dict(resolved_models),
        missing_models=missing_models,
    )


def _validate_enabled_council(
    config: CodingConfig,
    merged_document: dict[str, Any],
    *,
    layer_documents: Iterable[tuple[Path, Mapping[str, Any]]],
    env: Mapping[str, str] | None,
    quota_configured: bool,
) -> None:
    """Resolve council agents, synthesize the judge provider and validate pipeline/roles."""

    from orchid_ai.config import OrchidAgentsConfig

    from ..council.agents import CouncilError, resolve_council_roles
    from ..council.pipeline import COUNCIL_JUDGE_DECISION_MODEL, compile_council_pipeline

    council = config.council
    if council is None:
        return
    environments = os.environ if env is None else env
    layers = tuple(layer_documents)
    env_model = _model_name(environments.get(_ENV_MODEL))
    agents_section = merged_document.get("agents")
    if not isinstance(agents_section, Mapping):
        raise CodingConfigError(
            "coding.council requires an agents: section declaring every proposer and judge agent",
            code="config_invalid",
        )
    names = list(dict.fromkeys([*council.proposers, council.judge]))
    resolved_models: dict[str, str] = {}
    defaults = merged_document.get("defaults")
    for agent_name in names:
        if agent_name not in agents_section:
            raise CodingConfigError(
                f"coding.council references unknown agent {agent_name!r} in agents:",
                code="config_invalid",
            )
        entry = agents_section.get(agent_name)
        if not isinstance(entry, Mapping):
            raise CodingConfigError(
                f"agents.{agent_name} must be a mapping of agent configuration keys",
                code="config_invalid",
            )
        model, _source = _resolve_model_from_layers(
            agent_name,
            role="council",
            layers=layers,
            label=f"coding.council agent {agent_name!r}",
        )
        if model is None:
            model = env_model
        if model is None:
            raise CodingConfigError(
                f"coding.council agent {agent_name!r} has no explicit model; "
                f"set agents.{agent_name}.llm.model or {_ENV_MODEL}",
                code="model_not_configured",
            )
        resolved_models[agent_name] = model
        _inject_model(merged_document, agent_name, model, defaults=defaults)

    raw_decision_models = merged_document.get("decision_models")
    if raw_decision_models is None:
        decision_models: dict[str, Any] = {}
    elif isinstance(raw_decision_models, Mapping):
        decision_models = dict(raw_decision_models)
    else:
        raise CodingConfigError("decision_models must be a mapping", code="config_invalid")
    if COUNCIL_JUDGE_DECISION_MODEL not in decision_models:
        decision_models[COUNCIL_JUDGE_DECISION_MODEL] = {
            "protocol": "llm",
            "model": resolved_models[council.judge],
        }
    merged_document["decision_models"] = decision_models

    try:
        agents_config = OrchidAgentsConfig.model_validate(dict(merged_document))
    except ValidationError as exc:
        raise CodingConfigError(f"invalid council configuration: {_format_validation_error(exc)}") from exc
    except OrchidConfigError as exc:
        raise CodingConfigError(f"invalid council configuration: {exc}") from exc

    quota_models = config.quota.models if quota_configured else None
    try:
        roles = resolve_council_roles(council, agents_config.agents, quota_models=quota_models)
    except CouncilError as exc:
        raise CodingConfigError(str(exc), code=exc.code) from exc
    try:
        compile_council_pipeline(merged_document, council, roles, pipelines=agents_config.pipelines)
    except CouncilError as exc:
        raise CodingConfigError(str(exc), code=exc.code) from exc


def _validate_enabled_review(
    config: CodingConfig,
    merged_document: dict[str, Any],
    *,
    layer_documents: Iterable[tuple[Path, Mapping[str, Any]]],
    env: Mapping[str, str] | None,
    quota_configured: bool,
) -> None:
    """Validate reviewer-pool agents/models/quota/independence and single reviewer council independence."""

    if config.review.pool is None and not (config.council is not None and config.council.enabled):
        return
    from orchid_ai.config import OrchidAgentsConfig

    from ..agents.roles import ReviewerIndependenceError, RoleError, assert_reviewer_independence, resolve_roles
    from ..review.pool import resolve_reviewer_pool

    environments = os.environ if env is None else env
    layers = tuple(layer_documents)
    env_model = _model_name(environments.get(_ENV_MODEL))
    pool = config.review.pool
    if pool is not None:
        agents_section = merged_document.get("agents")
        if not isinstance(agents_section, Mapping):
            raise CodingConfigError(
                "coding.review.pool requires an agents: section declaring every pool reviewer agent",
                code="config_invalid",
            )
        names = list(
            dict.fromkeys(
                [
                    *[tier.primary for tier in (pool.low, pool.medium, pool.high)],
                    *[tier.fallback for tier in (pool.low, pool.medium, pool.high) if tier.fallback is not None],
                ]
            )
        )
        defaults = merged_document.get("defaults")
        for agent_name in names:
            if agent_name not in agents_section:
                raise CodingConfigError(
                    f"coding.review.pool references unknown agent {agent_name!r} in agents:",
                    code="config_invalid",
                )
            entry = agents_section.get(agent_name)
            if not isinstance(entry, Mapping):
                raise CodingConfigError(
                    f"agents.{agent_name} must be a mapping of agent configuration keys",
                    code="config_invalid",
                )
            prompt = entry.get("prompt")
            if not isinstance(prompt, str) or not prompt.strip():
                raise CodingConfigError(
                    f"coding.review.pool agent {agent_name!r} has no prompt",
                    code="config_invalid",
                )
            model, _source = _resolve_model_from_layers(
                agent_name,
                role="reviewer",
                layers=layers,
                label=f"coding.review.pool agent {agent_name!r}",
            )
            if model is None:
                model = env_model
            if model is None:
                raise CodingConfigError(
                    f"coding.review.pool agent {agent_name!r} has no explicit model; "
                    f"set agents.{agent_name}.llm.model or {_ENV_MODEL}",
                    code="model_not_configured",
                )
            _inject_model(merged_document, agent_name, model, defaults=defaults)
    try:
        agents_config = OrchidAgentsConfig.model_validate(dict(merged_document))
    except ValidationError as exc:
        raise CodingConfigError(
            f"invalid review configuration: {_format_validation_error(exc)}",
            code="config_invalid",
        ) from exc
    except OrchidConfigError as exc:
        raise CodingConfigError(f"invalid review configuration: {exc}", code="config_invalid") from exc
    try:
        roles = resolve_roles(config, agents_config.agents)
    except RoleError as exc:
        raise CodingConfigError(str(exc), code=exc.code) from exc
    council_roles = None
    if config.council is not None and config.council.enabled:
        from ..council.agents import CouncilError, resolve_council_roles

        quota_models = config.quota.models if quota_configured and config.quota.models else None
        try:
            council_roles = resolve_council_roles(config.council, agents_config.agents, quota_models=quota_models)
        except CouncilError as exc:
            raise CodingConfigError(str(exc), code=exc.code) from exc
    if pool is None:
        if roles.reviewer is not None and council_roles is not None:
            try:
                assert_reviewer_independence(roles.reviewer, roles.implementer, council_roles=council_roles)
            except ReviewerIndependenceError as exc:
                raise CodingConfigError(str(exc), code=exc.code) from exc
        return
    quota_models = config.quota.models if quota_configured and config.quota.models else None
    try:
        resolve_reviewer_pool(
            config.review,
            agents_config.agents,
            quota_models=quota_models,
            implementer=roles.implementer,
            council_roles=council_roles,
        )
    except ReviewerIndependenceError as exc:
        raise CodingConfigError(str(exc), code=exc.code) from exc
    except RoleError as exc:
        raise CodingConfigError(str(exc), code="config_invalid") from exc


def _validate_decisions_block(document: Mapping[str, Any]) -> None:
    """Validate top-level ``decisions``/``decision_models`` through the framework schema."""

    from orchid_ai.config import OrchidAgentsConfig

    try:
        OrchidAgentsConfig.model_validate(dict(document))
    except ValidationError as exc:
        raise CodingConfigError(f"invalid decisions configuration: {_format_validation_error(exc)}") from exc
    except OrchidConfigError as exc:
        raise CodingConfigError(f"invalid decisions configuration: {exc}") from exc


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


def _require_quota_models(
    config: CodingConfig,
    merged_document: Mapping[str, Any],
    resolved_models: Mapping[str, str],
) -> None:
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
        model = resolved_models.get(role)
        fallback = _resolved_fallback_model(entry if isinstance(entry, Mapping) else {}, defaults)
        if model is not None and model not in config.quota.models:
            raise CodingConfigError(
                f"coding.quota.models is missing model {model!r} used by coding.roles.{role}.agent {agent_name!r}"
            )
        if fallback is not None and fallback not in config.quota.models:
            raise CodingConfigError(
                f"coding.quota.models is missing fallback_model {fallback!r} used by "
                f"coding.roles.{role}.agent {agent_name!r}"
            )


def _apply_preset_defaults(
    merged_coding: Mapping[str, Any],
    merged_document: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Fill omitted role bindings/prompts from the built-in preset per key."""

    preset = preset_document()
    preset_roles = preset["coding"]["roles"]
    coding = dict(merged_coding)
    existing_roles = coding.get("roles")
    if existing_roles is None:
        coding["roles"] = {role: dict(binding) for role, binding in preset_roles.items()}
    elif isinstance(existing_roles, Mapping):
        coding["roles"] = _deep_merge(preset_roles, dict(existing_roles))
    else:
        return coding, dict(merged_document)

    roles = coding.get("roles")
    needed_preset_agents: list[str] = []
    if isinstance(roles, Mapping):
        for role in _ROLE_NAMES:
            binding = roles.get(role)
            if not isinstance(binding, Mapping):
                continue
            agent = binding.get("agent")
            if isinstance(agent, str) and agent in preset["agents"]:
                needed_preset_agents.append(agent)
    if not needed_preset_agents:
        return coding, dict(merged_document)

    document = dict(merged_document)
    raw_agents = document.get("agents")
    if raw_agents is None:
        agents: dict[str, Any] = {}
    elif isinstance(raw_agents, Mapping):
        agents = dict(raw_agents)
    else:
        return coding, document
    for agent_name in dict.fromkeys(needed_preset_agents):
        preset_agent = preset["agents"][agent_name]
        if agent_name in agents:
            existing = agents[agent_name]
            if existing is None:
                raise CodingConfigError(f"agents.{agent_name} must be a mapping of agent configuration keys")
            if isinstance(existing, Mapping):
                agents[agent_name] = _deep_merge(preset_agent, dict(existing))
            else:
                raise CodingConfigError(
                    f"agents.{agent_name} must be a mapping of agent configuration keys, got {type(existing).__name__}"
                )
        else:
            agents[agent_name] = dict(preset_agent)
    document["agents"] = agents
    return coding, document


def _resolve_role_models(
    config: CodingConfig,
    merged_document: dict[str, Any],
    *,
    layer_documents: Iterable[tuple[Path, Mapping[str, Any]]] = (),
    env: Mapping[str, str] | None = None,
) -> tuple[dict[str, str], tuple[str, ...]]:
    """Resolve explicit models per role; env is last resort, never implicit.

    Layer precedence is explicit file > repository > user > ``ORCHID_CODING_MODEL``
    > missing; within a layer the agent model wins over ``defaults.llm.model``.
    """

    environment = os.environ if env is None else env
    layers = tuple(layer_documents)
    agents = merged_document.get("agents")
    agents_map = agents if isinstance(agents, Mapping) else {}
    merged_defaults = merged_document.get("defaults")
    env_model = _model_name(environment.get(_ENV_MODEL))
    resolved: dict[str, str] = {}
    missing: list[str] = []
    if config.roles is None:
        return resolved, ()
    for role in _ROLE_NAMES:
        role_config = getattr(config.roles, role)
        if role_config is None:
            continue
        agent_name = role_config.agent
        if agent_name in agents_map and agents_map.get(agent_name) is None:
            raise CodingConfigError(f"agents.{agent_name} must be a mapping of agent configuration keys")
        merged_entry = agents_map.get(agent_name)
        if merged_entry is not None and not isinstance(merged_entry, Mapping):
            raise CodingConfigError(f"agents.{agent_name} must be a mapping of agent configuration keys")
        if isinstance(merged_entry, Mapping) and "llm" in merged_entry:
            merged_llm = merged_entry.get("llm")
            if merged_llm is not None and not isinstance(merged_llm, Mapping):
                raise CodingConfigError(
                    f"agents.{agent_name}.llm must be a mapping of LLM configuration keys, "
                    f"got {type(merged_llm).__name__}"
                )
        model, _source = _resolve_model_from_layers(agent_name, role=role, layers=layers)
        if model is None:
            model = env_model
        if model is None:
            missing.append(role)
            continue
        resolved[role] = model
        if isinstance(merged_entry, Mapping):
            _inject_model(merged_document, agent_name, model, defaults=merged_defaults)
    return resolved, tuple(missing)


def _resolve_model_from_layers(
    agent_name: str,
    *,
    role: str,
    layers: Iterable[tuple[Path, Mapping[str, Any]]],
    label: str | None = None,
) -> tuple[str | None, str | None]:
    owner = label or f"coding.roles.{role}.agent {agent_name!r}"
    for _, document in layers:
        agents = document.get("agents")
        entry = agents.get(agent_name) if isinstance(agents, Mapping) else None
        model, source = _model_from_layer(
            entry,
            document.get("defaults"),
            role=role,
            agent_name=agent_name,
            owner=owner,
        )
        if model is not None:
            return model, source
    return None, None


def _model_from_layer(
    entry: Any,
    defaults: Any,
    *,
    role: str,
    agent_name: str,
    owner: str,
) -> tuple[str | None, str | None]:
    if entry is not None and not isinstance(entry, Mapping):
        raise CodingConfigError(f"agents.{agent_name} must be a mapping of agent configuration keys")
    if isinstance(entry, Mapping) and "llm" in entry:
        llm = entry.get("llm")
        if llm is not None and not isinstance(llm, Mapping):
            raise CodingConfigError(
                f"agents.{agent_name}.llm must be a mapping of LLM configuration keys, got {type(llm).__name__}"
            )
        if isinstance(llm, Mapping) and "model" in llm:
            value = _interpolate_model_value(llm.get("model"), owner=owner, location="llm.model")
            return (
                _validated_model(value, owner=owner, location="llm.model"),
                "agent",
            )
    if isinstance(defaults, Mapping) and "llm" in defaults:
        default_llm = defaults.get("llm")
        if default_llm is not None and not isinstance(default_llm, Mapping):
            raise CodingConfigError(f"agents.{agent_name}: defaults.llm must be a mapping of LLM configuration keys")
        if isinstance(default_llm, Mapping) and "model" in default_llm:
            value = _interpolate_model_value(default_llm.get("model"), owner=owner, location="defaults.llm.model")
            return (
                _validated_model(value, owner=owner, location="defaults.llm.model"),
                "defaults",
            )
    return None, None


def _interpolate_model_value(value: Any, *, owner: str, location: str) -> Any:
    if not isinstance(value, str):
        return value
    try:
        return interpolate_env(value)
    except OrchidConfigError as exc:
        raise CodingConfigError(f"invalid environment reference in {owner} {location}: {exc}") from exc


def _validated_model(value: Any, *, owner: str, location: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CodingConfigError(
            f"{owner} has an invalid model in {location}; "
            "set a non-empty model id or remove it and set ORCHID_CODING_MODEL"
        )
    return value.strip()


def _inject_model(
    merged_document: dict[str, Any],
    agent_name: str,
    model: str,
    *,
    defaults: Any,
) -> None:
    """Make the resolved model explicit in the merged agent document.

    The framework parser falls back to the hosted default when an agent block
    has no llm or a higher layer nulled it; writing the resolved model back
    keeps the effective role model identical to resolution.
    """

    agents = merged_document.get("agents")
    if not isinstance(agents, Mapping):
        return
    agents_copy = dict(agents)
    entry = agents_copy.get(agent_name)
    if not isinstance(entry, Mapping):
        return
    entry_copy = dict(entry)
    llm = entry_copy.get("llm")
    if llm is not None and not isinstance(llm, Mapping):
        raise CodingConfigError(
            f"agents.{agent_name}.llm must be a mapping of LLM configuration keys, got {type(llm).__name__}"
        )
    if isinstance(llm, Mapping):
        existing_model = llm.get("model")
        if isinstance(existing_model, str) and existing_model.strip() == model:
            return
    default_llm = defaults.get("llm") if isinstance(defaults, Mapping) else None
    base = dict(default_llm) if isinstance(default_llm, Mapping) else {}
    base.update(dict(llm) if isinstance(llm, Mapping) else {})
    base["model"] = model
    entry_copy["llm"] = base
    agents_copy[agent_name] = entry_copy
    merged_document["agents"] = agents_copy


def _resolved_fallback_model(agent: Mapping[str, Any], defaults: Any) -> str | None:
    llm = agent.get("llm")
    if isinstance(llm, Mapping):
        return _model_name(llm.get("fallback_model"))
    default_llm = defaults.get("llm") if isinstance(defaults, Mapping) else None
    if isinstance(default_llm, Mapping):
        return _model_name(default_llm.get("fallback_model"))
    return None


def _model_name(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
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
    report = resolved.get("report")
    if isinstance(report, Mapping):
        report = dict(report)
        integrity = report.get("integrity")
        if isinstance(integrity, Mapping):
            integrity = dict(integrity)
            value = integrity.get("key_file")
            if isinstance(value, (str, Path)) and str(value).strip():
                integrity["key_file"] = str(_resolve_path(Path(value), base_dir=base_dir, home=home))
            report["integrity"] = integrity
        resolved["report"] = report
    return resolved


def _resolve_effective_paths(config: CodingConfig, *, base_dir: Path, home: Path) -> CodingConfig:
    workspace = config.workspace.model_copy(
        update={
            "repository": _resolve_path(config.workspace.repository, base_dir=base_dir, home=home),
            "worktree_root": _resolve_path(config.workspace.worktree_root, base_dir=base_dir, home=home),
        }
    )
    store = config.store.model_copy(update={"path": _resolve_path(config.store.path, base_dir=base_dir, home=home)})
    report = config.report
    if report.integrity.key_file is not None:
        integrity = report.integrity.model_copy(
            update={"key_file": _resolve_path(report.integrity.key_file, base_dir=base_dir, home=home)}
        )
        report = report.model_copy(update={"integrity": integrity})
    return config.model_copy(update={"workspace": workspace, "store": store, "report": report})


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
