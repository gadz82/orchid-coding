# v2 verification record

- **Date:** 2026-12-17
- **Environment:** macOS 27.2.1 (darwin), Python 3.13.15 (shared `workspace-py/orchid-coding/.venv`), pytest 9.2.0, Ruff 0.17.6; Docker available for the recorded benchmark integration checks.
- **Commits:** root repository `f8bbbf3` on `feat/coding-v2-preset-cli-ux`; `workspace-py/orchid-coding` integration branch `feat/coding-v2-preset-cli-ux` at base `c1b7ec3`. P-142 adds tests and documentation on a prompt branch over that base; the final P-142 commit/merge SHA and outbox report are recorded at merge/closure under `.knowledge/iterations/2026-12-16-ship-orchid-coding-v2-default-agent-preset-cli-r/plan/prompts/_bus/outbox/P-142/`.
- **Scope:** final compatibility/boundary tests and documentation alignment only; no source, benchmark fixture, threshold or P-127 live evidence changes.

## Commands and observed results

### 1. Full `orchid-coding` suite

```bash
cd workspace-py/orchid-coding
PYTHONPATH=src .venv/bin/python -m pytest tests -q --no-cov
```

Observed: **1914 passed, 1 skipped in 156.81s**.

### 2. Ruff

```bash
cd workspace-py/orchid-coding
.venv/bin/ruff check src tests
.venv/bin/ruff format --check src tests
```

Observed: `ruff check src tests` -> **All checks passed!**; `ruff format --check src tests` -> **221 files already formatted**.

### 3. Targeted v2 contract suites

```bash
cd workspace-py/orchid-coding
PYTHONPATH=src .venv/bin/python -m pytest tests/test_boundaries.py tests/test_v1_compatibility.py tests/test_v2_contracts.py -q --no-cov
```

Observed: **28 passed in 4.56s**. These cover static package/provider/FastAPI/Docker/dependency boundaries (including absolute/relative alias and dynamic import forms), v0/v1 compatibility defaults, preset/model fail-closed composition (`model_not_configured` exit 2 and no worktree), decision-point validation, CLI JSON/exit-code/additive command matrix, v001–v006 ordered/idempotent migrations with legacy rows and redacted additive store methods, router event/report registration/tenant contract, opt-out paths (council absent, review off and single reviewer `pool=None`, incremental cache corrupt-row fallback, promotion gate/defaults) and unsigned report digest verification.

### 4. Recorded benchmark gate

```bash
cd workspace-py/orchid-coding
PYTHONPATH=src .venv/bin/python -m pytest tests/benchmark -m 'not e2e' -x --no-cov
```

Observed: **33 passed, 1 deselected in 101.79s**. The deselected live-model e2e test requires `ORCHID_BENCHMARK_MODEL`; the fixed 20-task recorded baseline/gate remains **20/20 first attempt, 0 escaped edits** (no fixture/threshold tuning), and the recorded live P-127 evidence remains intact and validated by `tests/benchmark/test_evidence.py`.

### 5. Root Python examples e2e

```bash
cd /Users/francescomarchesini/Projects/orchid-workspace
make test-e2e-examples
```

Observed: **300 passed, 12 skipped, 2 warnings in 20.37s** (`Python e2e tests passed.`). Skips are the existing live-API example tests; no failures. The two warnings are pre-existing Pydantic deprecation warnings in `workspace-py/orchid/orchid_ai/agents/tools.py`. CI status: `gh run list --branch feat/coding-v2-preset-cli-ux --limit 5` returned no runs (no PR/CI pipeline for this local branch), so the `examples-e2e-required` GitHub check status is not available; this recorded local run is the e2e evidence.

### 6. SDD lint and dependency status

```bash
cd /Users/francescomarchesini/Projects/orchid-workspace
node node_modules/orchid-sdd/bin/orchid-sdd.mjs lint --check
node node_modules/orchid-sdd/bin/orchid-sdd.mjs dependencies check
```

Observed lint: **97 error(s), 4 warning(s)** (exit 1), all pre-existing and outside P-142: infrastructure comment-length errors under `workspace-py/orchid-infrastructure`, duplicate-anchor errors between `orchid-website/` and `workspace-py/orchid/` copies, one pre-existing missing docblock target (`orchid-website/src/nav.ts`), and 4 CodeUnit warnings (1 pre-existing + 3 stray P-136 CodeUnits). The run contains no error for `workspace-py/orchid-coding`, the P-142 tests/docs, or the P-141 docblock/anchor (`01a2832e-a5fb-7ccf-88df-7462be260918`). The prompt's expected 25 infra comment-length errors are a subset of this broader pre-existing workspace lint debt; no new lint errors were introduced by P-142.

Observed dependencies:

```text
Dependencies: 50 row(s)
0 error(s), 0 warning(s)
```

### 7. Package import boundary check

```bash
cd workspace-py/orchid-coding
PYTHONPATH=src .venv/bin/python - <<'PYCHECK'
import sys
import orchid_coding

for name in ("fastapi", "docker", "litellm"):
    assert name not in sys.modules, name
assert "orchid_coding.api.router" not in sys.modules
assert "orchid_coding.cli.app" not in sys.modules
print("import-ok")
PYCHECK
```

Observed: **`import-ok`**, exit `0` (`fastapi`, `docker`, `litellm` not loaded by `import orchid_coding`; `orchid_coding.api.router` and `orchid_coding.cli.app` are not loaded). `tests/test_boundaries.py` statically enforces no provider/vendor SDK or `langchain_*` (except `langchain_core`) imports, FastAPI/Starlette only in `api/`, no `orchid_api`/`orchid_cli`/storage plugin/core/private imports, resolved relative/alias imports (including `from .. import cli`), dynamic import targets (constant and variable), stdlib-only `report/integrity.py`/`run/events.py`/`symbols/incremental.py`/`cli/theme.py`/`cli/progress.py`, and exact unchanged `requires-python`, runtime dependencies and optional-extra contents.

## Residual known risks

- **Report integrity is symmetric:** HMAC-SHA256 requires the verifier to hold the signing key; anyone who can verify can forge. `key_id` is operator metadata not covered by the manifest HMAC, and a signed report with its signature stripped still verifies as an unsigned digest report (there is no forced-signed verification mode). Key loss prevents future verification of old signatures; Ed25519/public-key signing and event hash chains remain deferred. These limits are documented in [`report-integrity.md`](report-integrity.md).
- **Cache timing variance:** the recorded 1,000-file 12-function fixture measured ~11.16x median speedup (0.958s cold cached full vs 0.086s incremental); absolute timings depend on filesystem/CPU and the evidence test validates the recorded fixture/parse invariants and >=5x threshold, not a wall-clock SLO.
- **Public API version floor:** Python `>=3.11`; core `orchid-ai>=1.15.0` (includes the v1 MCP stdio fixes); the HTTP router discovery/auth adapter requires an `orchid-api` build after `v1.10.0`; optional extras `docker`, `treesitter`, `api` are unchanged.
- **Pre-existing workspace debt:** root `orchid-sdd lint --check` remains 97 errors/4 warnings as above; Docker benchmark negative tests can flake with a 409 container-removal race under concurrent Docker; `orchid-website` has unrelated untracked build artifacts. None blocks `orchid-coding` v2 behavior.
- **No live model calls in the default suite:** benchmark model mode stays opt-in via `ORCHID_BENCHMARK_MODEL`; the recorded local P-127 evidence is retained without post-hoc tuning. The `orchid-coding` package metadata stays `1.2.0`; release bump/PR/merge to `main` are separate closure steps.
