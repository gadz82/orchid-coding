"""Strict Pydantic schema for the optional ``coding:`` configuration block.

Every model forbids unknown keys. The error message names the rejected key and
the accepted shape, so a typo fails before a run starts. ``compat`` keys are
accepted and printed; individual fields become active as their feature ships.
The optional ``memory`` block carries promotion policy; top-level ``decisions``
bindings stay in the framework configuration.

``quota.models`` is keyed by model id, not by role: a model shared by several
roles appears once, and the loader checks every role agent's resolved primary
and fallback model against those keys.
"""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any, ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .globs import GlobPatternError, compile_pattern

__all__ = [
    "CacheConfig",
    "CodingConfig",
    "CompatConfig",
    "ContextConfig",
    "ContextSharesConfig",
    "CouncilConfig",
    "EventsConfig",
    "HostToolConfig",
    "InteractiveConfig",
    "LimitsConfig",
    "McpServerConfig",
    "MemoryConfig",
    "PromotionConfig",
    "PromotionRubricConfig",
    "QuotaConfig",
    "QuotaModelConfig",
    "QuotaRole",
    "RagConfig",
    "ReportConfig",
    "ReportIntegrityConfig",
    "ReviewConfig",
    "ReviewPoolConfig",
    "ReviewRisk",
    "ReviewerTierConfig",
    "RoleConfig",
    "RolesConfig",
    "RuntimeConfig",
    "SandboxConfig",
    "StoreConfig",
    "TargetConfig",
    "WorkspaceConfig",
]

QuotaWindow = Literal["5h", "week", "month"]
QuotaRole = Literal["bulk", "complex", "review", "escalation"]
ReviewRisk = Literal["low", "medium", "high"]
DEFAULT_QUOTA_WINDOWS: tuple[QuotaWindow, ...] = ("5h", "week", "month")

