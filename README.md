# orchid-coding

Sandboxed coding run mode for the [Orchid](https://github.com/gadz82/orchid) framework. A coding
run is a goal on a git worktree: a planner turns the goal into ordered tasks, an implementer emits
symbol-anchored edits, a verifier runs the acceptance command in a Docker sandbox, and a human
approves the risky moments. The run persists its own store, keeps its branch, and writes an audit
report; merging stays a human decision.

Status: **v0**. The package is a separate repository published at
[`github.com/gadz82/orchid-coding`](https://github.com/gadz82/orchid-coding). The reviewed v0
snapshot is on `main`; feature work continues on reviewed branches from `main`.

## What v0 does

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
- Offers a scriptable Typer CLI and an interactive ask/task REPL.

## Install

```bash
pip install orchid-coding              # core package, no Docker client
pip install "orchid-coding[docker]"    # adds the Docker SDK for the v0 sandbox
```

The package requires Python 3.11 or newer and `orchid-ai>=1.13.0` while the coding `JobSpec` fields
are pre-release. The published release raises the floor to `orchid-ai>=1.14.0`.

For development:

```bash
pip install -e ".[docker,dev]"
```

## Quick start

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
a model. In v0 the verifier agent is required by the schema and, when a quota matrix is configured,
quota-validated, but it is not
called: the verifier step is the acceptance command run in the sandbox. `coding.sandbox.image` is
optional: without it, the sandbox builds `<repository>/Dockerfile.coding` when it starts; if neither
an image nor that file exists, the sandbox start fails and the facade disposes the created worktree
unless `workspace.keep_worktree` keeps it.

`coding.quota.models` is optional. Without it the facade composes no quota ledger, so no
`coding_llm_usage` rows are written and the report's usage section is empty. The example above
enables the cost audit for the two models the roles resolve.

The full key reference is in [`docs/configuration.md`](docs/configuration.md).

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
orchid coding approve RUN_ID --decision approve
orchid coding reject RUN_ID --feedback "use the existing helper"
orchid coding approve RUN_ID --decision edit --edits corrected-edits.json
orchid coding abort RUN_ID
```

The full report is written to `~/.orchid/coding/reports/<run_id>.md` (next to a custom store path)
and its path is returned on the run result. `orchid coding report` renders the same Markdown; the
JSON form is the machine summary.

### 4. Work interactively

```bash
cd /path/to/repository
orchid coding                    # starts the REPL in the launch directory
orchid coding interactive --workspace /path/to/repository
```

The ask lane answers from the repository map and file reads without a worktree, sandbox or model
call. `/task <goal> --accept "pytest -q"` shows the goal, acceptance, target and diff cap, asks one
confirmation and only then starts a run. `/approvals`, `/status`, `/diff`, `/resume`, `/quota`,
`/workspace`, `/model` and `/quit` are available; `/quit` asks whether to keep or discard the
session.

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
| `OrchidCodingAgent` | In-process embedding and tests: `from_config_path`, `run`, `start`, `submit`, `status`, `pending_approval`, `resume`, `abort`, `report`, `proposals`, `close`. |
| `orchid coding` | The Typer CLI over the same facade, with stable exit codes and plain machine output. |

The facade composes the store, workspace, sandbox, roles, orchestrator, pause manager and report
builder from one validated configuration. It never imports the HTTP API or the CLI plugin.

## Outputs

| Output | Location |
|---|---|
| Run store | `~/.orchid/coding/coding.db` (override with `coding.store.path`). |
| Worktrees | `~/.orchid/coding/worktrees` (override with `coding.workspace.worktree_root`). |
| Branch | `orchid-coding/<run_id>`; kept after a run. |
| Report | `~/.orchid/coding/reports/<run_id>.md`; the path is recorded on the run. |
| Merge | Never automatic; the operator merges the branch. |

## Exit codes

| Code | Meaning |
|---:|---|
| 0 | Success. |
| 1 | Internal error. |
| 2 | Validation, configuration or an unavailable async emitter. |
| 3 | Failed/partial run or an approval/workspace conflict. |
| 4 | Deadline exceeded. |
| 5 | Run or approval not found. |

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
- The report redacts detected credentials before rendering and records that redaction occurred.

## v0 and v1

| Area | v0 | v1 seam |
|---|---|---|
| Symbol precision | Python `ast` plus a universal text backend. | A new backend registers through `register_backend`; the IR and applier do not change. |
| Instructions | Explicit instructions segment; an injectable `InstructionsProvider` renders it. | `AGENTS.md` and `SKILL.md` loaders plug into the provider. The `compat` keys validate and are inert. |
| Approvals | CLI and REPL over the store CAS. | An HTTP router is another adapter over `decide_approval`. |
| Memory promotion | `coding_memory` exists empty; `facade.proposals()` returns `[]`. | A promotion evaluator fills the table and the proposal value object. |
| MCP transport | The `orchid` library keeps the v0 HTTP/SSE factory. | A stdio transport registers without changing call sites (proven in `orchid`). |
| Reviewer | No reviewer role. | The independence invariant is already enforced in the quota policy. |
| Interactive mode | Ask/task lanes, approvals, editor correction, session persistence. | Live feedback during an active run and a remote approval router. |

## Testing

```bash
pytest                                   # unit tests; no Docker or model
pytest -m integration                    # Docker sandbox integration
pytest -m e2e                            # benchmark; needs ORCHID_BENCHMARK_MODEL
ruff check src tests
ruff format --check src tests
```

The benchmark gate and its three profiles live under `tests/benchmark/`. The design and component
map are in [`docs/architecture.md`](docs/architecture.md).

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
  report/      audit report and counters
  cli/         Typer app, REPL and inline approvals
```

## License

MIT.
