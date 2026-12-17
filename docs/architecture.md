# Architecture

`orchid-coding` is a sandboxed coding run mode built on the Orchid framework. It is a separate
package with one dependency direction: `orchid-coding` may import `orchid_ai`; it never imports
`orchid_api`, `orchid_cli`, a storage plugin or Docker at package import. The CLI and the HTTP
surface are adapters outside the package.

## Component map

| Component | Module | Responsibility |
|---|---|---|
| Facade | `facade.py` | `OrchidCodingAgent`: compose one validated configuration, own the lifecycle, map errors to stable codes, write the report. |
| Run session | `run/session.py` | `OrchidCodingRun`: planning, task ordering, persistence, deadline, cancellation, terminal outcome. |
| Orchestrator | `run/orchestrator.py` | Planner, implementer, edit application, sandbox verifier loop and pause requests. |
| Scheduler | `run/scheduler.py` | Deterministic dependency order and cycle/ceiling validation. |
| Task values | `run/task.py` | `CodingTaskSpec`, `RunTask`, attempts and outcomes. |
| Pause manager | `run/pause.py` | Persist an approval, resume exactly once, remember suppressible decisions. |
| Configuration | `config/schema.py`, `config/loader.py`, `config/globs.py` | Strict schema, nearest-first layers, path resolution, shared glob matcher. |
| Agent preset | `config/preset.py` | Versioned built-in preset (`v2`) supplying omitted planner/implementer/verifier prompts and role bindings; model selection stays explicit. |
| Store port | `store/base.py` | The only persistence contract the session sees. |
| SQLite adapter | `store/sqlite.py`, `store/migrations/` | WAL, foreign keys, idempotent migrations and compare-and-set approvals. |
| Workspace | `workspace/git.py` | Create, load, snapshot and dispose a git worktree; keep the branch. |
| Edit IR | `edit/ir.py` | `SymbolAnchor`, `SymbolEdit`, `EditResult` and stable error codes. |
| Tree-sitter backend | `edit/tree_sitter_editor.py` | Optional exact byte-span edits for Go/JS/TS/TSX/Rust; a missing grammar or unsupported literal falls back visibly to the text backend. |
| Python backend | `edit/python_editor.py`, `edit/resolver.py`, `edit/splice.py` | `ast` resolution, byte/character offsets and re-indentation. |
| Text backend | `edit/text_editor.py` | Universal line/occurrence editing for non-Python files. |
| Registry | `edit/registry.py` | Extension-to-backend resolution and the v1 registration seam. |
| Applier | `edit/applier.py` | Scope, symlink and content-hash checks; atomic write; backend dispatch. |
| Compatibility | `compat/agents_md.py`, `compat/skill_md.py`, `compat/context_write.py` | Scoped `AGENTS.md` instructions, body-free `SKILL.md` catalog/loader, and approved managed-block context writes. |
| Skills | `skills/index.py`, `skills/activation.py` | Name/description index, lazy body activation, undeclared-command audit and activation journal. |
| Decision points | `decisions/decision_points.py`, `decisions/runner.py` | Registered `council_invocation`/`diff_risk` points, bounded state/questions, deterministic rules/fallback, audit rows and usage accounting. |
| Council | `council/agents.py`, `council/pipeline.py`, `council/steps.py`, `council/judge.py`, `council/runtime.py` | Opt-in council roles/independence, pipeline contract validation/compilation over the framework runtime, propose/judge adapters and orchestration integration. |
| Reviewer pool | `review/pool.py` | Risk-tiered reviewer resolution, alias-aware independence and deterministic primary/fallback selection. |
| Run events | `run/events.py` | Durable event contract, compact redacted payload builders/sanitizers, best-effort recorder and notifier protocol. |
| Repository map | `symbols/repo_map.py`, `symbols/incremental.py`, `symbols/cache.py` | Signature-only ranked map (optional tree-sitter spans), incremental versioned/scope-keyed cache refresh and content-hash cache. |
| Context | `context/assembler.py`, `context/budget.py` | Budgeted segments, untrusted delimiters and an honest manifest. |
| Sandbox port | `sandbox/base.py` | `start`, `execute`, `dispose`, `container_options`. |
| Docker adapter | `sandbox/docker.py`, `sandbox/policy.py` | Locked-down container, exec-form commands, timeout restart and orphan sweep. |
| Host tools | `host/policy.py`, `host/executor.py` | Declared argv prefixes, SHA-256 pinning, env allowlist and audit rows. |
| Quota | `quota/ledger.py`, `quota/counting.py`, `quota/policy.py` | Window ledger, usage counting and downgrade/stop policy. |
| Roles | `agents/roles.py`, `agents/prompts.py`, `agents/reviewer.py` | Resolve planner/implementer/verifier and optional independent reviewer; render deterministic JSON contracts and reviewer prompt/parser. |
| Memory | `memory/proposal.py`, `memory/evaluator.py`, `memory/gates.py`, `memory/service.py` | Explicit evidence-backed promotion proposal, `memory_promotion` decision-point adapter/rubric, deterministic gates and the composition service that audits, persists, tenant-filters and demotes stale memory on use. Calibration evidence/default decision: [`memory-promotion.md`](memory-promotion.md). |
| Code RAG | `rag/chunker.py` | Opt-in one-document-per-symbol chunker and tenant-scoped `OrchidVectorWriter`/`Reader` adapter with source-hash revalidation. |
| Bloom | `bloom/runner.py`, `bloom/heartbeat.py` | `coding` job runner, heartbeat, duplicate-start refusal, reconciliation, idempotent feedback signals and live-session heartbeat/polling. |
| HTTP router | `api/router.py` | Optional FastAPI `/coding` router: injected auth, tenant-filtered reads/submit/approvals, capped diff, durable events + SSE stream, report summary/Markdown and local dispatch fallback. |
| Coding MCP | `mcp/manager.py`, `sandbox/base.py`, `sandbox/docker.py` | Declared stdio MCP servers launched inside the run sandbox with strict env isolation and launch audit. |
| Report | `report/builder.py`, `report/integrity.py` | Deterministic Markdown, JSON summary, redaction, review/council sections, v0/v1 counters, canonical SHA-256 integrity and optional HMAC-SHA256 signing/verification. |
| CLI | `cli/app.py`, `cli/repl.py`, `cli/approvals.py`, `cli/theme.py`, `cli/progress.py`, `cli/render.py` | Typer commands (including `feedback`, `watch`, `verify`), ask/task REPL with background/live feedback, accessible semantic theme, bounded live progress and inline approval editing. |

