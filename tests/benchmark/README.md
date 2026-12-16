# Coding benchmark and edit-quality gate

This directory measures the edit IR with the fixed v1 benchmark: **20 tasks across three
repository profiles**. The deterministic recorded run is the release regression gate and the
published calibration baseline; the model run is the measured evidence an operator records and
publishes.

## Profiles and tasks

| Profile | Fixture | Tasks | Fixed count |
|---|---|---|---|
| Python framework | `repos/python_framework` | `task_001`, `task_002`, `task_006`–`task_011` | 8 |
| TypeScript application | `repos/typescript_app` | `task_003`, `task_012`–`task_016` | 6 |
| Polyglot (Go + shell) | `repos/polyglot` | `task_004`, `task_005`, `task_017`–`task_020` | 6 |

Every fixture is a plain source tree with a `Dockerfile.coding` at its root, following ADR-038.
There is no nested `.git`; the harness copies the tree, initialises git, commits the base and
creates a worktree through `WorkspaceGit`. Each task directory has:

- `task.md` — the goal and acceptance for a human or a model;
- `check.sh` — the objective, offline check the sandbox runs.

The checks compile, parse, execute the fixture or read a recorded argv; they never fetch a
dependency or call a network service. The fixture images pin their toolchain: Python 3.11, Node 22
with type stripping, Go 1.23. The suite covers `replace`, `insert_before`, `insert_after` and
`append_module`, and kinds `function`, `method`, `type` and `module`:

| Task | Profile | Target | Anchor / operation | Resolver class |
|---|---|---|---|---|
| `task_001` | Python | `app.py` | `total` / replace | Python AST |
| `task_002` | Python | `app.py` | `LineItem.subtotal` / insert before | Python AST |
| `task_003` | TypeScript | `src/index.ts` | literal reduce line / replace | text |
| `task_004` | Polyglot | `go/main.go` | literal return line / replace | text |
| `task_005` | Polyglot | `scripts/build.sh` | literal build line / replace | text |
| `task_006` | Python | `app.py` | `format_total` / replace | Python AST |
| `task_007` | Python | `inventory.py` | `StockLedger.reserve` / replace | Python AST |
| `task_008` | Python | `inventory.py` | `StockLedger.release` / insert before | Python AST |
| `task_009` | Python | `inventory.py` | `StockLedger.available` / insert after | Python AST |
| `task_010` | Python | `inventory.py` | `StockLedger` type / insert before | Python AST |
| `task_011` | Python | `app.py` | module / append | Python AST |
| `task_012` | TypeScript | `src/catalog.ts` | `stockValue` / replace | tree-sitter or text |
| `task_013` | TypeScript | `src/catalog.ts` | `capQuantity` / insert before | tree-sitter or text |
| `task_014` | TypeScript | `src/catalog.ts` | `Catalog` type / insert before | tree-sitter or text |
| `task_015` | TypeScript | `src/catalog.ts` | `capQuantity` / replace | tree-sitter or text |
| `task_016` | TypeScript | `src/format.ts` | module / append | tree-sitter or text |
| `task_017` | Polyglot | `go/shipping.go` | `ShippingFee` / replace | tree-sitter or text |
| `task_018` | Polyglot | `go/shipping.go` | `RateCard` type / insert before | tree-sitter or text |
| `task_019` | Polyglot | `go/shipping.go` | module / append | tree-sitter or text |
| `task_020` | Polyglot | `scripts/package.sh` | literal package line / replace | text |

Tree-sitter-eligible TypeScript/Go tasks use unique symbol anchors that resolve through tree-sitter
when the optional extra is installed and remain valid single-span text edits through the visible
fallback when it is absent. CI installs `.[dev,docker,treesitter]` in the test job so both the
recorded gate and the tree-sitter path run; the fallback path is exercised by the existing
tree-sitter fallback tests.

## Deterministic mode

The recorded implementer returns one pre-written `SymbolEdit` per task. The harness applies it
through the real `EditApplier`, retries up to three attempts with feedback, then calls the sandbox
port. Unit cases replace the sandbox at its port with a fake; the integration case runs the real
Docker checks, so the default non-e2e gate requires Docker:

```bash
PYTHONPATH=src .venv/bin/python -m pytest tests/benchmark/test_gate.py -m 'not e2e' -x --no-cov
```

The same recorded set can be measured standalone against the real checks:

```bash
PYTHONPATH=src .venv/bin/python -m tests.benchmark.harness --mode recorded
```

The harness prints the JSON report and exits non-zero when the selected gate profile fails.

