# Coding decision points

`orchid-coding` registers two decision points in the framework's public decision registry:

| Point | Scope | Question | Fallback |
|---|---|---|---|
| `council_invocation` | `fleet` | `council_invocation` (`boolean`) | `false` / no council (`single_implementer`) |
| `diff_risk` | `agent` | `diff_risk` (`choice`, ordered `high`, `medium`, `low`) | `high` |

Registration happens when the coding config loader is imported and is idempotent. It uses only
public `orchid_ai` decision contracts and never imports a provider, SDK or `orchid_ai.core`; no
network or model call happens during registration or validation.

## Binding configuration

Bindings live in the framework top-level `decisions:` block and providers in `decision_models:`.
The `coding:` schema does not gain a `decisions` key. When either top-level `decisions:` or
`decision_models:` is present, `load_coding_config` registers the coding points and validates the
merged document through `OrchidAgentsConfig`, so invalid/unknown points, providers or options fail
`config_invalid` before a worktree or model call.

```yaml
decision_models:
  risk_stub:
    protocol: stub
    stub:
      answers:
        diff_risk: {choice: medium}
        council_invocation: {value: true}
  council_llm:
    protocol: llm
    model: gpt-4o-mini

decisions:
  default:
    confidence_threshold: 0.75
  points:
    council_invocation: {model: council_llm}
    diff_risk: {model: risk_stub}
```

Binding fields (`model`, `confidence_threshold`, point `options`) resolve through the framework's
`decisions.points.<name>` / `decisions.default` / `decision_models` rules. Provider call timeout
is configured on `decision_models.<name>.timeout_seconds` (binding-level `timeout_seconds` is not
a valid framework field) and can be overridden per runner call with the explicit `timeout`
argument. A point with no binding (enabled or default block absent, or `enabled: false`) makes
**zero model calls**. Neither point currently accepts point-specific `options`; any non-empty
`options` mapping is rejected at load time.

The runner (`orchid_coding.decisions.DecisionRunner`) takes injected `models` or a lazy
`model_builder(name)` plus an optional `agents_config`/`bindings`, store port, clock and
`usage_hook`. Provider construction is owned by the composition root; tests use
`StubDecisionModel` (`answer`, `low_confidence`, `fail`) or small fakes.

## `council_invocation`

Inputs are the council enablement/configured state, the configured invocation mode
(`decision`, `always`, `risky`) and a bounded snapshot of the task goal/constraints and target
paths. The runner evaluates deterministic rules before any model is consulted:

- council disabled or not configured -> `false` (rule `disabled`, no call);
- `invocation: always` -> `true` (rule `always`, no call);
- `invocation: risky` -> deterministic signal (`risky_council_signal`): security-sensitive path
  markers (`auth`, `security`, `secret`, `crypto`, `permission`, `login`, `token`) in target paths
  or constraints, or a broad target scope (8+ target paths) -> `true` (rule `risky`, no call).
  Otherwise the signal is inconclusive: consult the bound model when present, else fall back to
  `false` (no council);
- `invocation: decision` -> consult the bound model when present; unbound -> `false` (rule
  `unbound`, no call).

The typed question is boolean. A confident `true`/`false` answer is used with
`source="model"` and `fallback=false`. Errors (`OrchidDecisionError`, timeout, invalid response),
refusals, low confidence below `confidence_threshold`, or invalid answers fall back to `false`
with `fallback=true`; the fallback bias is always no-council. No retries happen beyond the
framework provider budget.

## `diff_risk`

The distilled state is bounded and JSON-safe: normalised `diff_stat`
(`files`, `lines_added`, `lines_removed`, `deleted`; counts clamped), up to 50 touched paths
(clipped to 200 chars), target include/exclude scope result, `allow_delete`, `approval_kind`,
`deletion_count`, and nothing else from prompts or environment. Deterministic short-circuits run
before model lookup:

| Rule | Result | Condition |
|---|---|---|
| `out_of_scope` | `high` | any touched path misses `target.include` or matches `target.exclude` |
| `deletion_disallowed` | `high` | deletions/deleted files exist while `allow_delete` is false |
| `high_risk_approval` | `high` | approval kind `agents_md_write` (or explicit high-risk approval risk) |
| `empty_diff` | `low` | no touched paths and zero files/added/removed/deleted counts |
| `unbound` | `high` (fallback) | rules inconclusive and no binding/model is available |
| `model_unavailable` | `high` (fallback) | binding exists but its provider cannot be built |

Only when rules are inconclusive and a model is bound does the runner call the choice question
with options ordered most-conservative-first (`high`, `medium`, `low`). A valid confident answer is
used with `source="model"`; provider error/timeout/refusal/low confidence/invalid option falls
back to `high` with `fallback=true`.

Convenience helpers `normalise_diff_stat`, `diff_risk_state`, `diff_risk_question`,
`council_invocation_state`, `council_invocation_question` and `risky_council_signal` are public for
orchestrator/reviewer adapters (wired in later prompts).

## Audit rows and counting

Every outcome is audited as one `CodingDecision` row when a store and `run_id` are provided
(the store boundary applies redaction again):

- short-circuits and deterministic fallbacks: `provider="(rule)"`, `model=null`,
  `latency_ms=0`, `confidence=null`, `fallback` true only for fallback rules;
- model outcomes: `provider`/`model` from the decision result, integer `latency_ms`, confidence,
  and `fallback=false`; model low-confidence/refusal/invalid-answer fallbacks keep the provider
  metadata and set `fallback=true`;
- `outcome` is compact JSON `{value, source, rule, reason, usage}` (bounded, no raw state,
  prompts or secrets).

The optional `usage_hook(DecisionCallUsage)` receives `point`, `provider`, `model`, `usage` and
`latency_ms` once for each actual decision-model call attempt (including low-confidence/refusal
answers and provider errors, with empty usage when no result was returned) so wiring can feed the
quota ledger and call ceilings. It is never called for deterministic short-circuits, unbound or
disabled points, which make zero calls.
