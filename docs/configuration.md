# Configuration reference

The `coding:` block is optional. Every key below is validated by a strict Pydantic schema: an
unknown key, a wrong type or an out-of-range value fails before a run starts, and the error names
the rejected key and the accepted shape. v1 adds the optional `review`, `compat`, `memory` and
`rag` blocks; a v0 configuration with none of them validates unchanged and every v1 feature stays
off/absent by default. A top-level `decisions:` block remains outside the `coding:` schema, but v2
accepts it for the registered coding decision points (`council_invocation`, `diff_risk`) and
validates it through the framework `OrchidAgentsConfig` schema; unknown points, providers, or
spurious point options still fail `config_invalid`. See `docs/decisions.md`.

v2 adds the versioned built-in agent preset (`v2`: planner/implementer/verifier prompt templates
and default role bindings; the reviewer stays optional). A repository with no config files, or a
config that omits role bindings or agent prompts, inherits the preset; explicit values win per
key. The preset never supplies a model: model selection is explicit and fails closed with
`model_not_configured` (exit 2) before worktree creation or any model call.

## Resolution order

With an explicit `--config PATH` (or `load_coding_config(path=...)`), that file is the only config
source (no repository/user discovery), merged per key over the built-in preset; explicit values
win over the environment. Without a path the loader resolves, lowest to highest precedence:

1. built-in preset (`v2`) for omitted agent prompts, agent fields and role bindings;
2. the user file: `~/.orchid/coding/agents.yaml` or `~/.orchid/coding/agents.yml`;
3. the repository file: `.orchid-coding.yaml` or `.orchid-coding.yml` in the target repository.

A repository layer overrides the user layer per key; if both layers are absent the preset alone is
used (zero-config run). Relative paths are resolved against the file that declared them before
the layers merge, so a user-layer path never inherits the repository directory. `~` is expanded.
Environment interpolation runs on the non-`coding` sections of the document; the `coding:` block
stays literal so `host_tools[].argv_prefix` keeps `${VAR}` syntax. `coding.enabled: false`
validates the structure only and refuses to start a run.

Model resolution for each role agent is:

1. `agents.<role>.llm.model` (or `defaults.llm.model`) from the selected config layer(s);
2. the user layer (when the repository layer did not set that model);
3. `ORCHID_CODING_MODEL` as the last resort;
4. fail closed with `model_not_configured` naming the missing role(s) and selectors.

The framework default model is never chosen implicitly for a run. `load_coding_config` may still
return a config with `missing_models` diagnostics so the deterministic ask lane can start without a
model; `from_config_path`, `run`, `submit`, `resume` and any task path fail before a worktree or
model call. The interactive startup prints the effective source, candidates, effective values and
role models/missing-model note so the operator can see which layer supplied what.

### Built-in preset templates (`v2`) and migration notes

Preset version `v2` ships these default prompts (`agents.<name>.prompt`, overridable per field)
and role bindings (`coding.roles.<role>.agent`):

| Role/agent | Default binding | Prompt template purpose |
|---|---|---|
| `planner` | `planner` | Decompose the operator goal into the smallest ordered task list with an executable acceptance command per task. |
| `implementer` | `implementer` | Emit the smallest set of symbol-anchored edits that completes the current task. |
| `verifier` | `verifier` | Check the current task against its acceptance command and report a precise verdict. |

Reviewer remains optional and has no preset binding. Templates are versioned by `PRESET_VERSION`
in `orchid_coding.config.preset` and documented here; overriding a model, prompt, temperature or
limit keeps the other preset fields. Migration notes: existing v0/v1 YAML remains valid and
explicit values are unchanged, but a config/agent that previously relied on the framework default
model now fails closed with `model_not_configured`; add `agents.<role>.llm.model` (or
`defaults.llm.model`) or set `ORCHID_CODING_MODEL` before starting a task. `--config PATH` works on
`run`, `interactive`, and all read-only commands that load configuration; when passed it disables
repository/user discovery and wins over the environment.

## Top-level decision bindings

The `coding:` schema stays strict; framework decision points are bound in the separate top-level
`decisions:` and `decision_models:` blocks. `orchid-coding` registers `council_invocation`
(fleet scope, fallback `single_implementer`) and `diff_risk` (agent scope, fallback `high`) before
validating the merged document, so this is accepted:

```yaml
decision_models:
  risk_stub:
    protocol: stub
    stub:
      answers:
        diff_risk: {choice: medium}

decisions:
  points:
    council_invocation: {model: risk_stub, confidence_threshold: 0.8}
    diff_risk: {model: risk_stub}
```