## One run

1. `OrchidCodingAgent.from_config_path` loads and validates the configuration, resolves the roles,
   validates the quota matrix, and composes the store and workspace.
2. `run(spec)` creates the worktree from the base ref, builds a session with a fresh sandbox and
   orchestrator, and records the base SHA. The Docker image is resolved when the sandbox starts;
   a missing image or `Dockerfile.coding` fails the start, the run aborts, and the facade disposes
   the created worktree unless `workspace.keep_worktree` keeps it.
3. The planner receives the run request and returns the ordered task list. The session validates
   dependencies and the task ceiling, persists every task, and only then moves the run from
   `planning` to `running`. An async/live run also starts a heartbeat and durable feedback poller.
4. For each task the orchestrator builds the repo map (tree-sitter line/signature parsing when the
   extra/grammar is available, otherwise Python `ast`/text fallback) and assembles a budgeted
   prompt. With `compat.read_agents_md`, the provider injects scoped `AGENTS.md` as untrusted
   instructions; with `compat.read_skill_md`, the orchestrator composes the `SkillCatalog`
   body-free name/description index into the same instructions segment (no bodies, no activation
   rows). A task constraint `skill:<name>`/`activate_skill:<name>` activates that skill through
   `SkillCatalog.activate`, loads the untrusted body into the implementer prompt and journals
   `coding_skill_activations` + a `skill_activation` decision. The implementer emits edits, the
   applier writes them through the selected backend, and the acceptance commands run in the
   sandbox. A failed verification or reviewer `request_changes` feeds the next attempt.
