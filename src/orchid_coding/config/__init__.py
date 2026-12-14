"""Strict ``coding:`` configuration schema and loader."""

from __future__ import annotations

from .globs import GlobPatternError, compile_pattern, has_glob_magic, matches
from .loader import (
    CodingConfigError,
    ConfigLayer,
    LoadedCodingConfig,
    load_coding_config,
)
from .schema import (
    CodingConfig,
    CompatConfig,
    ContextConfig,
    ContextSharesConfig,
    HostToolConfig,
    InteractiveConfig,
    LimitsConfig,
    QuotaConfig,
    QuotaModelConfig,
    QuotaRole,
    ReviewConfig,
    RoleConfig,
    RolesConfig,
    RuntimeConfig,
    SandboxConfig,
    StoreConfig,
    TargetConfig,
    WorkspaceConfig,
)

__all__ = [
    "CodingConfig",
    "CodingConfigError",
    "CompatConfig",
    "ConfigLayer",
    "ContextConfig",
    "ContextSharesConfig",
    "GlobPatternError",
    "HostToolConfig",
    "InteractiveConfig",
    "LimitsConfig",
    "LoadedCodingConfig",
    "QuotaConfig",
    "QuotaModelConfig",
    "QuotaRole",
    "ReviewConfig",
    "RoleConfig",
    "RolesConfig",
    "RuntimeConfig",
    "SandboxConfig",
    "StoreConfig",
    "TargetConfig",
    "WorkspaceConfig",
    "compile_pattern",
    "has_glob_magic",
    "load_coding_config",
    "matches",
]