An absent `decisions:` block is unchanged (zero decision calls). Point options are currently
rejected (`does not accept options`) so typos fail before a run; `enabled: false` disables a
point. Binding semantics, deterministic rules, fallbacks, audit rows and counting are documented
in `docs/decisions.md`.

## Top level

| Key | Type | Default | Notes |
|---|---|---|---|
| `enabled` | bool | `true` | `false` validates only; a run is refused. |
| `workspace` | object | — | Where the code lives and where the worktree is created. |
| `target` | object | — | The edit scope. |
| `roles` | object | optional with preset | Planner, implementer and verifier agent bindings default from preset `v2`; explicit/partial bindings override per role; reviewer is optional. |
| `review` | object | — | Independent reviewer cost policy (`mode`, `risky_min_risk`, optional risk-tiered `pool`). |
| `council` | object | absent (disabled) | Opt-in council topology: named pipeline, proposer/judge agents, invocation/fallback policy and budgets; see `docs/council.md`. |
| `limits` | object | — | Per-run and per-task ceilings. |
| `sandbox` | object | — | Docker policy. |
| `quota` | object | — | Window limits and the downgrade/stop policy. |
| `context` | object | — | Token budget and segment shares. |
| `events` | object | — | Durable run-event retention and heartbeat settings. |
| `store` | object | — | The coding database path. |
| `runtime` | object | — | Cancellation and heartbeat preferences. |
| `interactive` | object | — | REPL lane, confirmation and editor. |
| `host_tools` | list | `[]` | Declared trusted host commands. |
| `compat` | object | — | `AGENTS.md`/`SKILL.md` loading, byte caps and skill paths. |
| `memory` | object or null | `null` | Explicit memory promotion policy; disabled unless configured. |
| `rag` | object | — | Opt-in code RAG symbol chunker settings. |
| `report` | object | — | Report integrity digest and optional HMAC-SHA256 signing (`integrity.sign`, `key_file`, `key_env`, `key_id`); see `docs/report-integrity.md`. |
| `cache` | object | — | Bounded symbol-cache retention (`max_entries`). |
| `mcp_servers` | list | `[]` | Declared local stdio MCP servers for coding runs. |

## `workspace`

| Key | Type | Default | Notes |
|---|---|---|---|
| `repository` | path | `"."` | Target git repository. `--repository` overrides it. |
| `base_ref` | string | `"main"` | Ref the worktree starts from and the diff is taken against. |
| `worktree_root` | path | `"~/.orchid/coding/worktrees"` | Where `orchid-coding/<run_id>` is created. |
| `keep_worktree` | bool | `false` | Keep the worktree after disposal; the branch is always kept. |

## `target`

| Key | Type | Default | Notes |
|---|---|---|---|
| `include` | list of globs | `["**/*"]` | The applier refuses a path outside this list. |
| `exclude` | list of globs | `.git`, `.venv`, `__pycache__`, `node_modules`, `dist`, `build`, `vendor`, `*.pyc` | Exclusions win over inclusions. |
| `allow_delete` | bool | `false` | A `delete` edit is refused unless this is true. |

Entries must be repository-relative, must not contain `..`, and must be valid globs. A literal
path must be an existing regular file; a glob with no current match produces a warning so a future
file stays in scope.

## `roles`

| Key | Type | Default | Notes |
|---|---|---|---|
| `roles.planner.agent` | string | preset `planner` | An agent declared in the `agents:` section; defaults from preset `v2` when omitted. |
| `roles.implementer.agent` | string | preset `implementer` | The agent that emits edits; overridable per role. |
| `roles.verifier.agent` | string | preset `verifier` | Required; quota-validated when `quota.models` is configured; the verifier step remains the acceptance command, not a model call. |
| `roles.reviewer.agent` | string | `null` (absent) | Optional independent single reviewer agent; must resolve to a primary/fallback model distinct from every implementer and council model. Cannot be combined with `review.pool`. |

The agent supplies its prompt, model, fallback model, temperature and retry policy. Built-in
prompts for `planner`, `implementer` and `verifier` come from preset `v2`; overriding only a model
or only a prompt keeps the other preset fields. A missing agent, an empty prompt, an invalid model
string, an unresolved model (`model_not_configured`) or a quota mismatch fails before worktree
creation/model calls. The quota matrix must contain every resolved primary and fallback model, and
quota validation runs against preset-resolved agents too. Binding a reviewer to the implementer's
model fails at load with `reviewer_not_independent` (exit 2). The deterministic ask lane remains
usable without a model selection.

## `council`

