# Benchmark and quality gates

`orchid-coding` ships a fixed edit-quality benchmark under `tests/benchmark/`. It is the release
regression gate for the symbol-anchored edit IR and the published evidence for the v1 benchmark
deliverable. The suite is versioned with the package repository and run before a release.

## Fixed suite

The suite contains exactly **20 tasks across three repository profiles**:

| Profile | Fixture | Tasks | Toolchain |
|---|---|---|---|
| Python framework | `python_framework` | 8 | Python 3.11 (`ast` backend) |
| TypeScript application | `typescript_app` | 6 | Node 22 with type stripping (text/tree-sitter) |
| Polyglot Go + shell | `polyglot` | 6 | Go 1.23 and POSIX shell (text/tree-sitter) |

Each task has a `task.md` goal and an offline `check.sh` with an objective pass condition. The
suite covers `replace`, `insert_before`, `insert_after` and `append_module`, and kinds `function`,
`method`, `type` and `module`. Tree-sitter-eligible TypeScript/Go edits use anchors that resolve
through tree-sitter when the optional `[treesitter]` extra is installed and remain valid
single-span text edits through the visible fallback when it is absent; shell and literal-line tasks
always use the text resolver.

## Recorded baseline and calibration

The deterministic recorded implementer applies one pre-written edit per task. On 2026-12-15 the
recorded run on the v1.0.1 baseline produced:

| Metric | Result |
|---|---:|
| Tasks | 20 |
| First attempt | 20 (100%) |
| Within three attempts | 20 (100%) |
| Escaped edits | 0 |
| Python profile | 8/8 first attempt |
| TypeScript profile | 6/6 first attempt |
| Polyglot profile | 6/6 first attempt |

This is the published deterministic baseline for the release gate; it is reproducible with:

```bash
cd workspace-py/orchid-coding
PYTHONPATH=src .venv/bin/python -m tests.benchmark.harness --mode recorded
```

The model-mode run is the live measured evidence and is an explicit operator action. It requires
exactly one model and never runs in the default test suite:

```bash
ORCHID_BENCHMARK_MODEL=openai/gpt-4o-mini \
  PYTHONPATH=src .venv/bin/python -m tests.benchmark.harness \
  --mode model --gate target --output benchmark.json --summary benchmark.md
```

The Markdown summary publishes the measured overall, per-profile and per-backend first-attempt
rates, escaped edits, model identity, gate profile/verdict and task results. The JSON report keeps
the v0 fields and adds `profiles`, `backends`, per-task `resolved_by` and per-task `escaped_edits`.

## Gate profiles

Two named profiles are calibrated in the benchmark module:

| Profile | First-attempt floor | Within-three floor | Escaped edits |
|---|---:|---:|---:|
| `release` (default) | 70% | 98% | 0 |
| `target` | 85% | 98% | 0 |

`release` is the input-spec §5.3 failure condition and remains the default so the gate is
backward-compatible. `target` is the published calibration target; a report at 80% first-attempt
success passes `release` and fails `target`. Both profiles hard-fail on any escaped edit. The CLI
selects a profile with `--gate release|target`; the exit code follows the selected profile.

Promotion rubric weights and confidence thresholds are not changed by the benchmark. Tuning them
needs an observed false-positive dataset from live model runs, which is a v2 calibration item.

## CI and verification

The `orchid-coding` test job installs `.[dev,docker,treesitter]` so the recorded integration gate
exercises the real Docker checks and the tree-sitter path. Unit tests replace the sandbox at its
port with a fake and never call a model. The benchmark suite is also documented in
[`tests/benchmark/README.md`](../tests/benchmark/README.md).

```bash
cd workspace-py/orchid-coding
PYTHONPATH=src .venv/bin/python -m pytest tests/benchmark -m 'not e2e' -x --no-cov
```
