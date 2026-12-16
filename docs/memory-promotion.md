# Memory promotion and rubric calibration

`orchid-coding` keeps explicit, evidence-backed memory promotion separate from normal edits.
`PromotionProposal` requires provenance and a `source_scope`/`proposed_scope`; the
`memory_promotion` decision point (`MemoryPromotionEvaluator`) scores the proposal against the
durability/generality/non-obviousness/evidence-strength/cost-of-being-wrong rubric and recommends a
scope; deterministic gates then deduplicate, escalate conflicts, apply scope/confidence approval
rules, persist tenant ownership and demote stale items. Promotion is disabled unless
`coding.memory.promotion.enabled=true`; the runtime gate mechanics are unchanged by calibration.

## Calibration set and runner

`tests/memory/calibration/` defines a fixed eight-case labeled set covering durable tenant
conventions/facts, a repository gotcha, one-off failures, speculative style, a global claim, low
confidence and an overbroad environment failure. Labels are expected scope (`run`/`tenant`/
`global`) and expected disposition (`run`/`human`/`auto`):

- `auto`: tenant scope with confidence at or above `auto_approve_confidence` (default `0.80`);
- `human`: `global` scope or tenant below the confidence floor;
- `run`: observations that should stay in the run and never be promoted.

The runner evaluates the set through `MemoryPromotionEvaluator` and an injected decision model,
then reports scope accuracy, disposition accuracy, false positives, false negatives and mean score.
Unit tests inject a fake decision model (no live call); an explicit operator run selects a real
model with `ORCHID_PROMOTION_MODEL`:

```bash
cd workspace-py/orchid-coding
ORCHID_PROMOTION_MODEL=ollama_chat/qwen2.5-coder:7b \
  PYTHONPATH=src .venv/bin/python -m tests.memory.calibration.runner \
  --output tests/memory/evidence/2026-12-16-qwen2.5-coder-7b-calibration.json \
  --summary tests/memory/evidence/2026-12-16-qwen2.5-coder-7b-calibration.md
```

## Measured calibration run (2026-12-16)

Model: `ollama_chat/qwen2.5-coder:7b` via local Ollama 0.34.4, temperature 0, 8 cases, current
defaults (`auto_approve_confidence=0.80`; weights 0.30/0.25/0.20/0.15/0.10). Checked-in evidence:
[`tests/memory/evidence/2026-12-16-qwen2.5-coder-7b-calibration.json`](../tests/memory/evidence/2026-12-16-qwen2.5-coder-7b-calibration.json)
and
[`tests/memory/evidence/2026-12-16-qwen2.5-coder-7b-calibration.md`](../tests/memory/evidence/2026-12-16-qwen2.5-coder-7b-calibration.md).

| Metric | Result |
|---|---:|
| Cases | 8 |
| Scope accuracy | 3/8 (38%) |
| Disposition accuracy | 3/8 (38%) |
| False positives | 0 |
| False negatives | 3 |
| Errors | 0 |
| Mean score | 0.148 |

The model was conservative: it recommended `run` for the three durable tenant cases (scores
0.125–0.188), recommended `tenant` for the speculative style case, and matched the one-off/run,
global/human and low-confidence/human dispositions only weakly through `run`. No proposal was
wrongly auto-promoted (0 false positives), but three durable tenant candidates were missed.

## Rubric decision: defaults retained

The measured evidence does **not** support changing the shipped defaults. The three durable cases
were scored low and scoped `run` by the model rather than mis-weighted by the current weights; an
eight-case single-local-model sample cannot distinguish a weight/threshold improvement from
overfitting, and the model prompt provides the rubric weights as context rather than a deterministic
weighted sum. Therefore:

- `auto_approve_confidence` stays `0.8`;
- rubric weights stay `durability=0.30`, `generality=0.25`, `non_obviousness=0.20`,
  `evidence_strength=0.15`, `cost_of_being_wrong=0.10` (sum `1.0`);
- gate mechanics, scoring protocol and schema validation are unchanged.

`tests/memory/test_calibration.py` locks the retained defaults and validates the checked-in
calibration evidence. Revisit rubric tuning with a larger, independently labeled and multi-model
dataset (v2/v3 calibration work), especially if structured-output or prompt improvements change
model scoring behavior.
