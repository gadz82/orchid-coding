# Independent review and the risk-tiered reviewer pool

Review is optional. v1 supports a single independent `coding.roles.reviewer` agent with
`coding.review.mode` (`always`, `risky`, `sample`, `off`). v2 adds an opt-in **reviewer pool**
under `coding.review.pool` that routes a computed `diff_risk` (`low`, `medium`, `high`) to one
primary reviewer per tier with an optional independent fallback agent. Pool configs are additive:
without `pool` the v1 single-reviewer heuristic and behavior are unchanged.

## Configuration

```yaml
agents:
  planner:
    description: Plan coding tasks.
    prompt: Decompose the goal into minimal ordered tasks.
    llm: {model: openai/gpt-4o-mini}
  implementer:
    description: Implement coding tasks.
    prompt: Emit minimal symbol-anchored edits.
    llm: {model: openai/gpt-4o-mini}
  verifier:
    description: Verify coding tasks.
    prompt: Verify acceptance criteria.
    llm: {model: openai/gpt-4o-mini}
  reviewer_low:
    description: Low-risk reviewer.
    prompt: Review small docs and test changes.
    llm: {model: anthropic/claude-haiku}
  reviewer_low_fallback:
    description: Backup low-risk reviewer.
    prompt: Backup low-risk reviewer.
    llm: {model: openai/gpt-4.1-mini}
  reviewer_medium:
    description: Medium-risk reviewer.
    prompt: Review normal code changes.
    llm: {model: anthropic/claude-sonnet}
  reviewer_high:
    description: High-risk reviewer.
    prompt: Review security-sensitive and high-risk changes.
    llm: {model: anthropic/claude-opus}
  reviewer_high_fallback:
    description: Backup high-risk reviewer.
    prompt: Backup high-risk reviewer.
    llm: {model: google/gemini-2.5-pro}

coding:
  roles:
    planner: {agent: planner}
    implementer: {agent: implementer}
    verifier: {agent: verifier}
    # reviewer must be omitted when review.pool is configured
  review:
    mode: risky            # always | risky | sample | off
    risky_min_risk: medium # low | medium | high (default medium)
    pool:
      low:    {primary: reviewer_low, fallback: reviewer_low_fallback}
      medium: {primary: reviewer_medium}
      high:   {primary: reviewer_high, fallback: reviewer_high_fallback}
```

All three tiers `low`, `medium`, `high` are required. Each tier's `primary` is a non-blank
agent name declared in top-level `agents:`; `fallback` is optional and names a different agent.
Unknown keys, blank names, missing tiers and blank prompts fail validation with
`config_invalid`. If both `review.pool` and `coding.roles.reviewer` are configured, validation
fails closed (`config_invalid`, ambiguous reviewer configuration) instead of silently choosing
one.