_MEMORY_LIMIT = re.compile(r"^\d+(?:\.\d+)?[bkmgBKMG]$")
_SHA256 = re.compile(r"^[0-9a-fA-F]{64}$")
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class StrictModel(BaseModel):
    """Base model that rejects unknown keys with an actionable message."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    @model_validator(mode="before")
    @classmethod
    def _reject_unknown_keys(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        unknown = [key for key in data if key not in cls.model_fields]
        if unknown:
            accepted = ", ".join(sorted(cls.model_fields, key=str))
            rejected = ", ".join(repr(key) for key in sorted(unknown, key=str))
            raise ValueError(f"unknown key(s) {rejected}; accepted keys: {accepted}")
        return data


def _validate_globs(patterns: list[str], field_name: str) -> list[str]:
    """Reject entries that cannot describe a repository-relative path."""

    for pattern in patterns:
        if not pattern or not pattern.strip():
            raise ValueError(f"{field_name} entries must be non-empty glob patterns")
        if Path(pattern).is_absolute():
            raise ValueError(f"{field_name} entry {pattern!r} must be repository-relative, not absolute")
        if ".." in pattern.replace("\\", "/").split("/"):
            raise ValueError(f"{field_name} entry {pattern!r} must not escape the repository")
        try:
            compile_pattern(pattern)
        except GlobPatternError as exc:
            raise ValueError(f"{field_name} entry {pattern!r} is not a valid glob: {exc}") from exc
    return patterns


class WorkspaceConfig(StrictModel):
    """Where the run reads code and creates its worktree."""

    repository: Path = Path(".")
    base_ref: str = Field(default="main", min_length=1)
    worktree_root: Path = Path("~/.orchid/coding/worktrees")
    keep_worktree: bool = False


class TargetConfig(StrictModel):
    """Glob scope enforced by the applier."""

    include: list[str] = Field(default_factory=lambda: ["**/*"])
    exclude: list[str] = Field(
        default_factory=lambda: [
            "**/.git/**",
            "**/.venv/**",
            "**/__pycache__/**",
            "**/node_modules/**",
            "**/dist/**",
            "**/build/**",
            "**/vendor/**",
            "**/*.pyc",
        ]
    )
    allow_delete: bool = False

    @field_validator("include", "exclude")
    @classmethod
    def _globs_are_repository_relative(cls, value: list[str], info: Any) -> list[str]:
        return _validate_globs(value, f"target.{info.field_name}")


class RoleConfig(StrictModel):
    """A role bound to an agent declared in the ``agents:`` section."""

    agent: str = Field(min_length=1)

    @field_validator("agent")
    @classmethod
    def _agent_is_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("roles.*.agent must name an agent")
        return value


class RolesConfig(StrictModel):
    planner: RoleConfig
    implementer: RoleConfig
    verifier: RoleConfig
    reviewer: RoleConfig | None = None


class PromotionRubricConfig(StrictModel):
    """Weights for the memory-promotion score; they must sum to one."""

    durability: float = Field(default=0.30, ge=0.0, le=1.0)
    generality: float = Field(default=0.25, ge=0.0, le=1.0)
    non_obviousness: float = Field(default=0.20, ge=0.0, le=1.0)
    evidence_strength: float = Field(default=0.15, ge=0.0, le=1.0)
    cost_of_being_wrong: float = Field(default=0.10, ge=0.0, le=1.0)

    @model_validator(mode="after")
    def _weights_sum_to_one(self) -> PromotionRubricConfig:
        total = (
            self.durability + self.generality + self.non_obviousness + self.evidence_strength + self.cost_of_being_wrong
        )
        if abs(total - 1.0) > 1e-6:
            raise ValueError(f"promotion rubric weights must sum to 1.0 (got {total:.6f})")
        return self


class PromotionConfig(StrictModel):
    """Explicit memory-promotion policy; disabled unless the operator opts in."""

    enabled: bool = False
    scope_ceiling: Literal["run", "tenant", "global"] = "tenant"
    auto_approve_confidence: float = Field(default=0.8, ge=0.0, le=1.0)
    dedup_threshold: float = Field(default=0.92, ge=0.0, le=1.0)
    expiry_days: int = Field(default=90, gt=0)
    rubric: PromotionRubricConfig = Field(default_factory=PromotionRubricConfig)


class MemoryConfig(StrictModel):
    """Coding-memory settings; promotion stays off without this block."""

    promotion: PromotionConfig = Field(default_factory=PromotionConfig)


class McpServerConfig(StrictModel):
    """One declared local stdio MCP server usable by a coding run."""

    name: str = Field(min_length=1)
    command: list[str] = Field(min_length=1)
    env: dict[str, str] = Field(default_factory=dict)
    allow_stdio: bool = False

    @field_validator("name")
    @classmethod
    def _name_is_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("mcp_servers[].name must not be blank")
        return value.strip()

    @field_validator("command")
    @classmethod
    def _command_is_declared(cls, value: list[str]) -> list[str]:
        if not value or any(not item or "\x00" in item for item in value):
            raise ValueError("mcp_servers[].command must be a non-empty argv list without NUL bytes")
        return value

    @field_validator("env")
    @classmethod
    def _env_entries_are_plain(cls, value: dict[str, str]) -> dict[str, str]:
        for key, item in value.items():
            if not _ENV_NAME.fullmatch(key) or "\x00" in item:
                raise ValueError(f"mcp_servers[].env contains an invalid entry {key!r}")
        return value


class RagConfig(StrictModel):
    """Opt-in symbol-level code RAG over the existing vector contract."""

    enabled: bool = False
    namespace: str = Field(default="coding-code", min_length=1)
    top_k: int = Field(default=5, ge=1, le=50)

    @field_validator("namespace")
    @classmethod
    def _namespace_is_not_blank(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("coding.rag.namespace must not be blank")
        return stripped


class CouncilConfig(StrictModel):
    """Opt-in council deliberation over the framework pipeline runtime.

    The block is disabled by default; when declared it must name a pipeline,
    at least two unique proposer agents and one judge agent. Budgets and
    concurrency are validated against ``coding.limits`` and the pipeline limits.
    """

    enabled: bool = False
    pipeline: str = Field(min_length=1)
    proposers: list[str] = Field(min_length=2)
    judge: str = Field(min_length=1)
    invocation: Literal["decision", "always", "risky"] = "decision"
    on_failure: Literal["single_implementer", "pause"] = "single_implementer"
    max_concurrency: int = Field(default=2, ge=1)
    timeout_seconds: float = Field(default=180.0, gt=0.0, allow_inf_nan=False)
    max_calls: int = Field(default=6, ge=1)
    max_tokens_per_task: int = Field(default=80_000, ge=1)

    @field_validator("pipeline", "judge")
    @classmethod
    def _name_is_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("council pipeline/judge names must not be blank")
        return value.strip()

    @field_validator("proposers")
    @classmethod
    def _proposers_are_unique_non_blank(cls, value: list[str]) -> list[str]:
        stripped = [item.strip() for item in value]
        if any(not item for item in stripped):
            raise ValueError("council.proposers entries must not be blank")
        duplicates = sorted({name for name in stripped if stripped.count(name) > 1})
        if duplicates:
            raise ValueError(f"council.proposers must be unique; repeated: {', '.join(duplicates)}")
        return stripped


class ReviewerTierConfig(StrictModel):
    """Resolved reviewer agents for one risk tier."""

    primary: str = Field(min_length=1)
    fallback: str | None = None

    @field_validator("primary")
    @classmethod
    def _primary_is_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("reviewer tier primary agent must not be blank")
        return value.strip()

    @field_validator("fallback")
    @classmethod
    def _fallback_is_not_blank(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not value.strip():
            raise ValueError("reviewer tier fallback agent must be omitted or non-blank")
        return value.strip()


class ReviewPoolConfig(StrictModel):
    """Additive risk-tiered reviewer pool; all three risk levels are required."""

    low: ReviewerTierConfig
    medium: ReviewerTierConfig
    high: ReviewerTierConfig


class ReviewConfig(StrictModel):
    """Reviewer cost policy; the reviewer role is optional for v0 configs.

    ``always`` reviews every applied change, ``risky`` reviews diffs touching
    auth/security-like paths or more than 100 diff lines (or uses the risk
    threshold when a pool is configured), and ``sample`` reviews a deterministic
    25% sample keyed by run/task. ``off`` keeps the v0 flow. ``pool`` is an
    additive risk-tiered reviewer pool; it cannot be combined with
    ``coding.roles.reviewer``.
    """

    mode: Literal["off", "always", "risky", "sample"] = "always"
    risky_min_risk: ReviewRisk = "medium"
    pool: ReviewPoolConfig | None = None


class ReportIntegrityConfig(StrictModel):
    """Optional report signing policy; unsigned reports always carry a digest."""

    sign: bool = False
    key_file: Path | None = None
    key_env: str = "ORCHID_CODING_REPORT_SIGNING_KEY"
    key_id: str | None = None

    @field_validator("key_env")
    @classmethod
    def _key_env_is_identifier(cls, value: str) -> str:
        if not isinstance(value, str) or not value.strip() or not _ENV_NAME.fullmatch(value.strip()):
            raise ValueError("report.integrity.key_env must be an environment identifier (A-Za-z0-9_)")
        return value.strip()

    @field_validator("key_id")
    @classmethod
    def _key_id_is_not_blank(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not value.strip():
            raise ValueError("report.integrity.key_id must be omitted or non-blank")
        return value.strip()


class ReportConfig(StrictModel):
    """Report integrity/signing configuration."""

    integrity: ReportIntegrityConfig = Field(default_factory=ReportIntegrityConfig)


class CacheConfig(StrictModel):
    """Bounded symbol-cache retention; incremental refresh uses it when configured."""

    max_entries: int = Field(default=50_000, ge=1)


class LimitsConfig(StrictModel):
    """Per-run and per-task ceilings; every limit is positive."""

    max_tasks: int = Field(default=12, gt=0)
    max_attempts_per_task: int = Field(default=3, gt=0)
    max_edit_rounds_per_task: int = Field(default=8, gt=0)
    max_tool_rounds_per_task: int = Field(default=40, gt=0)
    max_llm_calls_per_task: int = Field(default=48, gt=0)
    deadline_minutes: int = Field(default=90, gt=0)
    max_tokens_per_task: int = Field(default=120_000, gt=0)
    max_diff_lines: int = Field(default=600, gt=0)


def _default_allowlist() -> list[list[str]]:
    return [
        ["pytest"],
        ["python", "-m"],
        ["ruff"],
        ["mypy"],
        ["npm"],
        ["npx"],
        ["node"],
        ["git", "status"],
        ["git", "diff"],
        ["git", "log"],
        ["git", "show"],
    ]


class SandboxConfig(StrictModel):
    """Docker sandbox policy. The allowlist is exec-form prefixes, never shell strings."""

    backend: Literal["docker"] = "docker"
    image: str | None = None
    network: Literal["none", "bridge"] = "none"
    memory: str = "4g"
    cpus: float = Field(default=2.0, gt=0)
    pids_limit: int = Field(default=512, gt=0)
    command_timeout_seconds: int = Field(default=600, gt=0)
    max_output_bytes: int = Field(default=200_000, gt=0)
    allowlist: list[list[str]] = Field(default_factory=_default_allowlist)

    @field_validator("image")
    @classmethod
    def _image_is_not_blank(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("sandbox.image must be omitted or name an image")
        return value

    @field_validator("memory")
    @classmethod
    def _memory_is_a_docker_limit(cls, value: str) -> str:
        if not _MEMORY_LIMIT.match(value):
            raise ValueError("sandbox.memory must look like '512m', '4g' or '1.5g'")
        return value

    @field_validator("allowlist")
    @classmethod
    def _allowlist_is_exec_form(cls, value: list[list[str]]) -> list[list[str]]:
        for index, argv in enumerate(value):
            if not argv:
                raise ValueError(f"sandbox.allowlist[{index}] must be a non-empty argv list")
            if any(not argument or not argument.strip() for argument in argv):
                raise ValueError(f"sandbox.allowlist[{index}] must not contain blank arguments")
        return value


class QuotaModelConfig(StrictModel):
    """One model in the quota matrix, classified by the role it serves.

    The matrix is keyed by model id, so a model shared by several roles
    appears once. Role agents resolve their ``llm.model`` and
    ``llm.fallback_model`` into these keys at load time.
    """

    role: QuotaRole
    limits: dict[str, int] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _limits_are_positive(self) -> QuotaModelConfig:
        if not self.limits:
            raise ValueError("quota.models.*.limits must declare at least one window")
        for window, limit in self.limits.items():
            if limit <= 0:
                raise ValueError(f"quota.models.*.limits.{window} must be positive")
        return self


class QuotaConfig(StrictModel):
    """Token windows shared by every role, with a declared fallback policy.

    ``models`` is keyed by model id, not by role: every role agent's
    resolved primary and fallback model must be a key here.
    """

    windows: list[QuotaWindow] = Field(default_factory=lambda: list(DEFAULT_QUOTA_WINDOWS))
    models: dict[str, QuotaModelConfig] = Field(default_factory=dict)
    on_exhausted: Literal["fallback", "stop"] = "fallback"

    @field_validator("windows")
    @classmethod
    def _windows_are_declared_once(cls, value: list[QuotaWindow]) -> list[QuotaWindow]:
        if not value:
            raise ValueError("quota.windows must list at least one window")
        if len(set(value)) != len(value):
            raise ValueError("quota.windows must not repeat a window")
        return value

    @model_validator(mode="after")
    def _limits_match_windows(self) -> QuotaConfig:
        declared = set(self.windows)
        for model, config in self.models.items():
            if not model.strip():
                raise ValueError("quota.models keys must name a model")
            unknown = sorted(set(config.limits) - declared)
            if unknown:
                raise ValueError(
                    f"quota.models.{model}.limits has unknown window(s) {', '.join(unknown)}; "
                    f"declared windows: {', '.join(self.windows)}"
                )
        return self


class ContextSharesConfig(StrictModel):
    """Fraction of the context budget reserved for each prompt segment."""

    instructions: float = 0.05
    task: float = 0.10
    repo_map: float = 0.15
    symbols: float = 0.45
    attempts: float = 0.15
    tool_output: float = 0.10

    @field_validator("*")
    @classmethod
    def _share_is_a_fraction(cls, value: float) -> float:
        if not 0.0 <= value <= 1.0:
            raise ValueError("context.shares values must be between 0 and 1")
        return value

    @model_validator(mode="after")
    def _shares_sum_to_one(self) -> ContextSharesConfig:
        total = sum(self.model_dump().values())
        if abs(total - 1.0) > 1e-9:
            raise ValueError(f"context.shares must sum to 1.0 (got {total:.3f})")
        return self


class ContextConfig(StrictModel):
    total_tokens: int = Field(default=120_000, gt=0)
    shares: ContextSharesConfig = Field(default_factory=ContextSharesConfig)


class EventsConfig(StrictModel):
    """Bounded durable run-event retention and SSE heartbeat configuration."""

    retention_events: int = Field(default=5000, ge=1, le=100_000)
    heartbeat_seconds: float = Field(default=15.0, gt=0)

    @field_validator("heartbeat_seconds")
    @classmethod
    def _heartbeat_is_finite(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("events.heartbeat_seconds must be a finite positive number")
        return value


class StoreConfig(StrictModel):
    """The coding database is separate from every chat/event database."""

    path: Path = Path("~/.orchid/coding/coding.db")


class RuntimeConfig(StrictModel):
    mode: Literal["sync", "async", "auto"] = "auto"
    sync_threshold_minutes: int = Field(default=10, gt=0)
    heartbeat_seconds: int = Field(default=30, gt=0)
    cancel_poll_seconds: int = Field(default=2, gt=0)


class InteractiveConfig(StrictModel):
    default_mode: Literal["ask", "task"] = "ask"
    confirm_task_start: bool = True
    editor: str = "$EDITOR"
    show_resolution: bool = True

    @field_validator("editor")
    @classmethod
    def _editor_is_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("interactive.editor must name an editor or an environment variable")
        return value


class HostToolConfig(StrictModel):
    """A host command trusted only because the operator declared it."""

    name: str = Field(min_length=1)
    argv_prefix: list[str] = Field(min_length=1)
    executable_sha256: str
    cwd: Literal["repository", "worktree"] = "repository"
    timeout_seconds: int = Field(default=300, gt=0)
    env_allowlist: list[str] = Field(default_factory=list)
    requires_approval: bool = True

    @field_validator("name")
    @classmethod
    def _name_is_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("host_tools[].name must be non-empty")
        return value

    @field_validator("argv_prefix")
    @classmethod
    def _prefix_is_exec_form(cls, value: list[str]) -> list[str]:
        if any(not argument or not argument.strip() for argument in value):
            raise ValueError("host_tools[].argv_prefix must be a non-empty exec-form argv list")
        return value

    @field_validator("executable_sha256")
    @classmethod
    def _hash_is_sha256(cls, value: str) -> str:
        if not _SHA256.match(value):
            raise ValueError("host_tools[].executable_sha256 must be a 64-character SHA-256 hex digest")
        return value.lower()

    @field_validator("env_allowlist")
    @classmethod
    def _env_names_are_explicit(cls, value: list[str]) -> list[str]:
        for name in value:
            if not _ENV_NAME.match(name):
                raise ValueError(f"host_tools[].env_allowlist entry {name!r} is not an environment variable name")
        return value


class CompatConfig(StrictModel):
    """v1 compatibility keys; fields become active as their feature ships."""

    V1_MARKER: ClassVar[str] = "v1"
    ACTIVE_FIELDS: ClassVar[frozenset[str]] = frozenset(
        {
            "read_agents_md",
            "agents_md_max_bytes",
            "read_skill_md",
            "skill_body_max_bytes",
            "skill_paths",
            "allow_skill_workspace_management",
        }
    )

    read_agents_md: bool = False
    read_skill_md: bool = False
    agents_md_max_bytes: int = Field(default=32_768, gt=0)
    skill_body_max_bytes: int = Field(default=65_536, gt=0)
    skill_paths: list[str] = Field(default_factory=list)
    allow_skill_workspace_management: bool = False

    @property
    def v1_marker(self) -> str:
        return self.V1_MARKER

    def describe(self) -> dict[str, Any]:
        payload = self.model_dump()
        payload["v1_marker"] = self.V1_MARKER
        return payload


class CodingConfig(StrictModel):
    """The optional ``coding:`` block.

    ``decisions`` is not a field: the decision-point bindings live in the
    framework-level ``decisions`` block. ``memory`` is optional and keeps the
    coding store's promotion mechanism disabled until explicitly configured.
    """

    enabled: bool = True
    workspace: WorkspaceConfig = Field(default_factory=WorkspaceConfig)
    target: TargetConfig = Field(default_factory=TargetConfig)
    roles: RolesConfig | None = None
    review: ReviewConfig = Field(default_factory=ReviewConfig)
    council: CouncilConfig | None = None
    limits: LimitsConfig = Field(default_factory=LimitsConfig)
    sandbox: SandboxConfig = Field(default_factory=SandboxConfig)
    quota: QuotaConfig = Field(default_factory=QuotaConfig)
    context: ContextConfig = Field(default_factory=ContextConfig)
    events: EventsConfig = Field(default_factory=EventsConfig)
    store: StoreConfig = Field(default_factory=StoreConfig)
    runtime: RuntimeConfig = Field(default_factory=RuntimeConfig)
    interactive: InteractiveConfig = Field(default_factory=InteractiveConfig)
    host_tools: list[HostToolConfig] = Field(default_factory=list)
    compat: CompatConfig = Field(default_factory=CompatConfig)
    memory: MemoryConfig | None = None
    rag: RagConfig = Field(default_factory=RagConfig)
    report: ReportConfig = Field(default_factory=ReportConfig)
    cache: CacheConfig = Field(default_factory=CacheConfig)
    mcp_servers: list[McpServerConfig] = Field(default_factory=list)

    @model_validator(mode="after")
    def _enabled_requires_roles(self) -> CodingConfig:
        if self.enabled and self.roles is None:
            raise ValueError(
                "coding.roles is required when coding.enabled is true; accepted keys: planner, implementer, verifier, reviewer"
            )
        return self

    @model_validator(mode="after")
    def _review_pool_conflicts_with_single_reviewer(self) -> CodingConfig:
        if self.roles is not None and self.roles.reviewer is not None and self.review.pool is not None:
            raise ValueError(
                "coding.review.pool cannot be combined with coding.roles.reviewer; "
                "remove one to avoid ambiguous reviewer selection"
            )
        return self

    @model_validator(mode="after")
    def _enabled_council_budgets_fit_limits(self) -> CodingConfig:
        if self.council is not None and self.council.enabled:
            if self.council.max_calls > self.limits.max_llm_calls_per_task:
                raise ValueError(
                    f"coding.council.max_calls={self.council.max_calls} exceeds "
                    f"coding.limits.max_llm_calls_per_task={self.limits.max_llm_calls_per_task}"
                )
            if self.council.max_tokens_per_task > self.limits.max_tokens_per_task:
                raise ValueError(
                    f"coding.council.max_tokens_per_task={self.council.max_tokens_per_task} exceeds "
                    f"coding.limits.max_tokens_per_task={self.limits.max_tokens_per_task}"
                )
        return self

    @field_validator("mcp_servers")
    @classmethod
    def _mcp_server_names_are_unique(cls, value: list[McpServerConfig]) -> list[McpServerConfig]:
        names = [server.name for server in value]
        duplicates = sorted({name for name in names if names.count(name) > 1})
        if duplicates:
            raise ValueError(f"mcp_servers[].name must be unique; repeated: {', '.join(duplicates)}")
        return value

    @field_validator("host_tools")
    @classmethod
    def _host_tool_names_are_unique(cls, value: list[HostToolConfig]) -> list[HostToolConfig]:
        names = [tool.name for tool in value]
        duplicates = sorted({name for name in names if names.count(name) > 1})
        if duplicates:
            raise ValueError(f"host_tools[].name must be unique; repeated: {', '.join(duplicates)}")
        return value