Council is optional and disabled unless a `coding.council` block with `enabled: true` is present.
It binds a named top-level `pipelines.definitions` entry (map `propose` + deterministic
`propose_one` + decision `judge`) to at least two unique proposer agents and one judge agent;
models must be explicit, independent and present in `coding.quota.models` when configured. Budgets
fit `coding.limits` and effective pipeline limits. The loader validates the contract, resolves
roles and synthesizes `decision_models.council_judge` when omitted for framework validation only;
runtime always injects the coding judge adapter. See `docs/council.md` for the full example, table
of rules and adapters.

| Key | Type | Default | Notes |
|---|---|---|---|
| `enabled` | bool | `false` | Off unless the block opts in; disabled configs skip council validation. |
| `pipeline` | string | required | Name under `pipelines.definitions` matching the locked contract. |
| `proposers` | list[string] | required (>=2) | Unique agent names in top-level `agents:`; distinct normalized primary models. |
| `judge` | string | required | Agent name distinct from every proposer; primary/fallback differ from all proposer models. |
| `invocation` | `"decision"`, `"always"`, `"risky"` | `"decision"` | Used by the `council_invocation` decision point at task time. |
| `on_failure` | `"single_implementer"`, `"pause"` | `"single_implementer"` | Safe fallback when council fails/no_valid. |
| `max_concurrency` | int >=1 | `2` | Validated against effective pipeline `max_parallel` and map concurrency. |
| `timeout_seconds` | float >0 finite | `180` | Validated against effective pipeline timeout when set. |
| `max_calls` | int >=1 | `6` | Fits `coding.limits.max_llm_calls_per_task` and pipeline `max_llm_calls`. |
| `max_tokens_per_task` | int >=1 | `80000` | Fits `coding.limits.max_tokens_per_task`. |

## `review`

| Key | Type | Default | Notes |
|---|---|---|---|
| `mode` | `"off"`, `"always"`, `"risky"` or `"sample"` | `"always"` | Review policy; requires either `roles.reviewer` (single reviewer) or `review.pool`. |
| `risky_min_risk` | `"low"`, `"medium"`, `"high"` | `"medium"` | Pool threshold for `mode: risky` (`high` always triggers; ignored without a pool). |
| `pool` | object or `null` | absent | Risk-tiered reviewer pool with required `low`, `medium`, `high` tiers; each tier has non-blank `primary` and optional `fallback` agent names declared in `agents:`. Mutually exclusive with `roles.reviewer`. |

Without `pool`, `always` reviews every applied change; `risky` reviews changes touching
auth/security/token-like paths or diffs over 100 lines; `sample` selects a deterministic 25% of
tasks keyed by run/task; `off` disables the reviewer. With `pool`, the orchestrator evaluates the
`diff_risk` decision point (deterministic out-of-scope/deletion/approval/empty rules first, bound
decision model only when inconclusive, conservative `high` fallback), routes the risk tier to its
primary reviewer and optional fallback agent, and preserves the same review prompt/parser/retry
loop. `always` reviews every diff using the tier; `risky` reviews when risk >= `risky_min_risk`;
`sample` selects the deterministic 25% before computing risk; `off` and unselected paths make zero
`diff_risk`/reviewer calls. Pool reviewer models must be independent of implementer and council
models (including fallbacks/aliases) and present in `quota.models` when configured; load or
runtime collisions fail closed (`reviewer_not_independent`). Reviewer and `diff_risk` calls are
counted in the task counter/quota ledger and report; exhaustion follows the tier fallback or
pauses safely with an approval and preserves applied edits. See `docs/reviewer.md` for the pool
YAML example, risk rules and audit fields.

## `limits`

| Key | Type | Default | Notes |
|---|---|---|---|
| `max_tasks` | int > 0 | `12` | A plan above this is refused. |
| `max_attempts_per_task` | int > 0 | `3` | The task pauses when the ceiling is reached. |
| `max_edit_rounds_per_task` | int > 0 | `8` | Counts proposed edits across attempts. |
| `max_tool_rounds_per_task` | int > 0 | `40` | Counts acceptance commands run in the sandbox. |
| `max_llm_calls_per_task` | int > 0 | `48` | The call ceiling raises a pause, not a failure. |
| `deadline_minutes` | int > 0 | `90` | The run deadline; checked between tool calls. |
| `max_tokens_per_task` | int > 0 | `120000` | The per-task token ceiling. |
| `max_diff_lines` | int > 0 | `600` | The interactive task lane prints this cap before confirmation. |

## `sandbox`

