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

### Measured live model run (2026-12-16)

A real local model run was recorded with
`ORCHID_BENCHMARK_MODEL=ollama_chat/qwen2.5-coder:7b` through local Ollama 0.34.4 (`temperature=0`,
up to three attempts, 191.9 s total). The raw JSON and published Markdown summary are checked in at
[`tests/benchmark/evidence/2026-12-16-qwen2.5-coder-7b.json`](../tests/benchmark/evidence/2026-12-16-qwen2.5-coder-7b.json)
and
[`tests/benchmark/evidence/2026-12-16-qwen2.5-coder-7b.md`](../tests/benchmark/evidence/2026-12-16-qwen2.5-coder-7b.md)
and validated by `tests/benchmark/test_evidence.py`.

| Metric | Measured result |
|---|---:|
| Tasks | 20 |
| First attempt | 15 (75%) |
| Within three attempts | 15 (75%) |
| Escaped edits | 0 |
| Python framework | 6/8 (75%) |
| TypeScript application | 5/6 (83%) |
| Polyglot Go + shell | 4/6 (67%) |

Backend breakdown: python 6/7, text 4/4, `tree_sitter:typescript` 4/4, `tree_sitter:go` 1/2,
unresolved 3. Gate verdicts: `release` **FAIL** (within-three 75% < 98%), `target` **FAIL**
(first attempt 75% < 85% and within-three 75% < 98%; `release` first-attempt floor is met but its
within-three floor is not). Five tasks failed all three attempts: three returned malformed JSON
edit output (`task_011`, `task_016`, `task_019`), one applied a logically wrong Python edit
(`task_007` check assertion), and one produced invalid Go syntax (`task_017` parse guard).

This is a small-sample, single-local-model measurement and an evidence record, not a new release
gate or universal SLO. The deterministic recorded baseline remains the release regression gate;
the model prompt and thresholds were not tuned post-hoc to improve this result. Model-mode
failures indicate the v2 opportunity for stricter structured output/JSON repair and prompt
hardening.

### v2 verification

v2 did not change the benchmark fixtures, the 20-task suite, the gate profiles or the P-127 live
evidence: the v2 integration work focused on the preset/CLI/UX, events, council, reviewer pool,
incremental repo map, promotion calibration and report integrity. The recorded acceptance run on
2026-12-17 (P-142 worktree on integration base `c1b7ec3`, Python 3.13.15, Docker available for the
recorded integration checks) re-ran the unchanged gate:

```bash
cd workspace-py/orchid-coding
PYTHONPATH=src .venv/bin/python -m pytest tests/benchmark -m 'not e2e' -x --no-cov
```

Result: **33 passed, 1 deselected in 101.79s** (the deselected test is the live model e2e gate,
which requires `ORCHID_BENCHMARK_MODEL`; recorded 20-task harness/evidence/gate tests and
per-profile/per-backend summaries all pass). The final v2 verification record is in
[`verification-v2.md`](verification-v2.md).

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

Promotion rubric weights and confidence thresholds are not changed by the benchmark. The
separate promotion calibration evidence and retained defaults are documented in
[`memory-promotion.md`](memory-promotion.md).

## CI and verification

The `orchid-coding` test job installs `.[dev,docker,treesitter]` so the recorded integration gate
exercises the real Docker checks and the tree-sitter path. Unit tests replace the sandbox at its
port with a fake and never call a model. The benchmark suite is also documented in
[`tests/benchmark/README.md`](../tests/benchmark/README.md).

```bash
cd workspace-py/orchid-coding
PYTHONPATH=src .venv/bin/python -m pytest tests/benchmark -m 'not e2e' -x --no-cov
```