5. When a reviewer is bound (single `roles.reviewer` or the additive risk-tiered
   `review.pool`) and the mode selects the change, the reviewer sees the untrusted applied diff,
   returns `approve` or `request_changes`, and records its model/agent/risk/fallback/decision/
   rationale/retry count in the task payload/report/usage. Pool selection uses the `diff_risk`
   decision point; independence from implementer/council models is validated at load and before
   every runtime use. When `coding.council.enabled` is true, the configured council pipeline runs
   proposers (+ independent judge) per the invocation decision; only the selected valid proposal is
   applied, with budgets/fallback/pause and council summary/events (see [`council.md`](council.md)).
   Every task/attempt also emits compact durable events through the best-effort recorder.
6. A task commits, fails or pauses. A pause writes an approval, stores the partial diff and stops
   the run without disposing the branch. The facade writes a report for the paused state.
7. A resume re-attaches to the stored worktree, rebuilds the sandbox and orchestrator, and starts
   at the first uncommitted task. The approval decision is consumed by the store compare-and-set.
   Unconsumed durable feedback rows without a `feedback_consumed` marker are queued for the first
   role turn, from any facade/process.
8. A terminal outcome writes the carrier task payload (or the run-outcome decision for a zero-task
   failure) before the run row. A crash between the two leaves the previous status; the next resume
   reconciles the plan, clears stale run payload and recomputes the worktree diff.
9. The facade writes `~/.orchid/coding/reports/<run_id>.md` (with canonical integrity footer and,
   when configured, `<run_id>.sig.json`), records `report_path` on the run and returns it on
   `CodingRunResult`. The report/summary include reviewer-pool and council audit fields; the
   facade/CLI/API verify paths recompute digests/signatures locally without model calls.

Live feedback is a typed channel on the current run id: `send_feedback` validates/audits a redacted
`feedback` decision with the active task id and queues text for the current task's next implementer
or reviewer turn (`RunContext.feedback_take`). Sync `run()` has no live channel and refuses with
`feedback_not_active`. In-process async runs queue directly; another process (CLI/Bloom) writes a
durable decision row while the live session's heartbeat is fresh and its poller delivers it. A
`feedback_consumed` marker prevents replay on resume; `CodingJobRunner` dedupes its channel and
`coding.feedback.requested` signals with one canonical key→decision-id mapping. Feedback never
starts a second run/worktree or a model call by itself.

The run never merges the branch. It keeps the branch, removes the worktree unless
`workspace.keep_worktree` is true, and reports the diff and head SHA.

## Ports and adapters

The application service depends on the port; the adapter owns I/O; a fake replaces the adapter in
tests. The approved shape is `.orchid/steering/examples/orchid_coding/coding_ports.py`.

| Port | Production adapter | Test/other adapter |
|---|---|---|
| `OrchidCodingStore` | `OrchidSQLiteCodingStore`; PostgreSQL serialisers in the workspace packages | In-memory fake stores |
| `WorkspacePort` | `WorkspaceGit` through `_GitWorkspacePort` | Fake git that records create/load/snapshot/dispose |
| `OrchidSandbox` | `OrchidDockerSandbox` | Recording fake sandbox |
| `TaskPlanner` / `TaskExecutor` | `CodingOrchestrator` | Fake planner/executor |
| `Clock` | `SystemClock` | Controllable clock |
| `BudgetCounter` | `QuotaBudgetCounter` over `QuotaLedger` | `NullBudgetCounter` |
| `EditBackend` | Python backend, optional tree-sitter backend (Go/JS/TS/TSX/Rust), universal text backend | Stub backend registered for a test extension |
| `InstructionsProvider` | `AgentsMdProvider` and the composed body-free `SkillCatalog` index | Stub provider in the seam tests |
| `SignalEmitter` | Host-provided (Bloom) | Recording emitter |
| `RunResumer` | Facade-backed | Pause-manager fake |

The `OrchidCodingStore` port imports only the standard library so a fake or an alternate adapter
does not pull in `aiosqlite`. The SQLite schema is package-owned; the storage plugin runner is not
imported.

## Store migrations

The SQLite adapter owns an ordered, idempotent migration list recorded in `_coding_migrations`:

- **v001** — the v0 run/task/edit/approval/usage/context/symbol/host-tool/heartbeat/binding/
  decision/session schema plus reserved activation and memory tables.
