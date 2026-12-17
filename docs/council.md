# Council deliberation

Council is an **opt-in** v2 topology (`coding.council`, disabled when the block is absent) that
runs configured proposer agents in parallel and asks an independent judge agent to choose one
proposal. It is configuration over the existing framework pipeline runtime (`map` + `decision`
jobs) with small coding-owned adapters; it introduces no new orchestration subsystem, provider
import, network call at load time or extra dependency. This document covers the config/role/
pipeline contract, adapters and orchestration integration (runtime, invocation decision, budgets,
fallback, events and report).

## Configuration

```yaml
agents:
  planner:
    llm: {model: openai/gpt-4o-mini}
  implementer:
    llm: {model: openai/gpt-4o-mini}
  verifier:
    llm: {model: openai/gpt-4o-mini}
  council_a:
    description: Council proposer A
    prompt: Propose the smallest correct symbol-anchored edits.
    llm: {model: openai/gpt-4o}
  council_b:
    description: Council proposer B
    prompt: Propose an alternative smallest correct implementation.
    llm: {model: anthropic/claude-sonnet-4-20250514, fallback_model: openai/gpt-4.1}
  council_judge:
    description: Council judge
    prompt: Choose the safest complete proposal.
    llm: {model: google/gemini-2.5-pro}

pipelines:
  limits:
    max_context_chars: 64000
  definitions:
    council:
      jobs:
        propose_one:
          kind: deterministic
          uses: orchid_coding.council.steps.propose_candidate
        propose:
          kind: map
          over: input.proposers
          as: proposer
          job: propose_one
          concurrency: 2
        judge:
          kind: decision
          decision_model: council_judge
          question: Which proposal best satisfies the task and acceptance commands?
          labels: [proposal_0, proposal_1, no_valid]
          fallback: no_valid
          context_from: jobs.propose.output
          depends_on: [propose]

coding:
  roles:
    planner: {agent: planner}
    implementer: {agent: implementer}
    verifier: {agent: verifier}
  council:
    enabled: true
    pipeline: council
    proposers: [council_a, council_b]
    judge: council_judge
    invocation: decision        # decision | always | risky
    on_failure: single_implementer  # single_implementer | pause
    max_concurrency: 2
    timeout_seconds: 180
    max_calls: 6
    max_tokens_per_task: 80000
```

The named pipeline must follow the locked contract:

- a `map` job `propose` with `over: input.proposers`, template `propose_one`;
- a deterministic template job `propose_one` with
  `uses: orchid_coding.council.steps.propose_candidate`;
- a `decision` job `judge` with `decision_model: council_judge`, labels exactly
  `[proposal_0, ..., proposal_<n-1>, no_valid]` matching the proposer count, `fallback: no_valid`,
  `context_from: jobs.propose.output`, `depends_on: [propose]`, no branches and a non-empty
  `question`.

At load time (`coding.council.enabled: true`) the loader resolves explicit models for every
proposer and judge agent through the same layered explicit-model rules as the coding roles (agent
`llm.model`/`defaults.llm.model` in the config layers, then `ORCHID_CODING_MODEL`), failing with
`model_not_configured` when missing. Prompt, temperature and retry settings come from the agent.
The judge and every proposer must be distinct agents with distinct primary models (normalized
provider aliases compare equal); duplicate proposer primaries and any judge primary/fallback
collision with a proposer primary/fallback fail `config_invalid`. When `coding.quota.models` is
configured, every proposer/judge primary and fallback model must be a key in the quota matrix.
`max_calls` and `max_tokens_per_task` must fit `coding.limits`, and `max_concurrency`,
`timeout_seconds`, `max_calls` and the map job concurrency are checked against the effective
pipeline limits.

When the operator omits `decision_models.council_judge`, the loader synthesizes an entry from the
resolved judge agent (`protocol: llm`, `model: <judge model>`) only so framework schema validation
accepts the pipeline reference. At runtime the coding layer always injects its own judge adapter
via `PipelineDependencies.decision_models`; the framework never builds or calls that synthesized
provider.

`coding.council` is strict (unknown keys rejected). Proposer names must be unique and non-blank,
at least two are required, budgets must be positive, `timeout_seconds` finite and positive, and
`max_concurrency >= 1`.

## Roles and adapters

- `orchid_coding.council.agents.resolve_council_roles(council, agents, quota_models=None)` returns
  frozen `CouncilRoles` (`proposers` tuple of `CouncilRole`, `judge`) used by orchestration.
- `orchid_coding.council.pipeline.compile_council_pipeline(document, council, roles, *,
  pipelines=None, resolve_import=None)` validates the contract and compiles the definition with
  the framework's public `compile_pipeline`; it returns `CompiledCouncil` with the compiled
  pipeline, roles, config, `CouncilBudget` and labels. `resolve_import` is injectable for tests;
  compilation performs no model call or worktree write.
- `orchid_coding.council.steps` defines the `CouncilRuntime` protocol, frozen
  `ProposalRequest`/`CouncilProposal` values, the async-task-local ContextVar helpers
  `use_council_runtime(runtime)` / `current_council_runtime()` (typed
  `CouncilRuntimeError` outside a run, reset in `finally`) and `propose_candidate(ctx, **params)`.
  The step reads the active runtime, accepts the proposer from `ctx.job.item`, the map binding
  `proposer` or `input.proposers[index]`, bounds task text (goal 2000 chars, lists 50 items x 500
  chars), context (8000 chars), prompt (8000 chars), proposal (20000 chars) and summary (500
  chars), and returns a JSON-safe mapping `{index, agent, model, proposal, summary, usage,
  latency_ms, fallback}` for the map join. Shape/type/result errors raise bounded
  `CouncilStepError`; secrets or raw runtime exception text are not echoed.
