# orchid-coding

Sandboxed coding run mode for the [Orchid](https://github.com/gadz82/orchid) framework. A coding
run is a goal on a git worktree: the repository is copied to an isolated worktree, a planner turns
the goal into ordered tasks, an implementer emits symbol-anchored edits, a verifier runs the
acceptance command in a Docker sandbox, and a human approves the risky moments. Every run is
persisted in its own SQLite store so it can be inspected and resumed after a restart.

Status: v0 in progress. This package currently ships the strict `coding:` configuration schema and
loader plus the coding store; the facade, CLI, workspace, sandbox, roles and report land in later
prompts of the same iteration.

## Install

```bash
pip install orchid-coding          # core package, no Docker client
pip install "orchid-coding[docker]"  # adds the Docker SDK for the v0 sandbox
```

The package requires Python 3.11 or newer and `orchid-ai>=1.13.0` while the coding `JobSpec`
fields are pre-release. The published release raises the floor to `orchid-ai>=1.14.0`.

## Configuration

The `coding:` block is optional and strict: an unknown key fails validation and the message names
the key and the accepted shape. `memory` and top-level `decisions` bindings are v1 contracts and
are rejected in v0. The `compat` block validates and is printed with a `v1` marker, but has no
behaviour.

```yaml
agents:
  planner_agent: {}
  implementer_agent: {}
  verifier_agent: {}

coding:
  workspace:
    repository: "."
    base_ref: "main"
  roles:
    planner:
      agent: planner_agent
    implementer:
      agent: implementer_agent
    verifier:
      agent: verifier_agent
  sandbox:
    backend: docker
    network: none
  store:
    path: "~/.orchid/coding/coding.db"
```

The loader resolves `~` and relative path fields against the file that declares them, requires every
role agent in the effective `agents:` section (or an explicit agent-name set for embedding), and
exposes the effective configuration plus the resolution layers for the interactive startup print.
A literal `target.include` path must be an existing regular file; directories are not expanded. A
glob with no current match is reported as a warning so a future file stays in scope. When
`coding.enabled` is false, only structural validation runs.

`coding.quota.models` is keyed by model id. Every role agent's resolved `llm.model` and optional
`llm.fallback_model` must be a key; a model shared by several roles appears once.

Configuration precedence is nearest-first: `<repository>/.orchid-coding.yaml`, then
`~/.orchid/coding/agents.yaml`. Relative path fields are resolved per layer before the merge, so a
user-layer path never inherits the repository directory.

## Store

`OrchidCodingStore` is the port; `OrchidSQLiteCodingStore` is the v0 adapter. The database is a
separate SQLite file (default `~/.orchid/coding/coding.db`), created on first use with WAL mode,
foreign keys on, and idempotent migrations. The coding store refuses any non-empty database that is
not a coding store, and any mixed chat/coding database, reporting `store_conflict` instead.

Approval decisions are a compare-and-set on `decided_at IS NULL` and return one of `decided`,
`already_decided`, `conflict` or `not_found`, which the facade and the future HTTP router map to
their exit/status codes.

## Package boundary

- The package imports `orchid_ai` through its public modules only.
- It never imports `orchid_api` or `orchid_cli`; the CLI is discovered through the
  `orchid_cli.commands` entry point.
- `store/base.py` imports only the standard library.
- The Docker SDK is an optional extra; the core package imports without it.

## Development

```bash
python3 -m venv .venv
.venv/bin/pip install -e ../orchid -e ".[dev]"
.venv/bin/python -m pytest tests -x --no-cov
.venv/bin/ruff check src tests
```

The v0 boundary deliberately excludes the HTTP API, `AGENTS.md`/`SKILL.md` behaviour, tree-sitter,
memory promotion and MCP stdio. Those are v1 seams and are documented as such in the iteration
plan.