Pool agents get their prompt, model, fallback model, temperature and retry policy from their
`agents.<name>` entry just like coding roles. Models are resolved with the normal layer order
(agent `llm.model` then `defaults.llm.model` in the layers, then `ORCHID_CODING_MODEL`) and are
injected explicitly; a pool agent without a resolved model fails closed with
`model_not_configured`. When `coding.quota.models` is configured, every pool reviewer primary
and fallback model (including an agent's own `llm.fallback_model`) must be declared there or the
loader fails `config_invalid`.

## Independence invariants

Every pool reviewer's primary and fallback model (both the tier's primary/fallback agents and
each agent's own `llm.fallback_model`) must be independent of:

- the implementer's primary and fallback models, and
- every resolved council proposer and judge primary/fallback model when `coding.council` is
  enabled.

Comparisons normalise provider aliases (`openai/gpt-5` and `gpt-5` collide). Load-time violations
fail with `reviewer_not_independent` (CLI exit code 2). The existing single `roles.reviewer` check
is extended the same way to include council models. Runtime selection revalidates the selected
reviewer role (primary and fallback models) against the implementer and council roles before every
use, including quota downgrade and tier-fallback decisions; if no independent reviewer is safe,
the task pauses safely at `reviewer_not_independent` and no colliding model is called.

## Risk evaluation (`diff_risk`)

When a reviewer pool is configured, the repair/review flow evaluates the registered `diff_risk`
decision point using bounded distilled state derived from the applied edits:

- `diff_stat` (`files`, `lines_added`, `lines_removed`, `deleted`) computed from applied
  before/after text and delete ops;
- bounded touched paths and counts (from the applied edit anchors);
- target `include`/`exclude` scope match and `allow_delete` from `coding.target`;
- high-risk approval kind (e.g. a context write) and deletion count.

Deterministic short-circuits run before any model lookup and make zero decision-model calls:

- any out-of-scope path, deletion when `allow_delete` is false, or a high-risk approval kind ->
  `high` (`source: rule`);
- an empty diff -> `low` (`source: rule`);
- a binding that is disabled, missing, has no usable model, or fails/low-confidence/invalid
  answer -> conservative `high` (`source: fallback`).

Otherwise, when a `decisions.points.diff_risk` binding is enabled with a configured model, the
bound model is called once with the bounded state. See `docs/decisions.md` for the decision model
contract. The call uses the coding decision accounting path: the task call counter enforces
`coding.limits.max_llm_calls_per_task` before consulting the model, token usage is added to task
usage, and one quota/run usage row with role `diff_risk` is recorded (or a run usage row when the
decision model id is outside the coding quota matrix). No hidden retries occur. The decision
runner records one `CodingDecision` row with point `diff_risk` (provider/model/latency/
confidence/fallback/value/usage) and the orchestrator emits a compact `diff_risk.decided` event
(`task_id`, `attempt`, `risk`, `risk_source`, `rule`, `fallback`, `provider`, `model`, `confidence`).

## Mode semantics

| Mode | Pool behavior | Calls when unselected |
|---|---|---|
| `off` | No review, no `diff_risk`, no reviewer calls | Zero `diff_risk` decisions/calls; zero reviewer calls |
| `always` | Reviews every applied diff; computes risk for tier selection | n/a |
| `risky` | Computes risk and reviews only when risk >= `risky_min_risk` (high always triggers) | Risk decision row/event only; zero reviewer calls |
| `sample` | Deterministic 25% sample keyed by `<run_id>:<task_id>` selected **before** risk; selected tasks review with risk tiering | Unselected: zero `diff_risk` decisions/calls, zero reviewer calls |

Without a pool, `risky` keeps the v1 path/line heuristic and `always`/`sample`/`off` keep their
v1 behavior; no `diff_risk` decision points/calls are made. With no reviewer or pool, review is
skipped with zero calls. `review.mode=off` skips everything even if a pool or decision binding is
configured.

## Selection, fallback and accounting

`select_reviewer(pool, risk)` / `pool.select_reviewer(risk)` deterministically returns the tier
primary with a rationale; `fallback=True` selects the tier fallback. Only one reviewer is selected
per diff/attempt; no concurrent duplicate review runs.

The reviewer call uses the existing reviewer prompt/parser and `_role_model`/`CountingChatModel`
path with the ledger, `TaskCallCounter` and task token accounting (usage role `reviewer`; report
and payload retain the model and reviewer agent). On quota exhaustion or a transport error of the
tier primary, the orchestrator tries the tier's declared fallback only after revalidating
independence; if the fallback succeeds the review entry records `fallback: true`. If no fallback
exists, or the fallback also exhausts quota, the existing pause path pauses at
`quota_exhausted` (approval kind `command`, applied edits preserved). A call/token ceiling during
risk/review pauses at the existing `call_ceiling`/`token_ceiling` path; diff-risk decision tokens
are checked before any reviewer call starts, and pool reviewer tokens are gated before applying
the review outcome. When a quota policy exists, pool reviewer primary/tier-fallback routes are
added to the quota policy so run budget snapshots see exhausted pool models. Parse errors keep the
existing `review_invalid` retry behavior; request-changes feedback and retry ceilings are
unchanged.

Task payload `review` entries gain additive fields when the pool is used: `risk`, `reviewer_agent`,
`fallback`, `risk_source` (`rule`, `model` or `fallback`), alongside the existing `attempt`,
`model`, `decision`, `rationale` and `retry_count`. `CodingDecision` point `review` includes the
same additive fields plus `risk_source`; `review.outcome` events include `risk`; decision rows for
`diff_risk` record the risk value/fallback provider. Existing single-reviewer payloads/reports
remain valid (the additive fields are omitted there). The report Markdown review table and JSON
summary `reviews` entries include the additive fields with secret redaction/clipping.

## Errors, zero-call guarantees and migration

- `config_invalid`: invalid pool schema/unknown agent/blank prompt/pool+roles.reviewer conflict/
  quota mismatch; `model_not_configured`: unresolved pool agent model; `reviewer_not_independent`:
  load or runtime model collision (exit 2 for load errors).
- Disabled/off review, absent reviewer/pool, and unselected `sample` tasks make zero
  `diff_risk` decision rows/calls and zero reviewer calls. Deterministic `diff_risk` rules make
  zero decision-model calls. Pool reviewer calls are never hidden or duplicated.
- Existing v1 configs without `review.pool` keep their behavior; to opt in add the pool agents,
  `coding.review.pool` (and optionally `risky_min_risk`) and remove `coding.roles.reviewer`. To
  roll back remove `pool` (and `diff_risk` binding if desired); single reviewer behavior remains.
