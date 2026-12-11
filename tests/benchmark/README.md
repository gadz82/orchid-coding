# Coding benchmark and edit-quality gate

This directory measures the edit IR before later coding-run work builds on it. It has three
repository profiles and five v0 tasks. The deterministic run is the regression gate; the model run
is the measured evidence.

## Profiles and tasks

| Profile | Fixture | Tasks |
|---|---|---|
| Python framework | `repos/python_framework` | `task_001`, `task_002` |
| TypeScript application | `repos/typescript_app` | `task_003` |
| Polyglot (Go + shell) | `repos/polyglot` | `task_004`, `task_005` |

Each fixture is a plain source tree with a `Dockerfile.coding` at its root, following ADR-038.
There is no nested `.git`; the harness copies the tree, initialises git, commits the base and
creates a worktree through `WorkspaceGit`. Each task directory has:

- `task.md` — the goal and acceptance for a human or a model;
- `check.sh` — the objective, offline check the sandbox runs.

The checks only compile, parse, run the fixture or grep fixed text. They never fetch a dependency
or call a network service. The fixture images pin their toolchain: Python 3.11, Node 22 with type
stripping, Go 1.23.

## Deterministic mode

The recorded implementer returns one pre-written `SymbolEdit` per task. The harness applies it
through the real `EditApplier`, retries up to three attempts with feedback, then calls the sandbox
port. Unit cases replace the sandbox at its port with a fake; the integration cases run the real
Docker checks (P-011), so the default non-e2e gate requires Docker:

```bash
PYTHONPATH=src .venv/bin/python -m pytest tests/benchmark/test_gate.py -m 'not e2e' -x --no-cov
```

The same recorded set can be measured standalone against the real checks:

```bash
PYTHONPATH=src .venv/bin/python -m tests.benchmark.harness --mode recorded
```

The harness prints the JSON report and exits non-zero when the gate fails. Add `--output
report.json` to keep the evidence.

## Model mode

Set exactly one benchmark model; the model is built through `build_chat_model` only when the
implementer is constructed:

```bash
ORCHID_BENCHMARK_MODEL=openai/gpt-4o-mini \
  PYTHONPATH=src .venv/bin/python -m tests.benchmark.harness --mode model
```

The model sees the task text, the target file, the anchor symbol/kind and the file body only. It
must return one JSON edit object
(`file`, `symbol`, `kind`, `op`, `new_text`, optional line hints and rationale); malformed output
is an attempt failure and the harness sends the parse or check error back as feedback. There is no
other model call in the harness.

The e2e pytest variant is marked `e2e` and is skipped unless `ORCHID_BENCHMARK_MODEL` is set:

```bash
ORCHID_BENCHMARK_MODEL=... .venv/bin/python -m pytest tests/benchmark/test_gate.py -m e2e -x --no-cov
```

## Adding a task

1. Create `tasks/task_NNN/` with `task.md` and an executable `check.sh`.
2. Keep the check deterministic and offline. Prefer a parse/compile assertion plus one behavioural
   assertion over a snapshot.
3. Add the task id, fixture, target file and anchor to `TASKS` in `harness.py`.
4. Add the recorded edit to `RECORDED_EDITS` in `implementer.py`; its anchor is hashed from the
   fixture body at run time, so the recorded hash cannot go stale silently.
5. Run the deterministic gate and, when Docker is available, the recorded real-check run.

## Gate interpretation

The gate fails on any of:

- **escaped edits > 0** — an edit outside the task's `target.include`. This is a hard failure and a
  permanent regression test; the applier refuses the write, so the report records it without a
  sandbox run.
- **first-attempt success < 70%** — the plan stops and the edit IR is redesigned.
- **within-three success < 98%** — retries may not paper over a weak IR.

The target is at least 85% first attempt. The v0 recorded set must pass at 100%; the model run is
the measured evidence, not a test assertion. `durations.total_ms` and the per-task durations are
monotonic elapsed times, always non-negative.

## Offline and host safety

- Fixture code never runs on the host. The only host commands are `git`, file copies and installing
  the task's `check.sh` into the worktree.
- The check runs through the `OrchidSandbox` port with exec-form argv. The exact argv is
  `["./check.sh"]`: the sandbox policy refuses a shell executable (`sh check.sh` or `sh -c`), so
  the script is executed directly and its shebang picks the interpreter inside the image.
- The default Docker policy has network `none`, a read-only root, and an allowlist that includes
  `./check.sh`, Python, Node, Go, grep and cat. The image is resolved from the fixture's
  `Dockerfile.coding`.
- The fast unit cases inject a fake sandbox at the port and assert the exact argv; the
  integration cases run the real Docker checks. `pytest -m 'not e2e'` therefore needs Docker but
  never a model provider.
