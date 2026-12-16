# orchid-coding — AI Context

## What This Package Is

`orchid-coding` is the sandboxed coding run mode of the Orchid framework. A run turns one goal into
an ordered task list, applies symbol-anchored edits to a git worktree, verifies acceptance commands
in a Docker sandbox and pauses for human approval at the risky moments. It keeps its own SQLite
store and writes an audit report; it never merges the branch.

This is a **separate repository**, published at
[`github.com/gadz82/orchid-coding`](https://github.com/gadz82/orchid-coding); the reviewed v0
snapshot is on `main`. The package depends only on `orchid-ai`; the CLI is a plugin of `orchid-cli`,
the optional HTTP router is discovered by `orchid-api` through `orchid_api.routers`, and the storage
plugins only gained additive coding fields.

## Boundaries

- `orchid-coding → orchid-ai` is the only dependency direction. Never import `orchid_api`,
  `orchid_cli`, `orchid_storage_*` or `docker` at package import.
- Docker is the optional `[docker]` extra; the sandbox adapter imports it lazily.
- The facade never writes a chat row, a checkpoint or agent graph state.
- The store is wrapped by `RedactingCodingStore` at the composition root; new writes must go through
  the facade/Bloom runner, not around the persistence boundary.
- Merging stays human: the run keeps `orchid-coding/<run_id>` and never merges to `main`.

## Layout

```text
src/orchid_coding/
  config/      strict coding schema and nearest-first loader
  store/       store port, SQLite adapter, migrations, redacting decorator
  workspace/   git worktree lifecycle
  compat/      scoped AGENTS.md/skill loaders and managed context-write plans
  skills/      body-free skill index, activation, undeclared-command checks
  edit/        IR, resolver, splice, applier, Python + text + optional tree-sitter backends
  symbols/     repository map and content-hash cache
  context/     budgeted assembler, untrusted delimiters, manifest
  sandbox/     sandbox port, Docker adapter (commands + stdio boundary), policy
  host/        declared host tools, hash pinning, audit executor
  quota/       ledger, usage counting, fallback policy
  run/         session, scheduler, orchestrator, pause manager, live feedback
  bloom/       coding job runner, heartbeat, reconciliation, feedback signals
  agents/      roles, strict prompts/parsers, independent reviewer
  memory/      proposals, evaluator, gates, service composition
  rag/         opt-in symbol chunker and tenant-scoped code RAG index
  api/         optional FastAPI router (`orchid_coding.api:build_router`)
  mcp/         declared stdio server manager and sandbox launch boundary
  report/      audit report, JSON summary, counters, redaction
  security/    shared secret detector
  cli/         Typer app, ask/task REPL, inline approvals, feedback/memory commands
```

## Commands

```bash
# From workspace-py/orchid-coding/ (own .venv):
.venv/bin/python -m pytest tests -x --no-cov
.venv/bin/python -m pytest tests -x -m integration    # Docker sandbox
.venv/bin/python -m pytest tests -x -m e2e            # needs ORCHID_BENCHMARK_MODEL
.venv/bin/ruff check src tests
.venv/bin/ruff format --check src tests
```

In a prompt worktree the editable install points at the integration checkout; use
`PYTHONPATH=src /path/to/orchid-coding/.venv/bin/python -m pytest ...` instead of a worktree
`.venv`.

The installed CLI is `orchid coding` (entry point `coding = orchid_coding.cli.app:app`). A quick
check is `orchid coding --help`; `orchid coding` with no subcommand starts the REPL in the launch
directory.

## Runtime outputs

| Output | Location |
|---|---|
| Store | `~/.orchid/coding/coding.db` (override `coding.store.path`) |
| Worktrees | `~/.orchid/coding/worktrees/<run_id>` |
| Reports | `~/.orchid/coding/reports/<run_id>.md` (next to a custom store path) |
| Branch | `orchid-coding/<run_id>`; kept after the run |
| Merge | Never automatic |

## Security invariants

- Docker only: no Docker socket, no privileged mode, `no-new-privileges`, read-only root, tmpfs
  `/tmp`, `cap_drop: ALL`, `network: none` by default.
- Acceptance commands are exec-form argv from the sandbox allowlist; no shell strings.
- Edits are symbol-anchored and scoped by `target.include`/`exclude`; the applier refuses a path
  outside the scope before writing and never writes through a symlink.
- Host tools are empty by default, SHA-256 pinned, prefix-checked, audited and never store env
  values.
- Repository content is untrusted data; the assembler delimits it and the system prompt says so.
- The ask lane has no worktree, sandbox write path or edit applier.
- Secrets are redacted before persistence by `RedactingCodingStore`, and again at report render.
- `agents_md_write` approvals bind run/task/path + before/after SHA-256 + approved content; content
  changes or file changes require re-approval, and stored hashes are authoritative.
- MCP stdio launches require absolute executables or declared `env.PATH`; the child gets only
  declared variables (`env -i`), the Docker CLI launcher keeps only connection env, and the launch
  audit is written after `warm_cache` initializes the session.

## v0 / v1 boundary

v0 ships the Python `ast` and universal text edit backends, SQLite/PostgreSQL store serialisers,
Docker sandbox, HITL/REPL, Bloom runner and reports. v1 ships additively (defaults off/absent):
directory-scoped `compat.read_agents_md` instructions, body-free `SKILL.md` index and explicit
`skill:<name>`/`activate_skill:<name>` task-constraint activation; optional tree-sitter backend
(`[treesitter]` extra); independent reviewer role with load/runtime model-independence checks and
request-changes retries; typed live feedback (facade/Bloom/CLI/REPL); explicit memory promotion
(evaluator/gate/service, tenant ownership migration v004, human `decide_memory`/CLI decisions,
bounded in-run `memory_proposals`, stale demotion and conflict supersede); opt-in code RAG
(`coding.rag`, injected `vector_reader`/`vector_writer`, content-fingerprint reindexing, stale
over-fetch); optional FastAPI router (`coding.api:build_router`, `orchid_api.routers` entry point,
queued async submission, store-CAS approvals, tenant filtering); managed context-write approval
pauses with hash/content-bound `agents_md_write` approvals applied deterministically on resume;
and declared MCP stdio servers launched in the Docker sandbox with strict env, declared-PATH-only
executables, initialized-session audit and coordinated teardown. The facade exposes
`propose_memory`, `proposals`, `decide_memory`, `plan_context_write`, `apply_context_write`,
`start_mcp_server`; the CLI adds `memory list|approve|reject`. `compat.read_skill_md=false` keeps
activation inert; v0 YAML/store/CLI/MCP HTTP-SSE contracts remain valid and migrations v001→v004
are additive.

## Docs and tests to read first

- `README.md` — install, quick start, exit codes, v0/v1 table.
- `docs/configuration.md` — every `coding:` key and default.
- `docs/architecture.md` — component map, ports/adapters, heartbeat, store CAS, v1 seams.
- `tests/conftest.py` and `tests/run/test_session.py` — the fake workspace/sandbox/store seams.
- `tests/benchmark/` — the three-profile benchmark gate and the live model mode.

## v1.0.x hardening

P-125 (`fix/orchid-coding-v1-hardening`, 2026-12-15) closed R-16..R-20: pending memory dedupe also
runs after evaluator scope resolution and reports `merged after evaluation` with the evaluator
decision id; approving `proposed` or `conflicted` rows supersedes same-scope/tenant active rows;
`apply_context_write` and omitted resume require valid stored `context_content` and fail closed;
router maps `facade_closed` to 503 on all coding endpoints; concurrent `close()` waits for the
first. Full suite 1351 passed/1 skipped; Ruff clean (153 files).

## v1 benchmark (P-126)

The fixed suite under `tests/benchmark/` has 20 tasks (8 Python AST, 6 TypeScript tree-sitter/text,
6 polyglot Go/shell) with a recorded implementer that must pass the real Docker gate 20/20 first
attempt with 0 escaped edits. Reports add `profiles`/`backends` summaries and per-task
`resolved_by`/`escaped_edits`; `--gate release|target` selects the calibrated profiles (70/98/0
default and 85/98/0 target) and `--summary PATH` writes the Markdown publication summary. Model
mode needs `ORCHID_BENCHMARK_MODEL` and never runs in tests/CI; CI test job installs
`[dev,docker,treesitter]` and tree-sitter-eligible tasks must also pass through the visible text
fallback. Docs: `docs/benchmark.md` and `tests/benchmark/README.md`. Evidence at P-126: 1357
passed/1 skipped, Ruff clean (169 files).

## Live benchmark evidence and promotion calibration (P-127)

Real-model benchmark evidence lives under `tests/benchmark/evidence/` and is validated by
`tests/benchmark/test_evidence.py`; the deterministic recorded 20/20 gate remains the release
gate. The promotion calibration set/runner lives under `tests/memory/calibration/` with evidence
in `tests/memory/evidence/` and docs in `docs/memory-promotion.md`; the runner accepts a fake
decision model in tests and an operator model via `ORCHID_PROMOTION_MODEL` (`python -m
tests.memory.calibration`). Calibration measured 3/8 scope/disposition matches (0 FP, 3 FN), so
defaults stay `auto_approve_confidence=0.8` and weights 0.30/0.25/0.20/0.15/0.10; gate mechanics
unchanged. No provider/live model dependency in package runtime or tests. Full suite at P-127:
1367 passed/1 skipped, Ruff clean (177 files).

## Repository flow

Use `feat/<feature>` (or `fix/<feature>`) branches from an up-to-date `main`, one prompt/outcome per
branch, a fresh-context review, then a reviewed merge. Remove the prompt worktree and branch after
the review; keep the run branches that a coding run itself created. The v0 snapshot is on `main`.
