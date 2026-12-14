# orchid-coding — AI Context

## What This Package Is

`orchid-coding` is the sandboxed coding run mode of the Orchid framework. A run turns one goal into
an ordered task list, applies symbol-anchored edits to a git worktree, verifies acceptance commands
in a Docker sandbox and pauses for human approval at the risky moments. It keeps its own SQLite
store and writes an audit report; it never merges the branch.

This is a **separate repository**, published at
[`github.com/gadz82/orchid-coding`](https://github.com/gadz82/orchid-coding); the reviewed v0
snapshot is on `main`. The package depends only on `orchid-ai`; the CLI is a plugin of `orchid-cli`,
the HTTP surface is v1 and the storage plugins only gained additive coding fields.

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
  edit/        IR, resolver, splice, applier, Python + text backends, registry
  symbols/     repository map and content-hash cache
  context/     budgeted assembler, untrusted delimiters, manifest
  sandbox/     sandbox port, Docker adapter, command policy
  host/        declared host tools, hash pinning, audit executor
  quota/       ledger, usage counting, fallback policy
  run/         session, scheduler, orchestrator, pause manager
  bloom/       coding job runner, heartbeat, reconciliation
  agents/      role resolution, prompts and strict JSON parsers
  report/      audit report, JSON summary, counters, redaction
  security/    shared secret detector
  cli/         Typer app, ask/task REPL, inline approvals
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

## v0 / v1 boundary

v0 ships the Python `ast` and universal text edit backends, SQLite/PostgreSQL store serialisers,
Docker sandbox, HITL/REPL, Bloom runner and reports. v1 adds `AGENTS.md`/`SKILL.md` loaders, a
tree-sitter backend, an HTTP approval router, memory promotion, the reviewer/model-verifier path,
MCP stdio and full live feedback. The `compat` keys validate and are inert.

## Docs and tests to read first

- `README.md` — install, quick start, exit codes, v0/v1 table.
- `docs/configuration.md` — every `coding:` key and default.
- `docs/architecture.md` — component map, ports/adapters, heartbeat, store CAS, v1 seams.
- `tests/conftest.py` and `tests/run/test_session.py` — the fake workspace/sandbox/store seams.
- `tests/benchmark/` — the three-profile benchmark gate and the live model mode.

## Repository flow

Use `feat/<feature>` (or `fix/<feature>`) branches from an up-to-date `main`, one prompt/outcome per
branch, a fresh-context review, then a reviewed merge. Remove the prompt worktree and branch after
the review; keep the run branches that a coding run itself created. The v0 snapshot is on `main`.
