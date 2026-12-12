# Configuration reference

The `coding:` block is optional. Every key below is validated by a strict Pydantic schema: an
unknown key, a wrong type or an out-of-range value fails before a run starts, and the error names
the rejected key and the accepted shape. `coding.memory` and a top-level `decisions` binding are
v1 contracts and are deliberately rejected in v0.

## Resolution order

The loader searches, nearest-first:

1. the repository file: `.orchid-coding.yaml` or `.orchid-coding.yml` in the target repository;
2. the user file: `~/.orchid/coding/agents.yaml` or `~/.orchid/coding/agents.yml`;
3. built-in defaults for omitted keys.

A repository layer overrides the user layer. Relative paths are resolved against the file that
declared them before the layers merge, so a user-layer path never inherits the repository
directory. `~` is expanded. Environment interpolation runs on the non-`coding` sections of the
document; the `coding:` block stays literal so `host_tools[].argv_prefix` keeps `${VAR}` syntax.
`coding.enabled: false` validates the structure only and refuses to start a run.

The interactive startup prints the effective source, the repository and user candidates, and the
effective values so the operator can see which layer supplied what.

## Top level

| Key | Type | Default | Notes |
|---|---|---|---|
| `enabled` | bool | `true` | `false` validates only; a run is refused. |
| `workspace` | object | — | Where the code lives and where the worktree is created. |
| `target` | object | — | The edit scope. |
| `roles` | object | required when enabled | Planner, implementer and verifier agent bindings. |
| `limits` | object | — | Per-run and per-task ceilings. |
| `sandbox` | object | — | Docker policy. |
| `quota` | object | — | Window limits and the downgrade/stop policy. |
| `context` | object | — | Token budget and segment shares. |
| `store` | object | — | The coding database path. |
| `runtime` | object | — | Cancellation and heartbeat preferences. |
| `interactive` | object | — | REPL lane, confirmation and editor. |
| `host_tools` | list | `[]` | Declared trusted host commands. |
| `compat` | object | — | Accepted v1 keys; inert in v0. |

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
| `roles.planner.agent` | string | required | An agent declared in the `agents:` section. |
| `roles.implementer.agent` | string | required | The agent that emits edits. |
| `roles.verifier.agent` | string | required | Required; quota-validated when `quota.models` is configured; the verifier model is not called in v0. |

The agent supplies its prompt, model, fallback model, temperature and retry policy. A missing
agent, an empty prompt or an unresolved model fails at load time. The quota matrix must contain
every resolved primary and fallback model.

In v0 the verifier step is the acceptance command executed in the sandbox; the verifier agent
binding is reserved for the v1 model-verifier/reviewer path. It is still required so a future
version can enable the role without a configuration migration.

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

## `store`

| Key | Type | Default | Notes |
|---|---|---|---|
| `path` | path | `"~/.orchid/coding/coding.db"` | A separate coding database; a chat/event database is refused. |

The SQLite adapter creates the file on first use, applies idempotent migrations, and uses WAL mode,
foreign keys and a five-second busy timeout. The PostgreSQL storage serialisers accept the same
additive row shape.

## `runtime`

| Key | Type | Default | Notes |
|---|---|---|---|
| `mode` | `"auto"`, `"sync"` or `"async"` | `"auto"` | Accepted; v0 chooses explicitly with `run` or `--async`. |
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

## `compat` (v1, inert)

| Key | Type | Default | v1 behaviour |
|---|---|---|---|
| `read_agents_md` | bool | `false` | Directory-scoped `AGENTS.md` loading. |
| `read_skill_md` | bool | `false` | `SKILL.md` progressive disclosure. |
| `agents_md_max_bytes` | int > 0 | `32768` | Total byte cap. |
| `skill_body_max_bytes` | int > 0 | `65536` | Body byte cap. |
| `skill_paths` | list of paths | `[]` | Explicit skill locations. |
| `allow_skill_workspace_management` | bool | `false` | Whether a skill may manage the coding worktree. |

The keys validate and are printed with a `v1` marker. They have no behaviour in v0; the context
assembler's `InstructionsProvider` hook is the extension point a v1 loader will use.