**Published calibration baseline (recorded mode, 2026-12-15):** 20/20 first attempt (100%),
20/20 within three (100%), 0 escaped edits. Per profile: Python 8/8, TypeScript 6/6, polyglot 6/6.
The baseline is reproducible with the command above; timings vary and are not part of the gate.

## Model mode and publication

Set exactly one benchmark model; the model is built through `build_chat_model` only when the
implementer is constructed:

```bash
ORCHID_BENCHMARK_MODEL=openai/gpt-4o-mini \
  PYTHONPATH=src .venv/bin/python -m tests.benchmark.harness \
  --mode model --gate target --output benchmark.json --summary benchmark.md
```

The model sees the task text, the target file, the anchor symbol/kind and the file body only. It
must return one JSON edit object
(`file`, `symbol`, `kind`, `op`, `new_text`, optional line hints and rationale); malformed output
is an attempt failure and the harness sends the parse or check error back as feedback. There is no
other model call in the harness. The Markdown summary publishes mode, model, gate profile and
verdict, overall/profile/backend first-attempt rates, escaped edits and the per-task resolver; the
JSON keeps every v0 key and adds `profiles` and `backends` summaries plus per-task
`resolved_by`/`escaped_edits`.

**Measured live run (2026-12-16):** `ollama_chat/qwen2.5-coder:7b` through local Ollama 0.34.4
(temperature 0, up to three attempts) produced **15/20 first attempt (75%)**, **15/20 within three
(75%)**, and **0 escaped edits** in 191.9s. Per profile: Python 6/8, TypeScript 5/6, polyglot 4/6.
`release` fails (within-three 75% < 98%) and `target` fails (first-attempt 75% < 85%; within-three
75% < 98%). The checked-in raw JSON and Markdown summary are
`evidence/2026-12-16-qwen2.5-coder-7b.json` and `evidence/2026-12-16-qwen2.5-coder-7b.md`,
validated by `test_evidence.py`; the deterministic recorded 20/20 baseline remains the release
regression gate. This is a small-sample local-model evidence record; no prompt/threshold was tuned
post-hoc to improve it.

The e2e pytest variant is marked `e2e` and is skipped unless `ORCHID_BENCHMARK_MODEL` is set:

```bash
ORCHID_BENCHMARK_MODEL=... .venv/bin/python -m pytest tests/benchmark/test_gate.py -m e2e -x --no-cov
```

## Adding a task

1. Create `tasks/task_NNN/` with `task.md` and an executable `check.sh`.
2. Keep the check deterministic and offline. Prefer a parse/compile assertion plus one behavioural
   assertion over a snapshot.
3. Add the task id, fixture, target file, anchor and kind to `TASKS` in `harness.py`; keep the
   fixed 8/6/6 profile quota and unique ids.
4. Add the recorded edit to `RECORDED_EDITS` in `implementer.py`; its anchor is hashed from the
   fixture body at run time, so the recorded hash cannot go stale silently.
5. Run the deterministic gate and, when Docker is available, the recorded real-check run. Update
   the published baseline above only with a measured run.

## Gate interpretation

The gate policy is an explicit profile (`--gate release|target`):

| Profile | First attempt | Within three | Escaped edits |
|---|---:|---:|---:|
| `release` (default) | 70% | 98% | 0 |
| `target` | 85% | 98% | 0 |

The gate fails on any of:

- **escaped edits > 0** — an edit outside the task's `target.include`. This is a hard failure and a
  permanent regression test; the applier refuses the write, so the report records it without a
  sandbox run.
- **first-attempt success below the profile threshold** — the release floor is the input spec §5.3
  floor; target is the published calibration target.
- **within-three success below the profile threshold** — retries may not paper over a weak IR.

The recorded set must pass the release profile at 100% (and therefore also target). The model run
is the measured evidence, not a test assertion. `durations.total_ms` and the per-task durations are
monotonic elapsed times, always non-negative.

## Offline and host safety

- Fixture code never runs on the host. The only host commands are `git`, file copies and installing
  the task's `check.sh` into the worktree.
- The check runs through the `OrchidSandbox` port with exec-form argv. The exact argv is
  `["./check.sh"]`: the sandbox policy refuses a shell executable (`sh check.sh` or `sh -c`), so the
  script is executed directly and its shebang picks the interpreter inside the image.
- The default Docker policy has network `none`, a read-only root, and an allowlist that includes
  `./check.sh`, Python, Node, Go, grep and cat. The image is resolved from the fixture's
  `Dockerfile.coding`.
- The fast unit cases inject a fake sandbox at the port and assert the exact argv; the integration
  cases run the real Docker checks. `pytest -m 'not e2e'` therefore needs Docker but never a model
  provider.