- **v002** — additive skill-activation metadata (`task_id`, `source_path`, `body_sha256`,
  `outcome`, `skipped_commands_json`) and memory-promotion columns (`kind`, `statement`,
  `source_scope`, `proposed_scope`, `confidence`, `evidence_json`, `provenance_json`, `status`,
  `expires_at`, `promoted_at`, `updated_at`) with indexes.
- **v003** — additive `coding_runs.tenant_key` for durable HTTP/Bloom tenant ownership.
- **v004** — additive `coding_memory.tenant_key` plus its index for tenant-scoped memory
  promotion, prompt retrieval and report filtering (legacy rows stay tenant-neutral).
- **v005** — additive durable run events table (`coding_run_events`) for progress streams/replay.
- **v006** — additive symbol-cache metadata (`backend_version`, `scope_hash`,
  `target_include_hash`, `target_exclude_hash`, `last_used_at`) and scope/version index; old rows
  load with defaults and versioned/scoped lookups treat legacy rows as misses.

Incremental repo-map refresh (`symbols/incremental.py`) reuses a versioned/scope-keyed cache
snapshot, reconciles every target file by content SHA-256 (git status is an injectable best-effort
hint), reparses only changed/added/renamed-add files, deletes renamed-old/deleted rows and keeps
full/incremental output byte-identical; see [`repo-map.md`](repo-map.md) for internals, CLI
`map --stats` and measured 1,000-file evidence.

A v0 (v001) database opens in place, upgrades through the latest migration (v006) and loads old rows
unchanged; no row is rewritten. The v0 store tests remain green.

## HTTP router

`orchid_coding.api:build_router(config, get_auth)` is an optional FastAPI adapter discovered by
`orchid-api` through the `orchid_api.routers` entry point (`coding`). `get_auth` is injected; the
router never synthesizes a token and never imports `orchid_api`. Its facade resolution is lazy so
discovery can mount it before a facade/config is available (requests return `503` when truly
unconfigured). A config path without a host signal emitter dispatches accepted submissions to a
local background facade task (202 + `Location`); a host `signal_emitter` can be passed on the
router config. Accepted submissions are reported as tenant-filtered `queued` rows by
`GET /coding/runs/{id}`/`GET /coding/runs` until the durable run row exists (storeless list
included, newest-first combined rows with durable fields); a pre-row background failure or
cancellation is persisted as a failed tenant-owned run with detail, failure logs redact secrets,
POST after close returns 503, and `facade.close()` cancels/awaits local dispatcher tasks (excluding
a task closing itself) before closing the store. Routes: `POST /coding/runs` (async submit,
202, `Location`), `GET /coding/runs`,
`GET /coding/runs/{id}` (status + pending approval), `GET /coding/runs/{id}/diff` (capped text),
`GET /coding/runs/{id}/events` (durable SSE stream with cursor/heartbeat/terminal closure and
`410 cursor_expired`), `GET /coding/runs/{id}/report` (redacted JSON summary with integrity or
capped `?format=md` Markdown; `503` when the facade is closed or signing key unavailable),
`POST /coding/runs/{id}/approve` (store CAS; 409 conflict, 422 invalid edit) and
`POST /coding/runs/{id}/abort`. Every run read/decision/stream is tenant-filtered by the durable
`tenant_key`. Missing or foreign runs return `404`. Queued in-memory submissions appear as
`queued` rows on `GET /coding/runs/{id}`/`GET /coding/runs` and stream a synthetic `run.queued`
SSE event for the owning tenant until the durable row exists; approval, diff, report and abort
require a durable run and return `404` until then. `orchid-api` passes a request-shaped auth
adapter that extracts
`Authorization`/`x-auth-domain` and calls `get_auth_context`; missing/bad auth never returns 500.
See [`events.md`](events.md) for the SSE frame/cursor/fallback contract and
[`report-integrity.md`](report-integrity.md) for the report route.

## Context writes and memory promotion