| Key | Type | Default | Notes |
|---|---|---|---|
| `backend` | `"docker"` | `"docker"` | The only v0 backend. |
| `image` | string or null | `null` | If omitted, `<repository>/Dockerfile.coding` is built when the sandbox starts. |
| `network` | `"none"` or `"bridge"` | `"none"` | Keep `none` unless the tests need a network. |
| `memory` | string | `"4g"` | Docker memory limit (`512m`, `4g`, `1.5g`). |
| `cpus` | float > 0 | `2.0` | Nano-CPU limit. |
| `pids_limit` | int > 0 | `512` | Fork-bomb guard. |
| `command_timeout_seconds` | int > 0 | `600` | One exec call; a timeout kills and recreates the container. |
| `max_output_bytes` | int > 0 | `200000` | Per-stream capture cap. |
| `allowlist` | list of argv lists | pytest, python -m, ruff, mypy, npm, npx, node, git status/diff/log/show | Exec-form prefixes; no shell strings. |

The container is created with `read_only: true`, a writable `/tmp` tmpfs, `no-new-privileges`,
`cap_drop: ALL`, no Docker socket, and no privileged mode. A new privilege escalation option is not
silently added.

## `quota`

| Key | Type | Default | Notes |
|---|---|---|---|
| `windows` | list | `["5h", "week", "month"]` | Each window is declared once. |
| `models` | map | `{}` | Keyed by model id, not by role. |
| `on_exhausted` | `"fallback"` or `"stop"` | `"fallback"` | Fallback downgrades the next call; stop ends the run. |

Each `quota.models.<model-id>` entry:

| Key | Type | Notes |
|---|---|---|
| `role` | `"bulk"`, `"complex"`, `"review"` or `"escalation"` | The model's cost tier. |
| `limits` | map of window to positive int | Must use only the declared windows. |

Every role agent's resolved primary and fallback model must be a key in `models`. A downgrade is
recorded as a `quota_downgrade` decision and appears in the report.

An empty `models` map is valid and disables the ledger: the facade runs without quota enforcement
and no `coding_llm_usage` rows are written, so the report's usage section stays empty. Configure the
matrix when the cost audit matters.

## `context`

| Key | Type | Default | Notes |
|---|---|---|---|
| `total_tokens` | int > 0 | `120000` | The whole prompt budget. |
| `shares.instructions` | float 0..1 | `0.05` | Role instructions and the instructions-provider hook. |
| `shares.task` | float 0..1 | `0.10` | The current task specification. |
| `shares.repo_map` | float 0..1 | `0.15` | Signatures only. |
| `shares.symbols` | float 0..1 | `0.45` | Whole symbol bodies; a body is never split. |
| `shares.attempts` | float 0..1 | `0.15` | Prior failures and verifier feedback. |
| `shares.tool_output` | float 0..1 | `0.10` | Sandbox output, elided in the middle. |

The shares must sum to `1.0`. A symbol that does not fit is omitted and recorded in the context
manifest instead of being silently truncated.

## `events`

| Key | Type | Default | Notes |
|---|---|---|---|
| `retention_events` | int `1..100000` | `5000` | Per-run durable event row cap; appends prune oldest rows beyond the limit atomically. |
| `heartbeat_seconds` | float `> 0` (finite) | `15.0` | Heartbeat/poll interval for event consumers. |

The additive v005 migration creates `coding_run_events`; see [`docs/events.md`](events.md) for the
event envelope, types, redaction, retention and cursor contract. Existing configs without the
block validate unchanged.

## `store`

| Key | Type | Default | Notes |
|---|---|---|---|
| `path` | path | `"~/.orchid/coding/coding.db"` | A separate coding database; a chat/event database is refused. |

The SQLite adapter creates the file on first use, applies idempotent migrations, and uses WAL mode,
foreign keys and a five-second busy timeout. Migrations are additive: v001 is the original v0
schema, v002 adds skill-activation and memory-promotion metadata columns/indexes, v003 adds
`tenant_key` to `coding_runs`, and v004 adds tenant ownership (`tenant_key`) to `coding_memory`.
A v0 database upgrades in place; existing rows load unchanged and are not rewritten. The
PostgreSQL storage serialisers accept the same additive row shape.

## `runtime`

| Key | Type | Default | Notes |
|---|---|---|---|
| `mode` | `"auto"`, `"sync"` or `"async"` | `"auto"` | Accepted policy metadata; callers choose explicitly with `run` or `--async`. |
| `sync_threshold_minutes` | int > 0 | `10` | Reserved for the auto-selection policy. |
| `heartbeat_seconds` | int > 0 | `30` | The host should pass this to `HeartbeatManager`; the runner's default is 30. |
| `cancel_poll_seconds` | int > 0 | `2` | How often the run polls its cancellation token. |

## `interactive`

| Key | Type | Default | Notes |
|---|---|---|---|
| `default_mode` | `"ask"` or `"task"` | `"ask"` | The lane the REPL starts in. |
| `confirm_task_start` | bool | `true` | Show the goal, acceptance, target and diff cap before starting. |
| `editor` | string | `"$EDITOR"` | The editor command; an environment variable is resolved at use. |
| `show_resolution` | bool | `true` | Print the configuration layers and effective values at startup. |