- `orchid_coding.council.judge.JudgeDecisionModel` implements the public `OrchidDecisionModel`
  contract for the `decision` choice question whose labels are `proposal_i`/`no_valid`. It receives
  an injected judge callable (sync or async returning `JudgeVerdict`, a mapping, or a label) or
  another `OrchidDecisionModel`, validates labels (`validate_council_labels`), normalises
  confidence/usage/probabilities, returns refusal answers as typed refusals, and raises typed
  `OrchidDecisionError` (`invalid_response`, `timeout`, `provider_unavailable` or the provider's
  original error) on invalid labels/answers, timeouts and failures. The pipeline decision step
  applies `on_low_confidence`/`fallback: no_valid`, so an unusable judge never selects a proposal
  silently.

### Judge context size

The locked contract feeds `jobs.propose.output` (both proposal texts plus summaries/usage) into
the decision job, which is bounded by the effective pipeline `max_context_chars` (default 8000).
For large proposals, raise `pipelines.limits.max_context_chars` as in the example (definition
limits may only tighten the global value); otherwise the judge step fails with a pipeline limit
error and `on_failure` applies. `propose_candidate` clips each proposal to 20000 chars and each
summary to 500 chars.

## Stub testing

Tests never call a live model. A judge callable can be a deterministic lambda returning
`JudgeVerdict(label="proposal_0", confidence=0.9)`; the pipeline decision step can be tested with
`StubDecisionModel` (`mode="answer" | "low_confidence" | "fail"`) or a tiny `OrchidDecisionModel`
fake. `propose_candidate` tests inject a fake `CouncilRuntime` via `use_council_runtime` and a
small context object with `job.item`, `job.index` and `input`/`mapping_context`.

## Orchestration integration

When `coding.council.enabled` is true, the orchestrator evaluates `council_invocation` (via the
P-134 decision runner) before the implementer call on each task attempt using the configured
`invocation` mode. `always` and obvious `risky` tasks short-circuit without a decision-model call;
`decision` (or inconclusive `risky`) consults the bound decision model only when configured and
falls back to normal single-implementer execution on errors/low confidence. A call made to the
invocation decision model is counted against the task call ceiling (`max_llm_calls_per_task`),
tokens/task token ceiling, and quota ledger (role `council_invocation`), with a timeout bounded by
the council timeout and remaining task deadline; the task call ceiling is checked before the call
so exhaustion pauses safely. Disabled or not-selected council adds zero proposer/judge calls and
leaves the normal implementer path intact. Invocation usage is reported under
`council.invocation.usage` and merged into cumulative `council.usage`.

When selected, the orchestrator compiles/caches the named council pipeline once per facade/config
and runs it through the public `OrchidPipelineRunner` with the P-135 ContextVar runtime and
injected `JudgeDecisionModel` (decision model `council_judge`). Input carries the bounded task
goal/acceptance/targets/constraints, bounded assembled context and proposer agent/model/prompt
entries. The production `CouncilRuntime`:

- uses one `CountingChatModel` per proposer role/agent and the judge role with the existing quota
  ledger, `TaskCallCounter` and ceilings (without a ledger it still enforces the call counter);
- enforces `max_calls` per task, `max_tokens_per_task` for the council subset, per-call/timeout
  bounds and the pipeline execution timeout; exceeding call/token/quota ceilings pauses through
  the existing safe pause path before any writes;
- emits compact `council.started`, `council.proposal` (index/agent/model/summary only),
  `council.decision` and `council.fallback` events and records `council_proposal`,
  `council_judge`, `council_selection` and `council_fallback` decision rows (secrets redacted,
  outcome JSON bounded);
- parses only the judge-selected `proposal_<i>` through the strict implementer parser
  (`parse_implementer_result` rejects empty/malformed proposals, and any `context_write` or
  `memory_proposals` in a council proposal rejects the selection). Memory proposals and context
  writes are never applied from council proposals; losing proposals are never parsed, applied or
  written. Selected edits flow through the existing edit-ceiling, applier, review and verification
  path exactly like normal implementer edits (the payload council section records the selected
  outcome). The judge audit/payload reflects the framework decision job's effective label
  (`no_valid` on low confidence, refusal or fallback) and fallback rationale, not a rejected raw
  proposal label.

Any `no_valid`, judge/timeout/provider failure, missing proposal, invalid selected proposal or
pipeline failure follows `on_failure`: `single_implementer` runs the normal implementer call for
that attempt with a bounded fallback note and no partial council writes; `pause` creates the
existing safe approval request (kind `command`, summary/detail bounded, no proposed edits) and
records the fallback event/decision. Concurrent proposer failures preserve budget/pause reasons
with priority so a ceiling/quota stop cannot be masked by a simultaneous model error. Task
outcome payloads gain an additive compact `council` section (`enabled`, `selected`, `outcome`,
invocation metadata/usage, cumulative proposer agent/model/usage, effective judge
agent/model/label/confidence/rationale clipped, cumulative usage counts, fallbacks, cumulative
failures across attempts) which the report renders in a `## Council` section and summary JSON
`council` list with redaction/clipping; prior failures and runtime usage are retained when a
later attempt is not selected.

## Limits and fallback invariants

- No model provider is imported by the coding council package; providers are injected by the
  composition root.
- Load-time failures happen before worktree creation or any model call; `model_not_configured`
  maps to exit code 2.
- Disabled council configuration is never validated against agents/pipelines and makes zero calls.
- The judge's `no_valid` selection or any pipeline failure follows `on_failure`
  (`single_implementer` or `pause`) in orchestration; no partial source write is ever performed
  from a losing or failed proposal.