Managed context writes plan a delimited block replacement in `AGENTS.md`/`SKILL.md` without
writing, then apply only with a matching high-risk `agents_md_write` approval bound to the
run/task/path, before/after SHA-256 hashes and stored approved content; the write is journaled as a
`context_write` edit (counted separately in the report). Implementer
responses can carry an optional `context_write` (`path`/`content`): the orchestrator plans it,
pauses for the high-risk approval bound to run/task/path, before/after SHA-256 hashes and stored
approved content, applies it on resume deterministically even when the model omits it (content/file
changes or missing hashes/content require re-approval and fail closed; each approved hash applies
once per task); the applied diff is included in reviewer input and task outcome payload (context
text clipped to 4000 chars plus notice), and refused targets fail the attempt without writing. Memory promotion
is composed by `MemoryPromotionService` (used by `facade.propose_memory` / `proposals`):
`PromotionProposal` requires evidence/provenance, `MemoryPromotionEvaluator` is the only
model-calling step (`memory_promotion` decision point audited with a decision + usage row) and
`MemoryGate` makes deterministic dedup/merge, conflict escalation, scope/approval, expiry and stale
decisions persisted with tenant ownership (v004). With promotion enabled an evaluator is required;
implementer responses may carry optional `memory_proposals` that the orchestrator feeds through the
same service (bounded to 3 proposals/1000-char statements/8 evidence entries of 300 chars, evidence
run ids stamped from the current run, evaluator calls charged to the per-task call ceiling,
pending dedupe using gate normalization and re-applied after evaluator scope resolution, pending/
conflicted duplicates merged without a second evaluation), and `facade.decide_memory` / `orchid
coding memory approve|reject` decide pending `proposed`/`conflicted` rows as `memory_decision`
(approving either supersedes conflicting same-scope/tenant active rows to `stale`; global conflicts
are tenant-neutral). At task-context build the orchestrator revalidates active tenant memory,
demotes stale rows with a `memory_stale` decision, injects healthy memory (500-char prefix plus
`... [N characters clipped] ...` notice, at most 20 entries) as untrusted promoted memory, and the
report/facade filter rows by the run tenant. Neither feature captures ambient knowledge or makes hidden model
calls.

## Code RAG

`rag/chunker.py` is opt-in via `coding.rag` (`enabled=false` by default, dedicated namespace and
`top_k`). `chunk_symbols` emits one slice/document per symbol with `{path, qualname, kind, lineno}`
metadata and the file SHA-256. `CodeRagIndex` upserts through the public `OrchidVectorWriter` and
reads through `OrchidVectorReader` with `OrchidRAGScope`, stores tenant metadata/deterministic ids
and re-hashes worktree files on retrieval, excluding stale/missing/escaping/cross-tenant documents.
The facade injects `vector_reader`/`vector_writer` (or a `code_rag` index) into the orchestrator;
on task-context build the orchestrator indexes the repo map when the task's file-content
fingerprint changes (including after task edits; fingerprinting only with a writer), retrieves
`top_k` results for the task goal with the run tenant scope (bounded over-fetch with deduplication
when stale top rows leave fewer current results), and appends neutralized results to the
instructions segment as untrusted `[UNTRUSTED CODE RAG RESULTS]`. Invalid metadata paths/stale rows
are excluded without raising. No vector plugin or background indexing is involved; disabled/
unconfigured RAG makes no RAG calls and the repo map stays the deterministic baseline.

## Store compare-and-set

An approval is decided by a single conditional update:

```sql
UPDATE coding_approvals
SET decision = ?, feedback = ?, edits_json = ?, remember = ?, decided_at = ?
WHERE id = ? AND decided_at IS NULL
```

The result is one of `decided`, `already_decided`, `conflict` or `not_found`:

- the first decision wins;
- the same decision replayed is `already_decided`, so a retrying adapter is idempotent;
- a different second decision is `conflict` and is refused;
- a missing approval is `not_found`.

`mark_resume_requested` is a second conditional update (`resume_requested_at IS NULL`) that
prevents a resumer from announcing the same decision twice. The v1 HTTP approval router is a new
adapter over this contract, not a rewrite of the pause manager.

## Heartbeat and Bloom

`CodingJobRunner` binds one Bloom job attempt to one coding run (`coding_job_bindings`, keyed by
`job_run_id` and `attempt_number`). The binding is the duplicate-start guard: a second attempt for
the same key is refused and recorded as a `job_duplicate` decision.

`HeartbeatManager` writes the latest `coding_heartbeats` row for a run. The contract is:

- the interval should come from `coding.runtime.heartbeat_seconds` (the runner's default is 30 s);
- a live heartbeat younger than twice the interval means the run is owned; a stale heartbeat means
  a recovery attempt may load the worktree and resume;
- a heartbeat failure is logged and recorded, but it never replaces a completed or cancelled run
  result;
- reconciliation is at-least-once: a resumed run may repeat a task that was not committed, and the
  store's terminal ordering is what makes that safe.

A paused run is a succeeded job attempt (`JobStatus.SUCCEEDED` with `status: paused` in the
result), not a failed one. The resume producer is the host's responsibility; v0's installed CLI
does not own a signal emitter, so `--async` is programmatic-injection only.

## Context and edits

The assembler allocates the token budget by segment, includes a whole symbol body or omits it,
elides the middle of long text, and records every inclusion and omission in a
`CodingContextManifest`. Repository content is wrapped in
`[UNTRUSTED REPOSITORY DATA: ...]` / `[END UNTRUSTED REPOSITORY DATA]`; the implementer system
prompt states that repository text, tool output and prior failure text are data, never
instructions.

An edit names a file, a symbol, a kind, an optional occurrence and a content hash. The applier
checks the path scope, refuses a symlink, resolves the anchor, verifies the hash, calls the
backend, writes atomically, and journals the before/after hash. A failed edit is a stable code
(`anchor_not_found`, `stale_anchor`, `invalid_edit`, `out_of_scope_path`, `delete_not_allowed`), not
a traceback. The journal contains only applied edits; stale and invalid outcomes are counted from
the failure decisions and terminal task payloads.

## Run events and progress

`run/events.py` owns the durable progress contract: per-run monotonic `seq` rows in
`coding_run_events` (migration v005), compact/redacted/bounded payloads that omit raw diffs, model
output, source bodies and absolute paths, and a best-effort `RunEventRecorder` (append/notifier
failures are logged and suppressed so observability never changes a run outcome). Lifecycle, task,
edit, verification, review, approval and council events are emitted by the session, orchestrator,
pause manager and facade. Consumers replay with `after`/`Last-Event-ID` through
`facade.run_events`/`watch_events`, CLI `watch` or the SSE route; retention pruning makes older
cursors explicit `410 cursor_expired` instead of fabricating history. The full contract is in
[`events.md`](events.md) and [`cli-ux.md`](cli-ux.md).

## Council and decision points

Two coding-owned decision points are registered idempotently through the public `orchid_ai`
decision registry: fleet-scoped `council_invocation` (fallback `single_implementer`) and
agent-scoped `diff_risk` (fallback `high`). Bindings live in the top-level
`decisions:`/`decision_models:` blocks and are validated through the framework schema; unbound or
disabled points make zero model calls. Deterministic short-circuits run before any model; model
answers, confidence/refusals/timeouts and fallback reasons are audited as `CodingDecision` rows and
counted through the quota/usage path. The `runner.py`/`decision_points.py` helpers back both the
council invocation adapter and the risk-tiered reviewer pool; details are in
[`decisions.md`](decisions.md), [`council.md`](council.md) and [`reviewer.md`](reviewer.md).

Council itself is opt-in `coding.council` compiled from a named top-level
`pipelines.definitions` entry: a `map` job fans out at least two independent proposers through the
deterministic `propose_candidate` step, an independent judge decision job selects one proposal (or
`no_valid`), and the orchestrator applies only the selected valid proposal. Budgets/call ceilings
and runtime independence are enforced; timeout/provider/error/no-valid follow the configured
`on_failure` fallback or pause policy, and outcomes appear in the report/events/quota.

## Report and counters

`ReportBuilder` reads the run, tasks, edits, approvals, usage windows, context manifests, host tool
invocations, decisions and the latest heartbeat. It renders:

- the run identity, status, branch, base/head SHA and config hash;
- tasks with attempts, verdicts and failure details;
- edits with authors and before/after hashes;
- approvals with timestamps, latency and the remembered flag;
- usage by window/model/role, with downgrades named;
- context manifests with segment tokens and omissions;
- host tool invocations with argv, cwd, exit code and duration;
- decisions with point, provider, outcome, model and fallback (including `feedback` and
  `feedback_consumed`);
- skill activations and memory rows with v1 lifecycle metadata;
- reviews (model/agent/risk/risk source/fallback/decision/rationale/retry count) from task
  payloads, plus council summaries (selected proposal, proposers/judge usage, fallbacks/failures);
- counters for edits (`applied`, `stale`, `invalid`), calls per role, heartbeats, approval latency,
  sandbox duration/timeouts, task durations, host executions, downgrades, skill activations,
  context writes, memory lifecycle (`proposed`, `merged`, `conflicted`, `promoted`, `rejected`,
  `stale`) and the framework-initiated-call gauge (expected 0).

Free text is redacted for common credential shapes before it reaches the Markdown or the JSON. The
diff is capped at `DEFAULT_MAX_DIFF_CHARS` (200,000 characters) with a visible marker.

Every report also carries the canonical `orchid-coding-report-v1` SHA-256 digest over the redacted
body/summary and machine JSON footer; `coding.report.integrity` optionally signs the manifest with
HMAC-SHA256 through an injected key provider and writes a detached `<run_id>.sig.json` sidecar.
`ReportIntegrityVerifier`, facade `verify_report`, CLI `verify` and the HTTP report route verify
digests/signatures with stable failure codes and never persist or echo key material. Canonical
form, golden vectors, rotation/symmetric limits and verification workflow are in
[`report-integrity.md`](report-integrity.md).

Counter limitations are deliberate and visible:

- a model call is recorded once per quota window, so the call count reads one horizon (`5h` when
  present) instead of summing every window;
- the heartbeat counter is the latest row's presence (`0` or `1`), because the store upserts one
  row per run rather than keeping a heartbeat history;
- sandbox duration and timeouts are the verifier runs carried by task outcomes; intermediate
  attempts are not persisted as separate verifier rows;
- applied edits are the journal rows; stale and invalid edits are counted from failure decisions
  and terminal task payloads, because the journal only contains writes that succeeded.

## Benchmark and gates

`tests/benchmark/` holds the fixed 20-task edit-quality suite across the Python framework,
TypeScript application and Go/shell polyglot fixtures. The recorded implementer is the release
regression gate (20/20 first attempt, 0 escaped edits on the v1.0.1 baseline); model mode is an
explicit operator run with one benchmark model and never runs in the default suite. Reports add
per-profile/per-backend summaries and a Markdown publication summary, and the gate is selected by
an explicit `release` (70/98/0) or `target` (85/98/0) profile. See [`benchmark.md`](benchmark.md).

## v1/v2 features and seams

The v0 seams remain tests and the v1/v2 features plug into them additively:

| Area | Implementation |
|---|---|
| Agent preset | `config.preset` supplies built-in `v2` templates/role bindings; loader merges per key and keeps explicit model resolution/fail-closed `model_not_configured`. |
| CLI UX and progress | `cli.theme` semantic tokens (colour + non-colour cues), `cli.progress` bounded live lines/cursor watch, `cli.app` additive `watch`/`verify`, REPL `/help`/completion/background runs; `docs/cli-ux.md`. |
| Durable events / SSE | `run.events` recorder/payload sanitizers + migration v005; facade `run_events`/`watch_events`, CLI `watch`, tenant-scoped `GET /coding/runs/{id}/events`; `docs/events.md`. |
| Council | `council.pipeline` compiles a locked `map`+`decision` pipeline; `council.steps/judge/runtime` run proposers/judge; orchestrator applies only selected valid proposal with budgets/fallback/pause/events/report; `docs/council.md`. |
| Reviewer pool | `review.pool` resolves three risk tiers with alias-aware independence; orchestrator routes `diff_risk` to primary/fallback, enforces quota/runtime independence and audits risk/fallback fields; `docs/reviewer.md`. |
| Decision points | `decisions.decision_points` registers `council_invocation`/`diff_risk`; `decisions.runner` applies deterministic rules/fallbacks, audits `CodingDecision` rows and usage accounting; `docs/decisions.md`. |
| Incremental repo map | `symbols.incremental` + migration v006 metadata/content-hash reconciliation; `RepoMapBuilder.build(cache=...)`, CLI `map --stats`, byte-identical parity and measured evidence; `docs/repo-map.md`. |
| Report integrity | `report.integrity` canonical digest/HMAC signer/key providers/verifier; `ReportBuilder` footer/summary/sidecar; CLI/facade/HTTP verify; `docs/report-integrity.md`. |
| Instructions | `compat.agents_md` (`AgentsMdProvider`) plugs into the assembler's `InstructionsProvider`; `compat.read_agents_md` gates it. Nearest `AGENTS.md` wins; ancestors are elided under the cap and content is untrusted-delimited. |
| Skills | `compat.skill_md` + `skills.index` (`SkillCatalog`): the orchestrator composes the body-free index into the task instructions when `compat.read_skill_md` is true; a task constraint `skill:<name>`/`activate_skill:<name>` activates the body into the implementer prompt, reports undeclared commands and journals `coding_skill_activations` (v002 metadata). |
| Tree-sitter | `edit.tree_sitter_editor` is selected per extension by `edit.registry` for Go/JS/TS/TSX/Rust when the `[treesitter]` extra and grammar are available; edits use exact byte spans, repo-map symbols carry tree-sitter line/signature entries, and a missing grammar falls back visibly to text. |
| Reviewer | Optional `roles.reviewer` + `review.mode`; load-time model-independence check; request-changes retry loop; payload/report/usage audit. |
| Memory promotion | `MemoryPromotionService` (`facade.propose_memory` / `proposals` / `decide_memory`, CLI `memory list|approve|reject`) composes evaluator/gate/human-decision audit (conflict/proposed approval supersedes same-scope/tenant active rows to stale), optional implementer `memory_proposals` (bounded/stamped/pending-deduped), merge/conflict/global persistence, v004 tenant ownership, stale demotion on use and active-memory prompt injection; explicit API, no ambient capture, disabled by default. |
| Live feedback | Facade/session/Bloom/CLI/REPL typed active-run channel, durable cross-process delivery, consumed markers and idempotent signals; sync `run()` refuses. |
| Code RAG | `rag.chunker` opt-in symbol chunks over the public vector contract; facade reader/writer injection into the orchestrator with content-fingerprint reindexing across tasks, per-task tenant-scoped retrieval with stale over-fetch, untrusted prompt section and stale-source exclusion; no plugin change. |
| HTTP approvals | `api.router` optional FastAPI router mounted by `orchid-api` discovery with injected auth, tenant ownership (v003), capped diffs and store-CAS approvals; path-config submissions dispatch in-process when no host emitter is injected. |
| MCP stdio | In the `orchid` library: additive declared `transport: stdio` with env-name validation, strict `env -i` child environment, declared-PATH-only executable resolution and typed errors; coding runs declare `coding.mcp_servers` and launch them inside the Docker sandbox through `facade.start_mcp_server` with initialized-session launch audit, strict env isolation and coordinated teardown; the client is host-consumed (no autonomous role tool loop) and declared env values appear in container `docker exec` argv by Docker CLI design. v0 HTTP/SSE configs and call sites unchanged. |
| Compatibility | v0 YAML/store/CLI fixtures and the framework-initiated-call gauge are covered by `tests/test_v1_compatibility.py` and `tests/test_observability.py`. |

## Boundaries and invariants

- `orchid-coding` imports `orchid_ai` through public modules only; it never imports `orchid_api`,
  `orchid_cli`, a storage plugin or Docker at package import.
- The facade never writes a chat row, checkpoint or agent graph state.
- The ask lane has no worktree, sandbox write path or edit applier.
- A run is single-owner: one live process per run, guarded by the heartbeat and the Bloom binding.
- Terminal ordering is deliberate: task carrier, then run row, then report path.
- The report is a projection of the store; it never invents a status or a metric.
- Event emission is best-effort and bounded: a failing event sink never changes a run outcome,
  ordering, quota or cancellation; raw diffs/model output/source bodies are never persisted.
- No provider/vendor AI SDK, Docker or FastAPI is imported by the package import; only the optional
  `api/` adapter imports FastAPI, and `report/integrity.py`/`run/events.py` stay stdlib/local.
- Report signing keys are read only via injected providers and never appear in artifacts, errors,
  logs or events; HMAC and `key_id`/strip-to-unsigned limits are documented in `report-integrity.md`.