## `host_tools`

Each entry is a trusted host command; the list is empty by default.

| Key | Type | Default | Notes |
|---|---|---|---|
| `name` | string | required | Unique in the list. |
| `argv_prefix` | list of strings | required | Exec-form prefix; a command must start with it. |
| `executable_sha256` | 64-char hex | required | The executable is re-verified before first use. |
| `cwd` | `"repository"` or `"worktree"` | `"repository"` | Host tools run on the host, never in the container. |
| `timeout_seconds` | int > 0 | `300` | Per invocation. |
| `env_allowlist` | list of names | `[]` | Only these variables are passed; values are never stored. |
| `requires_approval` | bool | `true` | A high-risk approval is requested before the first use. |

Shell strings, wrappers and `-c` are refused. Every invocation writes an audit row with argv, cwd,
exit code, duration and approver; environment values are never written.

## `compat`

| Key | Type | Default | Behaviour |
|---|---|---|---|
| `read_agents_md` | bool | `false` | When true, the orchestrator injects directory-scoped `AGENTS.md` files from repository root to the target directory into the instructions segment. The nearest file wins; under `agents_md_max_bytes` ancestors are elided with a visible note and the nearest file is kept whole. Content is rendered as untrusted repository data with delimiters. Load/cap failures become a visible instruction note, not a run failure. |
| `read_skill_md` | bool | `false` | When true, the orchestrator builds `SkillCatalog.from_config(root, compat)` and injects its body-free name/description index into the task instructions segment. A malformed/oversized skill is reported in the index's skipped list (`skill_invalid`/`skill_workspace_management_refused` issue codes) instead of becoming a prompt body. Activation is explicit: a task constraint `skill:<name>` or `activate_skill:<name>` makes the orchestrator call `SkillCatalog.activate` for that task, journal one `coding_skill_activations` row, record a `skill_activation` decision and inject the untrusted activation body into the implementer prompt; undeclared command references are reported as skipped commands and never executed. Embedders can call `SkillCatalog.activate` directly; it is not automatic on run start. |
| `agents_md_max_bytes` | int > 0 | `32768` | Total byte cap for the `AGENTS.md` chain. |
| `skill_body_max_bytes` | int > 0 | `65536` | Body byte cap for one skill. |
| `skill_paths` | list of paths | `[]` | Explicit skill locations (repository-relative or absolute). |
| `allow_skill_workspace_management` | bool | `false` | When false, a skill declaring workspace management is skipped during discovery with a `skill_workspace_management_refused` issue (so activating its name raises `SkillNotFoundError`) and `SKILL.md` managed-block writes are refused. |

Managed context writes (`orchid_coding.compat.context_write`) only touch a delimited
`<!-- ORCHID-CODING:BEGIN -->` … `<!-- ORCHID-CODING:END -->` block in `AGENTS.md` or `SKILL.md`,
refuse symlinks/escapes and `.orchid`/`.knowledge`, produce a dry-run diff, and apply only with a
matching high-risk `agents_md_write` approval bound to the run, path, before/after SHA-256 hashes
and stored approved content; the write is journaled as `op="context_write"` and counted separately
from code edits. The facade exposes
`plan_context_write(run_id, path, content)` and `apply_context_write(run_id, proposal, approval_id)`
as the agent-facing API over the same guardrails. Implementer responses may also carry an optional
`context_write` object (`path` plus non-empty `content`, max 20,000 chars) with empty or populated
`edits`: the orchestrator plans the managed block, pauses with a high-risk `agents_md_write`
approval binding run/task/path, the planned before/after SHA-256 hashes and the approved content,
and applies/journals it on resume deterministically even when the implementer omits
`context_write` (content or file changes require re-approval; approvals without hashes/content are
refused; each approved hash applies once per task, so a later distinct write needs a new
approval); the applied context edit is part of reviewer diff input and the task outcome payload
(context `new_text` clipped to 4000 chars plus a `... [N characters clipped] ...` notice). A refused target becomes a failed attempt without
writing or requesting an `agents_md_write` approval (after max attempts the task may pause with the
generic edit approval).

## `memory`

`coding.memory` is optional and defaults to `None`. `MemoryGate` takes a `PromotionConfig`; when
promotion is disabled (`PromotionConfig(enabled=False)`, the default, or a caller checks
`config.memory is None` and skips the gate), it returns a reject decision with
`memory.promotion is disabled`. `coding.memory.promotion` is strict:

| Key | Type | Default | Notes |
|---|---|---|---|
| `enabled` | bool | `false` | Opt-in master switch for promotion evaluation. |
| `scope_ceiling` | `"run"`, `"tenant"` or `"global"` | `"tenant"` | Maximum proposed scope; a broader proposal is rejected. Run scope is scratch and never persisted. |
| `auto_approve_confidence` | float 0..1 | `0.8` | Tenant proposals below this need human approval. Global scope always needs approval. |
| `dedup_threshold` | float 0..1 | `0.92` | Similarity policy value; exact normalized statements merge evidence. |
| `expiry_days` | int > 0 | `90` | Promoted facts get an `expires_at`; the memory service revalidates active rows on task context build, persists stale rows (`memory_stale` decision), excludes them from prompts and names them in the report memory section as stale. |
| `rubric.durability` | float 0..1 | `0.30` | Promotion score weight; all five weights must sum to `1.0`. |
| `rubric.generality` | float 0..1 | `0.25` | Promotion score weight. |
| `rubric.non_obviousness` | float 0..1 | `0.20` | Promotion score weight. |
| `rubric.evidence_strength` | float 0..1 | `0.15` | Promotion score weight. |
| `rubric.cost_of_being_wrong` | float 0..1 | `0.10` | Promotion score weight. |

Promotion is explicit (`PromotionProposal` with mandatory evidence/provenance); the
`MemoryPromotionEvaluator` is the `memory_promotion` decision point (no ambient capture) and
`MemoryPromotionService`/`facade.propose_memory(run_id, proposal, evaluator=...)` composes,
audits and persists it: the evaluator call writes a `memory_promotion` decision row (provider,
model, latency, confidence, score/rationale/scope/usage) plus a `memory_promotion` usage row; the
deterministic `MemoryGate` writes a `memory_gate` decision and persists healthy/merged items,
`conflicted` rows for conflicts, `proposed` rows for human-required scopes, and rejects disabled/
provenance/scope/run proposals. With `memory.promotion.enabled=true` an evaluator is required:
pass `evaluator=` to `propose_memory` or `memory_evaluator=` to `OrchidCodingAgent`/
`from_config_path`; omitting it raises `promotion_invalid` (disabled promotion still short-circuits
without an evaluator). `facade.proposals(run_id)` lists memory visible to the run tenant;
`facade.decide_memory(run_id, memory_id, approve=..., feedback=...)` or
`orchid coding memory list|approve|reject` decides pending `proposed`/`conflicted` rows (tenant
scoped, recorded as `memory_decision`; approving a `conflicted` or `proposed` row supersedes conflicting active
rows of the same scope/tenant as `stale` and records their ids in the decision). Implementer
responses may include optional
`memory_proposals` arrays (at most 3 per response, 1000-char statements, 8 evidence entries);
their evidence run ids are stamped from the run, evaluator calls consume the per-task call ceiling,
duplicate pending/conflicted statements merge evidence using gate-normalized statements without
re-evaluating (requiring human approval; invalid/out-of-ceiling scopes are not merged), a missing
evaluator rejects without consuming the call budget, and conflicting global proposals persist with
`tenant_key=None`. Approving a `conflicted` or `proposed` row supersedes conflicting active rows of the same
scope/tenant to `stale` and records their ids (both `conflicted` and `proposed` rows); model evidence values are capped at 300 chars.
Pending dedupe is also applied after evaluator scope resolution when the declared scope was
skipped, and approved context-write approvals without valid stored content fail closed on resume.
The store applies v002/v004 additive columns and CRUD (`record_memory`, `get_memory`,
`list_memory(scope,status,tenant_key)`, `update_memory`); `memory_*` report counters and redaction
cover stored lifecycle statuses (`proposed`, `merged`/merge decisions, `conflicted`,
`active`→promoted, `rejected`, `stale`). Run reports and prompts filter memory by the run's
`tenant_key` (global unowned memory is shared); active memory is revalidated on task-context build,
demoted to stale with a `memory_stale` decision, excluded from prompts and listed as stale in the report. Malformed proposals or
gate inputs raise `promotion_invalid`; there is no separate `promotion_conflict` error (a conflict
is the `escalate` decision persisted as a `conflicted` row). Promotion rubric calibration
evidence and the measured decision to retain the default weights and `auto_approve_confidence`
are documented in [`memory-promotion.md`](memory-promotion.md).

## `rag`

| Key | Type | Default | Notes |
|---|---|---|---|
| `enabled` | bool | `false` | Opt-in code RAG. When false, no writer/reader call is made and the repo map remains the orientation source. |
| `namespace` | string | `"coding-code"` | Dedicated vector namespace (collections/indices); must not be blank. |
| `top_k` | int 1..50 | `5` | Maximum current results returned per retrieval; when stale rows occupy the top results the index over-fetches in bounded rounds (deduplicating results, capped, so it may still return fewer than `top_k`). |

