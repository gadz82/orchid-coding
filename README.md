# orchid-coding

Sandboxed coding run mode for the [Orchid](https://github.com/gadz82/orchid) framework. A coding
run is a goal on a git worktree: a planner turns the goal into ordered tasks, an implementer emits
symbol-anchored edits, a verifier runs the acceptance command in a Docker sandbox, and a human
approves the risky moments. The run persists its own store, keeps its branch, and writes an audit
report; merging stays a human decision.

Status: **v2** integration (package metadata is currently `1.2.0`; release tag/PR are separate
steps). The package is a separate repository published at
[`github.com/gadz82/orchid-coding`](https://github.com/gadz82/orchid-coding). v2 builds additively
over the reviewed v0/v1 contracts: existing YAML, store rows, CLI commands, JSON keys, exit codes,
MCP HTTP/SSE configs and suites keep working, and every v2 block is opt-in or off by default.

## What v1 does

- Plans one goal into a sequential, persisted task list.
- Reads a repository map and whole symbol bodies within a token budget, with an honest manifest.
- Applies symbol-anchored edits through a Python `ast` backend and a universal text backend.
- Runs acceptance commands in a Docker sandbox with no host control.
- Pauses for approvals (command, edit, spec gap, repeated failure, ceilings) and resumes from the
  first uncommitted task.
- Journals every applied edit, approval, context manifest and host tool invocation; model calls
  are counted per quota window when `coding.quota.models` is configured.
- Writes a deterministic Markdown report and a JSON summary with edit, call, latency, sandbox and
  host counters.
- Offers a scriptable Typer CLI and an interactive ask/task REPL with an accessible semantic
  human-output theme (colour controls, plain/non-TTY fallback, ANSI-free JSON and clear approval
  rendering; see [`docs/cli-ux.md`](docs/cli-ux.md)).
- Injects directory-scoped `AGENTS.md` instructions (nearest file wins, byte cap, untrusted
  delimiters) and, with `compat.read_skill_md`, a body-free `SKILL.md` index into the task prompt;
  a task constraint `skill:<name>`/`activate_skill:<name>` activates the body into the implementer
  prompt and journals it (`SkillCatalog.activate` is also public), and managed-block context writes
  use the facade's `plan_context_write`/`apply_context_write` with high-risk approval.
- Uses the optional tree-sitter backend for Go/JavaScript/TypeScript/TSX/Rust edits and repo-map
  symbols, with a visible text fallback when the extra or a grammar is missing.
- Adds an optional independent reviewer role with model-independence validation, request-changes
  retries and review audit in the report/usage.
- Adds explicit memory promotion proposals, a decision-model rubric, deterministic
  dedup/conflict/scope/provenance/expiry/stale gates, tenant-owned memory rows (v002/v004 store
  fields) and active-memory prompt injection with stale demotion.
- Adds typed live feedback for active runs through the facade, Bloom runner and CLI/REPL, including
  durable cross-process delivery with idempotency and current-task steering.
- Adds an opt-in symbol-level code RAG chunker over the existing `OrchidVectorWriter`/`Reader`
  contract with tenant scope and stale-source exclusion.
- Adds an optional FastAPI HTTP router (`orchid_coding.api:build_router`) mounted by `orchid-api`
  plugin discovery with injected auth, tenant-filtered reads and store-CAS approvals; the v003
  migration adds durable tenant ownership.
- Keeps the v0 blocking `run()` semantics; sync runs refuse live feedback with a typed error.

## What v2 adds

- **Default agent preset and explicit model selection:** built-in preset `v2` supplies
  planner/implementer/verifier prompts and role bindings for zero-config runs while model selection
  stays explicit and fails closed with `model_not_configured`; see
  [`docs/configuration.md`](docs/configuration.md).
- **CLI/REPL UX and live progress:** semantic colour tokens with non-colour cues, `/help` and
  completion, background interactive runs, bounded live progress, `watch` with cursor reconnect and
  ANSI-free JSON-lines; see [`docs/cli-ux.md`](docs/cli-ux.md).
- **Durable run events and SSE:** bounded, redacted per-run events (migration v005), facade
  `run_events`/`watch_events`, tenant-scoped `GET /coding/runs/{id}/events` with `after`/
  `Last-Event-ID` replay, `410 cursor_expired`, heartbeats and, when configured, council event
  payloads; see [`docs/events.md`](docs/events.md).
- **Council deliberation:** opt-in `coding.council` over the framework pipeline runtime (`map` +
  `decision` jobs) with independent proposer/judge roles, invocation decisions, budgets, fallback,
  report summary and events; see [`docs/council.md`](docs/council.md).
- **Risk-based reviewer pool:** opt-in `coding.review.pool` with `low`/`medium`/`high` reviewer
  tiers, deterministic `diff_risk` classification/fallback, independence and quota checks and audit
  fields; see [`docs/reviewer.md`](docs/reviewer.md) and [`docs/decisions.md`](docs/decisions.md).
- **Incremental symbol cache and repo map:** migration v006 version/scope metadata, content-hash
  reconciliation with byte-identical full/incremental maps, `map --stats [--json]` and measured
  1,000-file evidence; see [`docs/repo-map.md`](docs/repo-map.md).
- **Promotion rubric calibration:** retained the P-127 8-case calibration baseline and defaults,
  added the versioned 40-case v2 calibration dataset with offline threshold/candidate sweep evidence
  and the `ORCHID_PROMOTION_MODEL` CLI; see [`docs/memory-promotion.md`](docs/memory-promotion.md).
- **Report integrity:** canonical `orchid-coding-report-v1` SHA-256 footer/summary on every report,
  opt-in HMAC-SHA256 signing with key file/env and detached sidecar, `orchid coding verify`, facade
  `verify_report` and tenant-scoped `GET /coding/runs/{id}/report`; see
  [`docs/report-integrity.md`](docs/report-integrity.md).

## Documentation

| Guide | Contents |
|---|---|
| [`docs/configuration.md`](docs/configuration.md) | Strict `coding:` schema, preset `v2`, model resolution, v1/v2 blocks and path resolution. |
| [`docs/cli-ux.md`](docs/cli-ux.md) | CLI commands, colour/accessibility, JSON contracts, REPL help/completion and live progress. |
| [`docs/events.md`](docs/events.md) | Durable run events, payload bounds/redaction, watch API and SSE endpoint. |
| [`docs/council.md`](docs/council.md) | Council pipeline contract, roles, invocation decision, budgets, fallback and events. |
| [`docs/reviewer.md`](docs/reviewer.md) | Single reviewer and risk-tiered reviewer pool, independence, `diff_risk` and audit fields. |
| [`docs/decisions.md`](docs/decisions.md) | `council_invocation` and `diff_risk` decision points, bindings, fallbacks and accounting. |
| [`docs/repo-map.md`](docs/repo-map.md) | Incremental cache key/scope metadata, parity rules, `map --stats` and performance evidence. |
| [`docs/memory-promotion.md`](docs/memory-promotion.md) | Promotion rubric defaults and calibration evidence. |
| [`docs/report-integrity.md`](docs/report-integrity.md) | Canonicalization, HMAC signing/key handling, sidecar, verification CLI/API and failure codes. |
| [`docs/benchmark.md`](docs/benchmark.md) | Fixed 20-task benchmark, gate profiles and recorded/live evidence. |
| [`docs/architecture.md`](docs/architecture.md) | Component map, migrations, flows, ports, boundaries and invariants. |
| [`docs/verification-v2.md`](docs/verification-v2.md) | Final v2 verification commands, observed results, environment and residual risks. |

## Install

```bash
pip install orchid-coding              # core package, no Docker client
pip install "orchid-coding[docker]"    # adds the Docker SDK for the sandbox
pip install "orchid-coding[treesitter]" # optional tree-sitter Go/JS/TS/TSX/Rust backend
pip install "orchid-coding[api]"       # optional FastAPI HTTP router for orchid-api
```

The package requires Python 3.11 or newer and `orchid-ai>=1.15.0` for the coding `JobSpec` fields
and the v1 MCP stdio transport. `orchid-ai` 1.15.0 includes P-104 `fe6cf9c` and the P-116/P-119
strict-env, launcher, declared-PATH-only and typed-error fixes, so `transport: stdio` works with
the floor above; HTTP/SSE configurations validate unchanged. Likewise the optional HTTP router
discovery/auth adapter landed in `orchid-api` after `v1.10.0` (`24e248f`, P-109; the minimum
documented baseline is a build after `v1.10.0`), so mounting the real router requires an
`orchid-api` build containing that change.

For development:

```bash
pip install -e ".[docker,dev]"
```

## Quick start

### Zero-config preset and explicit model selection

`orchid coding run` and `orchid coding interactive` no longer require a full YAML file. The
versioned built-in preset (`v2`) supplies planner/implementer/verifier prompts and role bindings;
a repository or user file only needs to override the fields it cares about. Model selection is
always explicit and fails closed with `model_not_configured` (exit 2) before a worktree or model
call when nothing selects one:

```bash
ORCHID_CODING_MODEL=ollama_chat/qwen2.5-coder:7b orchid coding run --goal "Fix the parser." --accept "pytest -q"
```

Model precedence: selected config layer `agents.<role>.llm.model` / `defaults.llm.model`, then
user layer, then `ORCHID_CODING_MODEL`; the framework default hosted model is never chosen
implicitly. The deterministic ask lane in `orchid coding interactive` loads and answers without a
model; its task lane prints a clear `model_not_configured` hint until one is configured.
`orchid coding interactive --config agents.yaml` (and the no-subcommand form) accepts an explicit
authoritative config file too. See [`docs/configuration.md`](docs/configuration.md) for the preset
templates, version, partial per-key merge, migration notes and interactive `--config` behavior.

### 1. Configure the roles and the coding block

```yaml
agents:
  planner:
    description: Plans the run.
    prompt: You are the planner. Decompose the goal into ordered tasks.
    llm:
      model: gpt-4.1
  implementer:
    description: Implements one task.
    prompt: You are the implementer. Emit symbol-anchored edits.
    llm:
      model: gpt-4.1
  verifier:
    description: Verifies one task.
    prompt: You are the verifier. Inspect the result.
    llm:
      model: gpt-4.1-mini

coding:
  workspace:
    repository: /path/to/repository
    base_ref: main
  roles:
    planner: {agent: planner}
    implementer: {agent: implementer}
    verifier: {agent: verifier}
  quota:
    on_exhausted: fallback
    models:
      gpt-4.1:
        role: complex
        limits: {5h: 200000, week: 2000000, month: 8000000}
      gpt-4.1-mini:
        role: bulk
        limits: {5h: 400000, week: 4000000, month: 16000000}
  sandbox:
    image: python:3.12-slim
  store:
    path: ~/.orchid/coding/coding.db
```

The `agents:` section is the normal Orchid agent configuration; each role agent needs a prompt and
a model. The verifier agent is required by the schema and, when a quota matrix is configured,
quota-validated, but the verifier step is the acceptance command run in the sandbox rather than a
model call. An optional `coding.roles.reviewer` binds an independent reviewer agent; its primary
and fallback models must differ from every implementer model (otherwise load fails with
`reviewer_not_independent`) and `coding.review.mode` selects `always` (default when a reviewer is
bound), `risky`, `sample` or `off`. `coding.sandbox.image` is optional: without it, the sandbox
builds `<repository>/Dockerfile.coding` when it starts; if neither an image nor that file exists,
the sandbox start fails and the facade disposes the created worktree unless
`workspace.keep_worktree` keeps it.

Optional v1 blocks are documented in [`docs/configuration.md`](docs/configuration.md):
`coding.compat` (`read_agents_md`, `read_skill_md`, caps and skill paths),
`coding.memory.promotion` (disabled by default), `coding.rag` (disabled by default), and
`coding.review.mode`. Existing v0 YAML validates unchanged and all v1 flags stay off unless set.

v2 blocks are additive and off/absent by default: `coding.council` (disabled unless
`enabled: true`, with a top-level `pipelines:` definition; see [`docs/council.md`](docs/council.md)),
`coding.review.pool` (risk-tiered reviewer routes below `coding.review`; see
[`docs/reviewer.md`](docs/reviewer.md)), `coding.events` (durable event retention/heartbeat; see
[`docs/events.md`](docs/events.md)), `coding.cache` (`max_entries`; see
[`docs/repo-map.md`](docs/repo-map.md)) and `coding.report.integrity` (opt-in HMAC signing while
every report always carries the digest footer; see
[`docs/report-integrity.md`](docs/report-integrity.md)). Top-level `decisions:`/`decision_models:`
bindings for `council_invocation` and `diff_risk` are validated through the framework schema and
documented in [`docs/decisions.md`](docs/decisions.md).

`coding.quota.models` is optional. Without it the facade composes no quota ledger, so no
`coding_llm_usage` rows are written and the report's usage section is empty. The example above
enables the cost audit for the two models the roles resolve.

The full key reference is in [`docs/configuration.md`](docs/configuration.md). Promotion rubric
calibration evidence and the measured decision to retain the defaults are in
[`docs/memory-promotion.md`](docs/memory-promotion.md).

### 2. Run one goal

```bash
orchid coding run \
  --config agents.yaml \
  --goal "Make the parser reject empty input" \
  --accept "pytest -q" \
  --target src/parser.py
```

`--accept`, `--target` and `--constraint` are repeatable. `--task-file` reads a Markdown goal, and
`--repository` overrides the configured target. The run creates a worktree at
`<worktree_root>/<run_id>` on branch `orchid-coding/<run_id>`, keeps the branch, and writes a
report.

### 3. Inspect, report and decide

```bash
orchid coding status RUN_ID
orchid coding show RUN_ID --diff
orchid coding report RUN_ID
orchid coding report RUN_ID --output json
orchid coding verify ~/.orchid/coding/reports/RUN_ID.md --json
orchid coding approve RUN_ID --decision approve
orchid coding reject RUN_ID --feedback "use the existing helper"
orchid coding approve RUN_ID --decision edit --edits corrected-edits.json
orchid coding abort RUN_ID
orchid coding feedback RUN_ID "use the existing helper" --idempotency-key retry-1
orchid coding watch RUN_ID                    # attach/reconnect to live progress
orchid coding watch RUN_ID --after 4 --json   # cursor + JSON-lines for scripts
```

Human `run` prints concise live progress while the run executes; `run --json` remains the stable
final JSON record. `watch` renders bounded human progress lines plus final status/report path, or
canonical ANSI-free JSON-lines `{run_id, seq, type, timestamp, payload}` with `--json`. For a
pre-v2 run with no recorded events it prints `no events recorded` plus current status/report path
(human) or one `run.status` fallback line with `payload: {status, report_path, events: []}`
(JSON), without fabricating history. `--after` resumes from a cursor; transient read errors
reconnect from the last seen sequence with bounded backoff and no duplicates. `watch` is
read-only (never aborts the run); exit codes follow the run result (completed 0, paused 0,
failed/partial 3, deadline/timeout 4), unknown run 5, validation/config 2, internal 1. See
[`docs/cli-ux.md`](docs/cli-ux.md) for the exact contract.

The full report is written to `~/.orchid/coding/reports/<run_id>.md` (next to a custom store path)
and its path is returned on the run result. `orchid coding report` renders the same Markdown; the
JSON form is the machine summary: it includes v1 counters for skill activations, context writes,
memory lifecycle (`proposed`, `merged`, `conflicted`, `promoted`, `rejected`, `stale`) and the
framework-initiated-call gauge (expected `0`), plus a separate Reviews section carrying reviewer
model, decision, rationale and retry count.

Every report also carries a canonical `orchid-coding-report-v1` SHA-256 integrity footer (and
`integrity` object in the JSON summary); `coding.report.integrity` can opt into HMAC-SHA256
signing with an operator key file or environment variable, writing a detached
`<run_id>.sig.json` sidecar. `orchid coding verify PATH [--json] [--key-file PATH] [--key-env NAME]
[--key-id ID]` verifies unsigned digests or signed reports (exit 0 valid, 3 tampered/wrong key or
signature, 2 missing/invalid key, 5 missing file), and `GET /coding/runs/{run_id}/report`
serves the tenant-scoped summary or `?format=md`. Canonicalization, key handling/rotation and
failure codes are in [`docs/report-integrity.md`](docs/report-integrity.md).

`orchid coding feedback` sends typed steering to an active asynchronous run without starting a
second run: live in-process runs receive it at the current task's next role turn, while a CLI
process can reach a run in another process through the durable store (fresh heartbeat + polling).
Sync `run()` keeps v0 blocking semantics and refuses feedback with `feedback_not_active` (exit 3);
blank feedback is `feedback_invalid` (exit 2).

### CLI colour, accessibility and JSON

Human CLI/REPL output uses a semantic theme with non-colour cues (status/risk labels and symbols,
diff prefixes, explicit approval kind/summary/edits/diff) and no new runtime dependency. Every
human-output command (`run`, `watch`, `status`, `show`, `report`, `verify`, `approve`, `reject`,
`abort`, `feedback`, `map`, `quota`, `memory`, `host-tools`, `interactive`) accepts `--color
auto|always|never`:

```bash
orchid coding status RUN_ID --color always   # force semantic colour
orchid coding status RUN_ID --color never    # plain, no ANSI
NO_COLOR=1 orchid coding status RUN_ID       # auto falls back to plain
orchid coding status RUN_ID --json           # machine output: always ANSI-free JSON
```

`--color auto` (default) is plain when `NO_COLOR` is set non-empty or the stream is not a TTY.
`--json` and `report --output json` never contain ANSI or Rich markup and keep the v1 keys;
command names, exit codes, lane semantics and approval keys `a`/`r`/`e`/`q` are unchanged.
Human formatting may include semantic symbols/colour in v2; scripts should use `--json` for
machine data or `--color never`/`NO_COLOR` for plain human text. See
[`docs/cli-ux.md`](docs/cli-ux.md) for the token palette, contrast/accessibility rationale and
migration notes.

### 4. Work interactively

```bash
cd /path/to/repository
orchid coding                    # starts the REPL in the launch directory
orchid coding interactive --workspace /path/to/repository
```

The ask lane answers from the repository map and file reads without a worktree, sandbox or model
call. `/task <goal> --accept "pytest -q"` shows the goal, acceptance, target and diff cap, asks one
confirmation and only then starts a run. `/help [command]` shows contextual usage and examples for
every slash command; `/approvals`, `/status`, `/diff`, `/resume`, `/quota`, `/workspace`, `/model`
and `/quit` are available; `/quit` asks whether to keep or discard the session. Unknown commands
list the known commands with an unambiguous suggestion, and invalid slash arguments return a
concise stable `invalid_argument` message (no traceback). Prompt prefixes show the lane and active
run (`[task RUN_ID] `). When stdin is a TTY and stdlib `readline` is available, Tab completion
covers slash commands, `/help`/`/model` arguments and repository-relative file paths; non-TTY,
scripted-input and CI runs skip completion deterministically. See
[`docs/cli-ux.md`](docs/cli-ux.md) for the help table, validation rules and completion seams. Runs
execute in the background while the REPL keeps reading input: typed text while a run is active
(including a resumed run) is delivered as live feedback, and `/status` shows the current status and
any pending approval. A pause is reported as `paused`, never as failed; a failed resume keeps the
run paused and resumable for `/approvals`.

With `compat.read_agents_md: true`, scoped `AGENTS.md` files from the repository root to the target
directory are injected into the instructions segment as untrusted data (nearest file wins under
the byte cap); load failures become a visible instructions note rather than aborting the run. With
`compat.read_skill_md: true`, the orchestrator renders the `SkillCatalog` body-free name/description
index into the same instructions segment; a task constraint `skill:<name>` or
`activate_skill:<name>` makes the orchestrator call `SkillCatalog.activate`, loads that body
lazily into the implementer prompt, reports undeclared command references and journals one
`coding_skill_activations` row plus a `skill_activation` decision (`SkillCatalog.activate` is
also public for embedders). Managed context writes use the delimited
`<!-- ORCHID-CODING:BEGIN -->` block and require a high-risk, hash/content-bound `agents_md_write`
approval (`before_sha256`/`after_sha256` plus stored `context_content`) before an
`AGENTS.md`/`SKILL.md` write is journaled as `op="context_write"`.

### Memory promotion, code RAG and HTTP/MCP surfaces

- **Memory promotion** is explicit (`orchid_coding.memory`, `facade.propose_memory` /
  `facade.proposals`): construct a `PromotionProposal` with evidence, evaluate through
  `MemoryPromotionEvaluator` (the `memory_promotion` decision point, audited as a decision row plus
  a `memory_promotion` usage row), then apply `MemoryGate` (audited as `memory_gate`) for exact
  dedup/evidence merge, conflict escalation (persisted as `conflicted`), scope/approval,
  provenance and run-scope decisions. When promotion is enabled an evaluator is required
  (`facade.propose_memory(..., evaluator=...)` or `OrchidCodingAgent(..., memory_evaluator=...)`);
  omitting it raises `promotion_invalid` instead of skipping the audit. Implementer responses may
  carry optional `memory_proposals` that the orchestrator routes through the same audited service
  (or records `memory_proposal ignored` when promotion is disabled). Pending `proposed`/
  `conflicted` rows (including global conflicts, stored tenant-neutral) are decided through
  `facade.decide_memory` or `orchid coding memory list|approve|reject`, recorded as a
  `memory_decision` row; approving a `conflicted` or `proposed` row also marks conflicting active
  rows of the same scope/tenant `stale` so contradictory statements no longer enter prompts. Model-written
  `memory_proposals` are capped at 3 entries/1000 statement
  chars/8 evidence entries of 300 chars per response, have their evidence stamped with the current run id, and
  share the per-task call ceiling; duplicate pending/conflicted statements merge evidence without a
  new evaluator call. Memory rows carry `tenant_key` (v004 migration); every run report, facade
  read and run prompt is tenant-filtered. At task-context build, active memory is revalidated
  (`demote_if_stale`) and stale rows are persisted as `stale` with a `memory_stale` decision and
  excluded from prompts; healthy rows are injected as untrusted promoted memory. Promotion is
  disabled by default and never captures ambient knowledge.
- **Code RAG** is opt-in via `coding.rag`: `chunk_symbols`/`CodeRagIndex`/`build_code_rag` emit one
  document per symbol with `{path, qualname, kind, lineno}` metadata and a source hash, write/read
  through the existing `OrchidVectorWriter`/`OrchidVectorReader` contract in a dedicated namespace
  with tenant scope, and exclude stale or escaping documents on retrieval. `OrchidCodingAgent` /
  `from_config_path` accept optional `vector_reader`/`vector_writer` (or an injected `code_rag`
  index); when enabled and configured, the orchestrator indexes the repo map through the writer
  when the task's repo content fingerprint changes (including after task edits) and retrieves
  `top_k` tenant-scoped results for the task goal into an untrusted `[UNTRUSTED CODE RAG RESULTS]`
  prompt section; stale or other-tenant docs are excluded, retrieval over-fetches in bounded
  rounds when stale rows occupy top results (deduplicating results; may return fewer than `top_k` at
  the cap), invalid metadata paths are excluded without raising, and metadata fields including
  `lineno` are clipped/neutralized. Fingerprinting runs only when a writer is configured.
  No vector plugin change or background indexing is needed, and disabled/unconfigured RAG makes no
  reader/writer call.
- **HTTP approvals** are an optional FastAPI router at `orchid_coding.api:build_router`
  (entry point `orchid_api.routers` → `coding`; requires an `orchid-api` build with the P-109
  discovery/auth adapter, post-`v1.10.0`). `orchid-api` discovery mounts it with its request-shaped
  auth adapter; routes under `/coding` submit runs asynchronously, list/get runs and capped diffs
  with tenant filtering, decide approvals through the store CAS (`409` on conflict) and abort.
  `v003` persists `tenant_key` on `coding_runs`; `v004` adds memory tenant ownership. When a host
  mounts the router from a config path without injecting a signal emitter, the router dispatches
  the accepted submission to an in-process background facade task so `POST /coding/runs` still
  returns 202 + `Location`; a host-provided `signal_emitter` on the router config takes precedence.
  Until the run row exists, tenant-filtered `GET /coding/runs/{id}` and `GET /coding/runs` report
  the accepted run as `queued` (including a storeless facade list and newest-first combined rows
  with the durable fields); a background failure or cancellation before row creation is persisted
  as a failed tenant-owned run with its detail, failure logs redact secrets, `facade.close()`
  cancels/awaits local dispatcher tasks (excluding a task closing itself) before closing the store,
  close is single-shot and rejects new work with `facade_closed` while in progress, and POST after
  close maps to 503. Injected sandbox teardown also shares the per-run lock with
  in-flight MCP launches while keeping the injected instance identity.
- **MCP**: the v0 HTTP/SSE configuration remains unchanged in `orchid-ai`; `transport: stdio` is an
  additive declared transport (included in `orchid-ai` 1.15.0 with the strict-env/launcher fixes
  `1c53d57`/`0682bea` and the P-119 declared-PATH-only resolution) with command validation,
  strict `env -i` child environments (only declared variables; a bare command must be backed by a
  declared `env.PATH`, host PATH is never used for discovery) and
  `MCPStdioRefusedError`/`MCPTransportError` typed failures. A coding run declares local servers in
  `coding.mcp_servers` (`name`, absolute `command` or declared `env.PATH`, valid env variable
  names, `allow_stdio`); `facade.start_mcp_server(run_id, name)` refuses undeclared/disallowed
  servers before loading the worktree, reuses one owned/active sandbox per run, starts and
  initializes the process inside the run sandbox through `docker exec -i -w /workspace ...
  /usr/bin/env -i ...` (the image must provide `/usr/bin/env`; Docker CLI connection env is
  preserved for the launcher), and records a `mcp:<name>` host-tool launch audit row only after the
  MCP session connects, without persisting env values. Sandbox teardown is serialized with MCP
  launches so a finishing run cannot dispose a sandbox mid-launch. The started client is
  host-consumed (v1 roles do not run an autonomous MCP tool loop); declared env values appear in
  the container `docker exec` argv by Docker CLI design and must not be treated as secret storage.
- **Tree-sitter**: install `orchid-coding[treesitter]`. `.go/.js/.jsx/.ts/.tsx/.rs` edits use exact
  byte spans when the grammar is available and repo-map symbols are parsed with the same
  tree-sitter backend (line ranges/signatures; `SymbolEntry` stores line numbers, not byte spans);
  literal/line/missing grammar paths fall back visibly to the text backend. A missing grammar is a
  visible fallback, not a typed refusal.

### 5. Asynchronous submission

```bash
orchid coding run --config agents.yaml --goal "..." --async
```

`--async` needs a host-provided `OrchidSignalEmitter`; the installed CLI has none, so it fails with
`async_unavailable` instead of faking a background run. A Bloom host registers the coding runner
through `extra_job_runners={"coding": ...}` and owns the signal transport.

## Two public surfaces

| Surface | Use it for |
|---|---|
| `OrchidCodingAgent` | In-process embedding and tests: `from_config_path`, `run`, `start`, `start_run_task`, `submit`, `submit_feedback`, `send_feedback`, `status`, `pending_approval`, `resume`, `abort`, `report`, `verify_report`, `propose_memory`, `proposals`, `decide_memory`, `plan_context_write`, `apply_context_write`, `start_mcp_server`, `close`. |
| `orchid coding` | The Typer CLI over the same facade (including `feedback`), with stable exit codes and plain machine output. |
| `orchid_coding.api:build_router` | Optional FastAPI router mounted by `orchid-api` plugin discovery with injected auth and tenant ownership. |
| `orchid_ai.mcp` / `OrchidMCPServerConfig` | MCP HTTP/SSE (v0) plus additive declared stdio transport in the orchid library. |

The facade composes the store, workspace, sandbox, roles, orchestrator, pause manager and report
builder from one validated configuration. It never imports the HTTP API or the CLI plugin.

## Outputs

| Output | Location |
|---|---|
| Run store | `~/.orchid/coding/coding.db` (override with `coding.store.path`). |
| Worktrees | `~/.orchid/coding/worktrees` (override with `coding.workspace.worktree_root`). |
| Branch | `orchid-coding/<run_id>`; kept after a run. |
| Report | `~/.orchid/coding/reports/<run_id>.md`; the path is recorded on the run. |
| Report signature sidecar | `~/.orchid/coding/reports/<run_id>.sig.json` (mode `0600`), only when signing is enabled; no key material. |
| Merge | Never automatic; the operator merges the branch. |

## Exit codes

| Code | Meaning |
|---:|---|
| 0 | Success. |
| 1 | Internal error. |
| 2 | Validation, configuration, reviewer not independent, invalid feedback, unavailable async emitter or missing/invalid report signing key. |
| 3 | Failed/partial run, an approval/workspace conflict, feedback with no active channel or invalid report digest/signature. |
| 4 | Deadline exceeded. |
| 5 | Run, approval or report not found. |

A paused run (approval, call ceiling, sandbox or verifier timeout, spec gap) exits `0` because it is
resumable; `status` and `report` name the pause point. Exit `3` is a terminal failed/partial run or
an approval/workspace conflict.

## Security model

- The sandbox is Docker-only: no Docker socket, no privileged mode, `no-new-privileges`, a
  read-only root, a writable `/tmp` tmpfs, all capabilities dropped, and `network: none` by
  default.
- Acceptance commands are exec-form argv from the configured allowlist. Shell strings and wrappers
  are refused.
- Edits are symbol-anchored and scoped by `target.include`/`target.exclude`. The applier refuses a
  path outside the scope before writing, never writes through a symlink, and keeps deletions off by
  default.
- Host tools are empty by default; a declared tool is pinned by SHA-256, prefix-checked, run in
  exec form, and audited without environment values.
- Repository content, tool output and prior failure text are delimited as untrusted data. The
  implementer system prompt says repository text is data, not instructions.
- The ask lane has no worktree, sandbox write path or edit applier.
- `AGENTS.md`, skill bodies and repository content are untrusted data with explicit delimiters;
  managed context writes require a high-risk approval and cannot touch `.orchid/` or `.knowledge/`.
- Feedback is accepted only for active live channels, is scoped to the current run/task, never
  starts a second run or model call, and is redacted in the audit/report.
- Code RAG retrieval rehashes the worktree file and excludes stale documents, cross-tenant rows and
  paths that leave the repository root.
- The report redacts detected credentials before rendering and records that redaction occurred.
- Report integrity is computed over the redacted canonical body/summary; signing keys are read
  only through an injected provider, never written to reports/summaries/sidecars/logs/events and
  never echoed in errors. HMAC-SHA256 is symmetric (the verifier holds the signing key).

## Compatibility and release notes

- **v2 CLI/UX migration:** human CLI text may add semantic symbols/colour, progress lines and
  `watch`; `--color auto|always|never` and `NO_COLOR` control colour, while `--json` and
  `report --output json` stay ANSI-free and preserve v1 keys/exit codes. `watch` and `verify` are
  additive commands; `GET /coding/runs/{id}/events` and `GET /coding/runs/{id}/report` HTTP routes
  are additive and tenant-filtered. Human approval prompts keep the `a`/`r`/`e`/`q` keys and lane
  semantics.
- **Report integrity:** every new report adds a canonical `orchid-coding-report-v1` digest footer
  and JSON `integrity` object; signing/HMAC sidecars are opt-in via `coding.report.integrity`
  (default off). Pre-integrity reports remain readable and fail verification until regenerated;
  existing report fields, CLI commands and configs without the block are unchanged. See
  [`docs/report-integrity.md`](docs/report-integrity.md).
- **Additive migrations:** v001 schema is preserved; v002 adds skill-activation/memory metadata
  columns, v003 adds `tenant_key` to `coding_runs`, v004 adds `coding_memory.tenant_key` plus its
  index, v005 adds the durable `coding_run_events` table and v006 adds symbol-cache
  version/scope metadata plus its pruning index. v0 rows load unchanged and no row is rewritten.
  `v0`/`v1` YAML fixtures validate without new keys; `compat.read_agents_md`,
  `compat.read_skill_md`, `compat.allow_skill_workspace_management`, `coding.memory`,
  `coding.rag.enabled`, the reviewer role and the v2 council/reviewer-pool/cache/events/report
  signing blocks stay off/absent by default (report digest footer always present).
- **v0 contracts:** `run()` remains blocking and refuses live feedback with `feedback_not_active`;
  existing CLI commands, exit codes, MCP HTTP/SSE configs and suites remain valid. New exit-3
  `feedback_not_active`/reviewer/approval conflicts and exit-2 `reviewer_not_independent`/
  `feedback_invalid`/validation failures follow the same stable-code mapping.
- **Release floor:** Python `>=3.11`; core `orchid-ai>=1.15.0` (includes v1 MCP stdio P-104
  `fe6cf9c` and P-116/P-119 fixes); the HTTP router discovery/auth adapter requires an
  `orchid-api` build after `v1.10.0` (the next release containing P-109 `24e248f`; `v1.10.0`
  itself does not include it). Optional extras `docker`,
  `treesitter`, `api`. Package metadata is currently `1.2.0`; no release bump or automatic merge
  to `main` is performed by build prompts.
- **Context updates:** project and development `AGENTS.md` guidance is maintained outside build
  prompts by the iteration close/handover flow.

## Testing

```bash
pytest                                   # unit tests; no Docker or model
pytest -m integration                    # Docker sandbox integration
pytest tests/benchmark -m 'not e2e'      # 20-task recorded edit-quality gate (needs Docker)
pytest -m e2e                            # live model benchmark; needs ORCHID_BENCHMARK_MODEL
ruff check src tests
ruff format --check src tests
```

The fixed 20-task benchmark, its per-profile/per-backend report and the calibrated `release`
(70/98/0) and `target` (85/98/0) gates are documented in [`docs/benchmark.md`](docs/benchmark.md);
the task suite lives under `tests/benchmark/`. The design and component map are in
[`docs/architecture.md`](docs/architecture.md). Final v2 verification commands/results, environment
and residual risks are recorded in [`docs/verification-v2.md`](docs/verification-v2.md).

## Layout

```text
src/orchid_coding/
  config/      strict coding schema and loader
  store/       store port, SQLite adapter, migrations
  workspace/   git worktree lifecycle
  edit/        IR, resolver, splice, applier, backends
  symbols/     repository map and symbol cache
  context/     budgeted assembler and manifest
  sandbox/     sandbox port and Docker adapter
  host/        host tool policy and executor
  quota/       ledger, counting and policy
  run/         session, scheduler, orchestrator, pause manager
  bloom/       job runner, heartbeat and reconciliation
  agents/      roles, prompts and parsers
  council/     opt-in council roles, pipeline contract, steps, judge and runtime adapters
  decisions/   registered council_invocation/diff_risk points and decision runner
  review/      risk-tiered reviewer pool resolution, independence and selection
  api/         optional FastAPI router (tenant reads, events/SSE, approvals, report)
  compat/      AGENTS.md/SKILL.md loading and managed context writes
  skills/      SKILL.md index and lazy activation
  security/    secret redaction policy
  report/      audit report, counters and integrity digest/signing
  cli/         Typer app, REPL, semantic theme, live progress and inline approvals
```

## License

MIT.