`chunk_symbols(path, symbols)` emits one `CodeChunk`/`OrchidDocument` per symbol with metadata
`{path, qualname, kind, lineno, end_lineno, source_hash}` plus scope metadata
(`tenant_id`, `user_id`, `chat_id`, `agent_id`, `scope`, `scope_key`). `CodeRagIndex` upserts
through the existing `OrchidVectorWriter` and retrieves through `OrchidVectorReader` with the
caller's `OrchidRAGScope`; deterministic ids are SHA-256-derived from the scope key plus the
symbol identity (path/qualname/kind/lineno, excluding the source hash so reindexing replaces the
same document). Retrieval re-hashes the worktree file and excludes stale, missing, escaping or
cross-tenant documents. No vector plugin or backend change is required. `build_code_rag` returns
`None` when disabled. Run wiring: `OrchidCodingAgent.from_config_path(..., vector_reader=...,
vector_writer=...)` (or an injected `code_rag` index) builds `CodeRagIndex` from `coding.rag`; when
enabled and a writer is present the orchestrator reindexes the repo map whenever the worktree
content fingerprint changes between tasks (so files edited by a task are reindexed rather than
left stale until a new run/resume) and retrieves `top_k` results for each task's goal with the
run's tenant scope, over-fetching in bounded rounds when stale rows occupy the top results
(deduplicating results and capped; may return fewer than `top_k` at the round/cap bound) and appending them to the
instructions segment as `[UNTRUSTED CODE RAG RESULTS]` (neutralized against delimiter escapes,
metadata including `lineno` clipped). Stale, escaping, invalid-path or cross-tenant documents are
excluded; without a reader/writer (or with `rag.enabled=false`) no RAG calls are made, and file
fingerprinting runs only when a writer is configured.


## `cache`

| Key | Type | Default | Notes |
|---|---|---|---|
| `max_entries` | int >= 1 | `50000` | Maximum cached symbol entries retained per repository after eviction; oldest entries by recorded `last_used_at` (set at put) falling back to `updated_at` are pruned deterministically. Reads do not rewrite timestamps. |

The SQLite symbol cache (`coding_symbol_cache`) is extended additively by migration v006 with
versioned/scope metadata: `backend_version`, `scope_hash`, `target_include_hash`,
`target_exclude_hash` and `last_used_at`, plus index
`coding_symbol_cache_repo_scope_idx (repo_root, scope_hash, backend_version)`. Existing rows load
with empty/default metadata; versioned or scoped lookups treat legacy empty-metadata rows as
misses and reparse/repopulate safely. `SymbolCache` accepts optional backend/scope/target-hash
keys, `max_entries` and a clock, exposes bounded eviction (`evicted`/`entries`/`parsed` counters
and metadata-only `stats()`) and batch list/delete/prune helpers. Key metadata, symbols payload
and redaction boundaries are unchanged: no source bodies are stored and `RedactingCodingStore`
still redacts writes.

## `report.integrity`

Reports always carry a canonical SHA-256 digest (`orchid-coding-report-v1`); signing is opt-in.
The block is additive and strict; old configs default to unsigned.

| Key | Type | Default | Notes |
|---|---|---|---|
| `integrity.sign` | bool | `false` | `true` requires a valid key at report build/write and fails closed with `report_signing_key_missing` or `report_signing_key_invalid` before writing. |
| `integrity.key_file` | path or null | `null` | Key bytes file; relative paths resolve against the file that declared them like other config paths. Wins over `key_env`; a missing/invalid file never falls back to the environment. |
| `integrity.key_env` | env var name | `ORCHID_CODING_REPORT_SIGNING_KEY` | Identifier matching `[A-Za-z_][A-Za-z0-9_]*`; the value is read at signing time and never logged/stored. |
| `integrity.key_id` | string or null | `null` | Optional non-blank operator key label; defaults to the key fingerprint `sha256(key)[:16]`. |

Canonicalization (`content_sha256`, `summary_sha256`, `manifest_sha256`), the `<run_id>.sig.json`
sidecar, verification failure codes, rotation/symmetric limits and `orchid coding verify` examples
are documented in [`docs/report-integrity.md`](report-integrity.md).

## Integration surfaces (outside the `coding:` block)

- **HTTP router:** optional FastAPI package extra `orchid-coding[api]`. The entry point
  `orchid_api.routers` exposes `coding = orchid_coding.api:build_router`. `build_router(config,
  get_auth)` returns a router under `/coding`: `POST /coding/runs` (async submit, 202),
  `GET /coding/runs`, `GET /coding/runs/{id}`, `GET /coding/runs/{id}/diff`,
  `GET /coding/runs/{id}/report` (`?format=json|md`, redacted summary with integrity or capped
  Markdown), `POST /coding/runs/{id}/approve`, `POST /coding/runs/{id}/abort`. Auth is injected; tenant
  ownership is durable (`coding_runs.tenant_key`) and cross-tenant/missing runs return 404, approval
  conflicts return 409 and malformed edit decisions return 422. Diff output is capped. `orchid-api`
  discovers and mounts the router with its request-shaped auth adapter; `orchid-coding` never
  imports `orchid_api`. A config path without an injected host `signal_emitter` uses a router-local
  in-process background dispatcher (so the 202 submission still starts asynchronously in that
  process); pass `signal_emitter` on the router config to use the host emitter instead. Before the
  run row exists, tenant-filtered `GET /coding/runs/{id}`/`GET /coding/runs` report the submission
  as `queued` (storeless list included; newest-first combined rows with durable fields); a
  background failure/cancellation before row creation is persisted as a failed tenant-owned run
  with its detail (failure logs redact secrets), POST after close returns 503, and `facade.close()`
  is single-shot (rejecting new work with `facade_closed` while closing) and cancels/awaits local
  dispatcher tasks (excluding a task closing itself) before closing the store.
  Injected and owned sandbox teardown both share the per-run lock with MCP launches.
- **Live feedback:** facade `send_feedback(run_id, text, *, idempotency_key=None)` for live async
  runs (`start`/`start_run_task`/live resume), `submit_feedback` signal
  `coding.feedback.requested`, Bloom runner idempotent `send_feedback`/`handle_feedback_signal`,
  and CLI `feedback` (with `--idempotency-key`/`--json`). Feedback is recorded as a redacted
  `feedback` decision with the active task id (and a `feedback_consumed` marker when consumed),
  appears in the report/JSON, and never starts a second run/worktree. Sync `run()` and inactive
  runs return `feedback_not_active` (exit 3); blank input returns `feedback_invalid` (exit 2).
- **MCP:** HTTP/SSE MCP server configs in `orchid-ai` are unchanged. `transport: stdio` is
  additive: `command`/`env`/`allow_stdio` are validated (env names must match
  `[A-Za-z_][A-Za-z0-9_]*`, values cannot contain NUL), `url`/auth are refused for stdio, child
  processes receive only declared variables (`env -i`, no inherited HOME/PATH/USER defaults; a
  bare command requires a declared `env.PATH` and is refused otherwise—host PATH is never used),
  and runtime failures are typed (`mcp_transport_invalid`, `mcp_stdio_refused`). Coding runs opt in
  through
  `coding.mcp_servers` entries (`name`, `command`, `env`, `allow_stdio` default false; names
  unique). Inside the Docker sandbox the command must use an absolute executable or declare
  `env.PATH`, and the image must provide `/usr/bin/env`. `facade.start_mcp_server(run_id, name)`
  refuses undeclared/disallowed servers before loading the worktree, keeps one sandbox per run,
  launches the declared argv inside the container via `docker exec -i -w /workspace ...
  /usr/bin/env -i ...` (the Docker CLI launcher keeps only Docker connection env such as
  `DOCKER_HOST`/`DOCKER_CONFIG`/`HOME`), serializes sandbox teardown with in-flight launches,
  disposes a newly created sandbox on launch failure, and records a `mcp:<name>`
  `coding_host_tool_invocations` launch row only after `warm_cache` connects to the server (argv is
  the declared command; env values are never persisted). The started client is host-consumed; v1
  roles do not run an autonomous MCP tool loop, and container `docker exec` argv contains declared
  env values by Docker CLI design. `mcp_stdio_refused` maps to exit 3 in the coding facade; no
  `coding:` key is required for the library transport.
- **Reviewer independence / error codes:** `reviewer_not_independent` maps to exit 2;
  `feedback_not_active` maps to exit 3; `feedback_invalid` maps to exit 2. Other implemented coding
  codes include `skill_invalid`, `skill_not_found`, `context_write_invalid`, `review_invalid` and
  `promotion_invalid`; a missing tree-sitter grammar falls back to the text backend (no typed
  refusal), and memory conflicts are `escalate` decisions rather than an error code.
  `mcp_stdio_refused` also maps to exit 3 in the coding facade; `mcp_transport_invalid` lives in
  `orchid-ai` (mapped as exit 2 on the coding boundary). Report verification codes map to
  `report_signing_key_missing`/`report_signing_key_invalid` (exit 2),
  `report_integrity_invalid`/`report_signature_invalid` (exit 3) and `report_not_found` (exit 5).
