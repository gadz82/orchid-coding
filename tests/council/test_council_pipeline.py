"""Council pipeline contract, proposer step and judge adapter tests."""

from __future__ import annotations

import ast
import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from orchid_ai import (
    OrchidDecisionAnswer,
    OrchidDecisionError,
    OrchidDecisionModel,
    OrchidDecisionQuestion,
    OrchidDecisionResult,
    OrchidDecisionState,
)
from orchid_ai.decision import StubDecisionModel

from orchid_coding.config.schema import CouncilConfig
from orchid_coding.council.agents import CouncilConfigError, CouncilRole, CouncilRoles
from orchid_coding.council.judge import (
    JudgeDecisionModel,
    JudgeRequest,
    JudgeVerdict,
    validate_council_labels,
)
from orchid_coding.council.pipeline import (
    COUNCIL_JUDGE_DECISION_MODEL,
    COUNCIL_PROPOSE_STEP,
    CompiledCouncil,
    CouncilBudget,
    CouncilPipelineError,
    compile_council_pipeline,
    council_expected_labels,
)
from orchid_coding.council.steps import (
    COUNCIL_MAX_CONTEXT_CHARS,
    COUNCIL_MAX_PROPOSAL_CHARS,
    CouncilProposal,
    CouncilRuntimeError,
    CouncilStepError,
    ProposalRequest,
    current_council_runtime,
    propose_candidate,
    use_council_runtime,
)

ROLES = CouncilRoles(
    proposers=(
        CouncilRole(name="proposer_0", agent="council_a", model="model-a", prompt="propose a"),
        CouncilRole(name="proposer_1", agent="council_b", model="model-b", prompt="propose b"),
    ),
    judge=CouncilRole(name="judge", agent="council_judge", model="model-judge", prompt="judge"),
)


def council(**overrides: object) -> CouncilConfig:
    data: dict[str, object] = {
        "enabled": True,
        "pipeline": "council",
        "proposers": ["council_a", "council_b"],
        "judge": "council_judge",
    }
    data.update(overrides)
    return CouncilConfig.model_validate(data)


def pipeline_jobs(**overrides: object) -> dict[str, Any]:
    jobs: dict[str, Any] = {
        "propose_one": {
            "kind": "deterministic",
            "uses": COUNCIL_PROPOSE_STEP,
        },
        "propose": {
            "kind": "map",
            "over": "input.proposers",
            "as": "proposer",
            "job": "propose_one",
            "concurrency": 2,
        },
        "judge": {
            "kind": "decision",
            "decision_model": COUNCIL_JUDGE_DECISION_MODEL,
            "question": "Which proposal best satisfies the task?",
            "labels": ["proposal_0", "proposal_1", "no_valid"],
            "fallback": "no_valid",
            "context_from": "jobs.propose.output",
            "depends_on": ["propose"],
        },
    }
    for job_id, patch in overrides.items():
        if patch is None:
            jobs.pop(job_id, None)
        elif isinstance(patch, dict):
            jobs.setdefault(job_id, {}).update(patch)
        else:
            jobs[job_id] = patch
    return jobs


def document(
    *,
    jobs: dict[str, Any] | None = None,
    definition_overrides: dict[str, Any] | None = None,
    pipelines_overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    definition: dict[str, Any] = {"jobs": jobs if jobs is not None else pipeline_jobs()}
    if definition_overrides:
        definition.update(definition_overrides)
    pipelines: dict[str, Any] = {"definitions": {"council": definition}}
    if pipelines_overrides:
        pipelines.update(pipelines_overrides)
    return {"pipelines": pipelines}


def fake_step(ctx: Any, **params: Any) -> dict[str, Any]:
    del ctx, params
    return {"proposal": "fake"}


def fake_resolve(path: str) -> Any:
    assert path == COUNCIL_PROPOSE_STEP
    return fake_step


# ── Pipeline contract ─────────────────────────────────────────────────


def test_expected_labels_contract() -> None:
    assert council_expected_labels(2) == ("proposal_0", "proposal_1", "no_valid")
    assert council_expected_labels(3) == ("proposal_0", "proposal_1", "proposal_2", "no_valid")
    with pytest.raises(CouncilPipelineError):
        council_expected_labels(1)


def test_compile_council_pipeline_accepts_contract_with_injected_resolver() -> None:
    seen: list[str] = []

    def resolver(path: str) -> Any:
        seen.append(path)
        return fake_step

    compiled = compile_council_pipeline(document(), council(), ROLES, resolve_import=resolver)
    assert isinstance(compiled, CompiledCouncil)
    assert compiled.pipeline.name == "council"
    assert set(compiled.pipeline.jobs) == {"propose_one", "propose", "judge"}
    assert compiled.labels == ("proposal_0", "proposal_1", "no_valid")
    assert compiled.roles is ROLES
    assert compiled.config.pipeline == "council"
    assert compiled.budget == CouncilBudget(
        max_concurrency=2,
        timeout_seconds=180.0,
        max_calls=6,
        max_tokens_per_task=80_000,
    )
    assert seen == [COUNCIL_PROPOSE_STEP]


def test_compile_council_pipeline_default_resolver_loads_real_step() -> None:
    compiled = compile_council_pipeline(document(), council(), ROLES)
    assert compiled.pipeline.jobs["propose_one"].handler is propose_candidate


@pytest.mark.parametrize(
    ("doc", "expected"),
    [
        ({"pipelines": {}}, "not defined"),
        (
            {"pipelines": {"definitions": {"council": {"enabled": False, "jobs": pipeline_jobs()}}}},
            "disabled",
        ),
        (
            {"pipelines": {"enabled": False, "definitions": {"council": {"jobs": pipeline_jobs()}}}},
            "pipelines.enabled is false",
        ),
        ({"pipelines": {"definitions": {"council": {"jobs": pipeline_jobs(propose=None)}}}}, "propose"),
        (
            {"pipelines": {"definitions": {"council": {"jobs": pipeline_jobs(propose_one=None)}}}},
            "template job 'propose_one'",
        ),
        (
            {
                "pipelines": {
                    "definitions": {
                        "council": {
                            "jobs": pipeline_jobs(propose_one={"kind": "deterministic", "uses": "some.other.step"})
                        }
                    }
                }
            },
            "must use",
        ),
        (
            {"pipelines": {"definitions": {"council": {"jobs": pipeline_jobs(propose={"over": "input.other"})}}}},
            "input.proposers",
        ),
        (
            {"pipelines": {"definitions": {"council": {"jobs": pipeline_jobs(propose={"job": "other_template"})}}}},
            "template job",
        ),
        (
            {
                "pipelines": {
                    "definitions": {"council": {"jobs": pipeline_jobs(judge={"labels": ["proposal_0", "no_valid"]})}}
                }
            },
            "labels",
        ),
        (
            {
                "pipelines": {
                    "definitions": {
                        "council": {
                            "jobs": pipeline_jobs(
                                judge={"labels": ["proposal_0", "proposal_1", "proposal_2", "no_valid"]}
                            )
                        }
                    }
                }
            },
            "labels",
        ),
        (
            {
                "pipelines": {
                    "definitions": {
                        "council": {
                            "jobs": pipeline_jobs(
                                judge={
                                    "labels": ["proposal_0", "proposal_1", "no_valid"],
                                    "fallback": "proposal_1",
                                }
                            )
                        }
                    }
                }
            },
            "fallback",
        ),
        (
            {
                "pipelines": {
                    "definitions": {
                        "council": {
                            "jobs": pipeline_jobs(
                                judge={
                                    "labels": ["proposal_0", "proposal_1", "no_valid"],
                                    "context_from": "input",
                                }
                            )
                        }
                    }
                }
            },
            "context_from",
        ),
        (
            {
                "pipelines": {
                    "definitions": {
                        "council": {
                            "jobs": pipeline_jobs(
                                judge={
                                    "labels": ["proposal_0", "proposal_1", "no_valid"],
                                    "depends_on": [],
                                }
                            )
                        }
                    }
                }
            },
            "depend on",
        ),
        (
            {
                "pipelines": {
                    "definitions": {
                        "council": {
                            "jobs": pipeline_jobs(
                                judge={
                                    "labels": ["proposal_0", "proposal_1", "no_valid"],
                                    "decision_model": "other",
                                }
                            )
                        }
                    }
                }
            },
            "decision_model",
        ),
        (
            {
                "pipelines": {
                    "definitions": {
                        "council": {
                            "jobs": pipeline_jobs(
                                judge={
                                    "labels": ["proposal_0", "proposal_1", "no_valid"],
                                    "question": "",
                                }
                            )
                        }
                    }
                }
            },
            "question",
        ),
    ],
)
def test_compile_council_pipeline_rejects_contract_violations(doc: dict[str, Any], expected: str) -> None:
    with pytest.raises(CouncilPipelineError) as caught:
        compile_council_pipeline(doc, council(), ROLES, resolve_import=fake_resolve)
    assert expected in str(caught.value)


def test_compile_council_pipeline_rejects_wrong_job_kinds() -> None:
    jobs = pipeline_jobs()
    jobs["propose"] = {"kind": "deterministic", "uses": COUNCIL_PROPOSE_STEP}
    with pytest.raises(CouncilPipelineError, match="map job 'propose'"):
        compile_council_pipeline(document(jobs=jobs), council(), ROLES, resolve_import=fake_resolve)
    jobs2 = pipeline_jobs()
    jobs2["propose_one"] = {
        "kind": "decision",
        "decision_model": "council_judge",
        "question": "not a deterministic step",
        "labels": ["proposal_0", "proposal_1", "no_valid"],
        "fallback": "no_valid",
    }
    with pytest.raises(CouncilPipelineError, match="deterministic template job"):
        compile_council_pipeline(document(jobs=jobs2), council(), ROLES, resolve_import=fake_resolve)
    jobs3 = pipeline_jobs()
    jobs3["judge"] = {
        "kind": "deterministic",
        "uses": COUNCIL_PROPOSE_STEP,
        "depends_on": ["propose"],
    }
    with pytest.raises(CouncilPipelineError, match="decision job 'judge'"):
        compile_council_pipeline(document(jobs=jobs3), council(), ROLES, resolve_import=fake_resolve)


def test_compile_council_pipeline_rejects_judge_branches() -> None:
    jobs = pipeline_jobs(selected={"kind": "deterministic", "uses": COUNCIL_PROPOSE_STEP})
    jobs["judge"]["branches"] = {
        "proposal_0": "selected",
        "proposal_1": "selected",
        "no_valid": "selected",
    }
    with pytest.raises(CouncilPipelineError, match="branches"):
        compile_council_pipeline(document(jobs=jobs), council(), ROLES, resolve_import=fake_resolve)


def test_compile_council_pipeline_rejects_missing_or_non_mapping_pipelines() -> None:
    with pytest.raises(CouncilPipelineError, match="pipelines"):
        compile_council_pipeline({}, council(), ROLES, resolve_import=fake_resolve)
    with pytest.raises(CouncilPipelineError, match="must be a mapping"):
        compile_council_pipeline({"pipelines": []}, council(), ROLES, resolve_import=fake_resolve)
    with pytest.raises(CouncilPipelineError, match="invalid pipelines configuration"):
        compile_council_pipeline(
            {"pipelines": {"definitions": {"council": {"jobs": pipeline_jobs()}}, "bogus": 1}},
            council(),
            ROLES,
            resolve_import=fake_resolve,
        )
    with pytest.raises(CouncilPipelineError, match="must be resolved"):
        compile_council_pipeline(document(), council(), object())  # type: ignore[arg-type]


def test_compile_council_pipeline_rejects_import_resolution_failure() -> None:
    def resolver(path: str) -> Any:
        raise ImportError("no module")

    with pytest.raises(CouncilPipelineError, match="failed to compile"):
        compile_council_pipeline(document(), council(), ROLES, resolve_import=resolver)


def test_compile_council_pipeline_validates_limits_and_budgets() -> None:
    with pytest.raises(CouncilPipelineError, match="max_parallel"):
        compile_council_pipeline(
            document(
                pipelines_overrides={"limits": {"max_parallel": 1}}, jobs=pipeline_jobs(propose={"concurrency": 1})
            ),
            council(max_concurrency=2),
            ROLES,
            resolve_import=fake_resolve,
        )
    with pytest.raises(CouncilPipelineError, match="map job concurrency"):
        compile_council_pipeline(
            document(jobs=pipeline_jobs(propose={"concurrency": 3})),
            council(max_concurrency=2),
            ROLES,
            resolve_import=fake_resolve,
        )
    with pytest.raises(CouncilPipelineError, match="timeout_seconds"):
        compile_council_pipeline(
            document(definition_overrides={"limits": {"timeout_seconds": 10}}),
            council(timeout_seconds=30),
            ROLES,
            resolve_import=fake_resolve,
        )
    with pytest.raises(CouncilPipelineError, match="max_calls"):
        compile_council_pipeline(
            document(definition_overrides={"limits": {"max_llm_calls": 3}}),
            council(max_calls=6),
            ROLES,
            resolve_import=fake_resolve,
        )
    compiled = compile_council_pipeline(
        document(definition_overrides={"limits": {"timeout_seconds": 300, "max_llm_calls": 10}}),
        council(timeout_seconds=180, max_calls=6),
        ROLES,
        resolve_import=fake_resolve,
    )
    assert compiled.budget.timeout_seconds == 180.0


# ── Steps / ContextVar ────────────────────────────────────────────────


class FakeRuntime:
    def __init__(self, *, name: str = "runtime", result: Any | None = None, error: BaseException | None = None) -> None:
        self.name = name
        self.requests: list[ProposalRequest] = []
        self.result = result
        self.error = error

    async def propose(self, request: ProposalRequest) -> CouncilProposal:
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        if self.result is not None:
            return self.result
        return CouncilProposal(
            proposal=f"proposal from {request.agent}",
            agent=request.agent,
            model=request.model,
            summary="short summary",
            usage={"llm_calls": 1, "prompt_tokens": 10, "completion_tokens": 5},
            latency_ms=12.5,
        )

    def make_judge_model(self, *, labels: Any, question: str) -> Any:  # pragma: no cover - protocol stub
        del labels, question
        raise NotImplementedError

    def now(self) -> Any:  # pragma: no cover - protocol stub
        raise NotImplementedError

    async def emit_event(self, event_type: str, payload: Any) -> None:  # pragma: no cover - protocol stub
        del event_type, payload

    async def record_decision(self, point: str, outcome: Any) -> None:  # pragma: no cover - protocol stub
        del point, outcome


def _ctx(
    *,
    item: Any | None = None,
    index: int | None = 0,
    input_data: Any | None = None,
    mapping_context: Any | None = None,
) -> Any:
    base_input = input_data
    if base_input is None:
        base_input = {
            "task": {
                "goal": "Add a feature",
                "acceptance": ["pytest -q"],
                "target_paths": ["src/app.py"],
                "constraints": ["keep small"],
            },
            "context": "bounded repository context",
            "proposers": [
                {"agent": "council_a", "model": "model-a", "prompt": "propose a"},
                {"agent": "council_b", "model": "model-b", "prompt": "propose b"},
            ],
        }
    return SimpleNamespace(
        job=SimpleNamespace(item=item, index=index),
        input=base_input,
        mapping_context=mapping_context,
    )


def test_current_runtime_raises_typed_error_outside_scope_and_resets() -> None:
    with pytest.raises(CouncilRuntimeError) as caught:
        current_council_runtime()
    assert caught.value.code == "council_runtime_missing"
    runtime = FakeRuntime()
    with use_council_runtime(runtime) as active:
        assert active is runtime
        assert current_council_runtime() is runtime
    with pytest.raises(CouncilRuntimeError):
        current_council_runtime()
    with pytest.raises(TypeError), use_council_runtime(None):  # type: ignore[arg-type]
        pass


def test_use_council_runtime_nests_and_restores_on_exception() -> None:
    outer = FakeRuntime(name="outer")
    inner = FakeRuntime(name="inner")
    with use_council_runtime(outer):
        with pytest.raises(RuntimeError), use_council_runtime(inner):
            assert current_council_runtime() is inner
            raise RuntimeError("boom")
        assert current_council_runtime() is outer
    with pytest.raises(CouncilRuntimeError):
        current_council_runtime()


@pytest.mark.asyncio
async def test_propose_candidate_uses_map_item_and_bounds_request_and_output() -> None:
    runtime = FakeRuntime(
        result=CouncilProposal(
            proposal="x" * (COUNCIL_MAX_PROPOSAL_CHARS + 50),
            agent="council_a",
            model="model-a",
            summary="s" * 600,
            usage={"llm_calls": 1, "prompt_tokens": 10, "completion_tokens": 5},
            latency_ms=3.0,
        )
    )
    ctx = _ctx(
        item={"agent": "council_a", "model": "model-a", "prompt": "p" * 9000},
        index=0,
        input_data={
            "task": {
                "goal": "g" * 2500,
                "acceptance": [f"a{i}" for i in range(60)],
                "target_paths": [f"path_{i}" for i in range(60)],
                "constraints": ["c1"],
            },
            "context": "c" * (COUNCIL_MAX_CONTEXT_CHARS + 100),
            "proposers": [],
        },
    )
    with use_council_runtime(runtime):
        outcome = await propose_candidate(ctx, ignored="param")

    assert len(runtime.requests) == 1
    request = runtime.requests[0]
    assert request.index == 0
    assert request.agent == "council_a"
    assert request.model == "model-a"
    assert len(request.prompt) <= 8000
    assert len(request.task["goal"]) <= 2000
    assert len(request.task["acceptance"]) == 50
    assert len(request.task["target_paths"]) == 50
    assert len(request.task["target_paths"][0]) <= 500
    assert len(request.context) == COUNCIL_MAX_CONTEXT_CHARS
    assert outcome["index"] == 0
    assert outcome["agent"] == "council_a"
    assert outcome["model"] == "model-a"
    assert len(outcome["proposal"]) == COUNCIL_MAX_PROPOSAL_CHARS
    assert len(outcome["summary"]) <= 500
    assert outcome["usage"] == {"llm_calls": 1, "prompt_tokens": 10, "completion_tokens": 5}
    assert outcome["latency_ms"] == 3.0
    assert outcome["fallback"] is False
    # JSON-safe primitives only
    import json

    json.dumps(outcome)


@pytest.mark.asyncio
async def test_propose_candidate_falls_back_to_proposers_index_and_mapping_binding() -> None:
    runtime = FakeRuntime()
    ctx_index = _ctx(item=None, index=1)
    with use_council_runtime(runtime):
        outcome = await propose_candidate(ctx_index)
    assert runtime.requests[-1].agent == "council_b"
    assert outcome["agent"] == "council_b"

    ctx_mapping = _ctx(
        item=None,
        index=0,
        input_data={
            "task": {"goal": "g"},
            "context": "c",
            "proposers": [{"agent": "council_b", "model": "model-b", "prompt": "p"}],
        },
        mapping_context={"proposer": {"agent": "council_a", "model": "model-a", "prompt": "p"}},
    )
    with use_council_runtime(runtime):
        mapped = await propose_candidate(ctx_mapping)
    assert runtime.requests[-1].agent == "council_a"
    assert mapped["agent"] == "council_a"


@pytest.mark.asyncio
async def test_propose_candidate_accepts_mapping_result_and_clips_text() -> None:
    runtime = FakeRuntime(
        result={
            "proposal": "p" * (COUNCIL_MAX_PROPOSAL_CHARS + 10),
            "agent": "",
            "model": "",
            "summary": "s",
            "usage": {"llm_calls": 1},
            "latency_ms": 0,
            "fallback": True,
        }
    )
    with use_council_runtime(runtime):
        outcome = await propose_candidate(_ctx(item={"agent": "council_a", "model": "model-a", "prompt": "p"}))
    assert outcome["proposal"] == "p" * COUNCIL_MAX_PROPOSAL_CHARS
    assert outcome["agent"] == "council_a"
    assert outcome["model"] == "model-a"
    assert outcome["fallback"] is True
    assert outcome["latency_ms"] == 0.0


@pytest.mark.asyncio
async def test_propose_candidate_validates_context_shape_and_runtime_result() -> None:
    runtime = FakeRuntime()
    invalid_contexts = [
        _ctx(input_data={}),
        _ctx(input_data={"task": [], "context": "c"}),
        _ctx(input_data={"task": {"goal": "g", "acceptance": "x"}, "context": "c"}),
        _ctx(input_data={"task": {"goal": "g", "accepted": 1}, "context": 3}),
        _ctx(item=None, index=0, input_data={"task": {"goal": "g"}, "context": "c", "proposers": "bad"}),
        _ctx(item=None, index=5, input_data={"task": {"goal": "g"}, "context": "c", "proposers": []}),
        _ctx(item="not-a-mapping"),
        _ctx(item={"agent": "", "model": "m", "prompt": "p"}),
        _ctx(item={"agent": "a", "model": "", "prompt": "p"}),
        _ctx(item={"agent": "a", "model": "m", "prompt": 4}),
    ]
    for ctx in invalid_contexts:
        with use_council_runtime(runtime), pytest.raises(CouncilStepError):
            await propose_candidate(ctx)

    with use_council_runtime(FakeRuntime(result=object())), pytest.raises(CouncilStepError, match="must return"):
        await propose_candidate(_ctx(item={"agent": "a", "model": "m", "prompt": "p"}))
    with (
        use_council_runtime(FakeRuntime(result={"proposal": 123, "agent": "a", "model": "m"})),
        pytest.raises(CouncilStepError, match="text"),
    ):
        await propose_candidate(_ctx(item={"agent": "a", "model": "m", "prompt": "p"}))
    with (
        use_council_runtime(FakeRuntime(result={"proposal": "ok", "agent": "a", "model": "m", "usage": {"x": -1}})),
        pytest.raises(CouncilStepError, match="usage"),
    ):
        await propose_candidate(_ctx(item={"agent": "a", "model": "m", "prompt": "p"}))
    with (
        use_council_runtime(FakeRuntime(error=RuntimeError("secret detail"))),
        pytest.raises(CouncilStepError) as caught,
    ):
        await propose_candidate(_ctx(item={"agent": "a", "model": "m", "prompt": "p"}))
    assert "secret detail" not in str(caught.value)


@pytest.mark.asyncio
async def test_propose_candidate_rejects_non_finite_latency_mixed_usage_and_bad_index() -> None:
    base_item = {"agent": "a", "model": "m", "prompt": "p"}
    invalid_results = [
        CouncilProposal(proposal="ok", agent="a", model="m", latency_ms=float("nan")),
        CouncilProposal(proposal="ok", agent="a", model="m", latency_ms=float("inf")),
        CouncilProposal(proposal="ok", agent="a", model="m", latency_ms=10**400),
        CouncilProposal(proposal="ok", agent="a", model="m", latency_ms="bad"),  # type: ignore[arg-type]
        {"proposal": "ok", "agent": "a", "model": "m", "usage": {1: 2, "x": 3}},  # type: ignore[dict-item]
    ]
    for result in invalid_results:
        with use_council_runtime(FakeRuntime(result=result)), pytest.raises(CouncilStepError):
            await propose_candidate(_ctx(item=base_item))

    for bad_index in (None, -1, True, "0", 1.5):
        bad_job = SimpleNamespace(item=base_item, index=bad_index)
        ctx = SimpleNamespace(job=bad_job, input=_ctx().input, mapping_context=None)
        with use_council_runtime(FakeRuntime()), pytest.raises(CouncilStepError, match="job.index"):
            await propose_candidate(ctx)
    unbound = SimpleNamespace(
        job=SimpleNamespace(item=None, index=None),
        input={"task": {"goal": "g"}, "context": "c", "proposers": [base_item]},
    )
    with use_council_runtime(FakeRuntime()), pytest.raises(CouncilStepError, match="job.index"):
        await propose_candidate(unbound)


@pytest.mark.asyncio
async def test_propose_candidate_clips_agent_and_model_identifiers() -> None:
    runtime = FakeRuntime()
    item = {"agent": "a" * 900, "model": "m" * 900, "prompt": "p"}
    with use_council_runtime(runtime):
        outcome = await propose_candidate(_ctx(item=item))
    request = runtime.requests[0]
    assert len(request.agent) <= 500
    assert len(request.model) <= 500
    assert len(outcome["agent"]) <= 500
    assert len(outcome["model"]) <= 500


@pytest.mark.asyncio
async def test_propose_candidate_requires_runtime_and_handles_missing_job() -> None:
    with pytest.raises(CouncilRuntimeError):
        await propose_candidate(_ctx(item={"agent": "a", "model": "m", "prompt": "p"}))
    with use_council_runtime(FakeRuntime()), pytest.raises(CouncilStepError, match="job"):
        await propose_candidate(SimpleNamespace(job=None, input={}))


@pytest.mark.asyncio
async def test_propose_candidate_is_task_local_under_concurrency() -> None:
    async def run(agent: str, delay: float) -> dict[str, Any]:
        runtime = FakeRuntime(result=CouncilProposal(proposal=f"from-{agent}", agent=agent, model=f"model-{agent}"))

        async def slow_propose(request: ProposalRequest) -> CouncilProposal:
            runtime.requests.append(request)
            await asyncio.sleep(delay)
            return runtime.result  # type: ignore[return-value]

        runtime.propose = slow_propose  # type: ignore[method-assign]
        ctx = _ctx(item={"agent": agent, "model": f"model-{agent}", "prompt": "p"})
        with use_council_runtime(runtime):
            await asyncio.sleep(0.001)
            return await propose_candidate(ctx)

    first, second = await asyncio.gather(run("council_a", 0.02), run("council_b", 0.001))
    assert first["agent"] == "council_a"
    assert second["agent"] == "council_b"
    assert first["proposal"] == "from-council_a"
    assert second["proposal"] == "from-council_b"


# ── Judge adapter ─────────────────────────────────────────────────────


def _judge_question(labels: tuple[str, ...] = ("proposal_0", "proposal_1", "no_valid")) -> OrchidDecisionQuestion:
    return OrchidDecisionQuestion(
        name="decision",
        kind="choice",
        instructions="Choose a proposal",
        options=labels,
    )


def _judge_state() -> OrchidDecisionState:
    return OrchidDecisionState(
        text="judge",
        payload={"items": {"propose#0": {"proposal": "A"}, "propose#1": {"proposal": "B"}}},
    )


def test_validate_council_labels() -> None:
    assert validate_council_labels(["proposal_0", "proposal_1", "no_valid"]) == (
        "proposal_0",
        "proposal_1",
        "no_valid",
    )
    for bad in (
        "proposal_0",
        ["only"],
        ["proposal_0", "proposal_0", "no_valid"],
        ["proposal_0", "proposal_1"],
        ["proposal_x", "no_valid"],
        ["other", "no_valid"],
        [1, "no_valid"],
    ):
        with pytest.raises(ValueError):
            validate_council_labels(bad)  # type: ignore[arg-type]


def test_judge_constructor_validation() -> None:
    def judge(request: JudgeRequest) -> JudgeVerdict:
        return JudgeVerdict(label=request.labels[0])

    with pytest.raises(TypeError):
        JudgeDecisionModel(None)
    with pytest.raises(TypeError):
        JudgeDecisionModel(42)
    with pytest.raises(ValueError, match="provider"):
        JudgeDecisionModel(judge, provider=" ")
    with pytest.raises(ValueError, match="model"):
        JudgeDecisionModel(judge, model=" ")
    with pytest.raises(ValueError, match="timeout"):
        JudgeDecisionModel(judge, timeout=0)
    with pytest.raises(ValueError):
        JudgeDecisionModel(judge, labels=["bad", "no_valid"])
    model = JudgeDecisionModel(judge, labels=["proposal_0", "no_valid"])
    assert model.labels == ("proposal_0", "no_valid")


@pytest.mark.asyncio
@pytest.mark.parametrize("sync", [True, False])
async def test_judge_callable_verdict_and_mapping_and_string(sync: bool) -> None:
    def sync_judge(request: JudgeRequest) -> Any:
        if sync:
            return JudgeVerdict(
                label="proposal_0",
                confidence=0.8,
                rationale="why",
                provider="judge-provider",
                model="judge-model",
                usage={"llm_calls": 2},
                latency_ms=4.0,
                probabilities={"proposal_0": 0.8},
            )

        async def inner() -> dict[str, Any]:
            return {
                "label": "proposal_1",
                "confidence": 0.7,
                "rationale": "why",
                "provider": "mapping-provider",
                "model": "mapping-model",
                "usage": {"llm_calls": 1},
                "latency_ms": 2.0,
                "probabilities": {"proposal_1": 0.7},
            }

        return inner()

    model = JudgeDecisionModel(sync_judge, labels=("proposal_0", "proposal_1", "no_valid"))
    result = await model.decide(_judge_state(), [_judge_question()])
    answer = result.answers["decision"]
    assert answer.kind == "choice"
    assert answer.value == ("proposal_0" if sync else "proposal_1")
    assert answer.confidence == pytest.approx(0.8 if sync else 0.7)
    assert result.provider == ("judge-provider" if sync else "mapping-provider")
    assert result.model == ("judge-model" if sync else "mapping-model")
    assert result.usage == {"llm_calls": 2 if sync else 1}
    assert result.latency_ms == (4.0 if sync else 2.0)

    string_model = JudgeDecisionModel(lambda request: request.labels[0], labels=["proposal_0", "no_valid"])
    string_result = await string_model.decide(_judge_state(), [_judge_question(("proposal_0", "no_valid"))])
    assert string_result.answers["decision"].value == "proposal_0"
    assert string_result.answers["decision"].confidence == 1.0


@pytest.mark.asyncio
async def test_judge_refusal_returns_refusal_answer_and_is_typed() -> None:
    model = JudgeDecisionModel(
        lambda request: {"refusal": "no valid proposals", "confidence": 0.0},
        labels=("proposal_0", "proposal_1", "no_valid"),
    )
    result = await model.decide(_judge_state(), [_judge_question()])
    answer = result.answers["decision"]
    assert answer.value is None
    assert answer.refusal == "no valid proposals"
    assert answer.name == "decision"
    verdict_model = JudgeDecisionModel(
        lambda request: JudgeVerdict(label="proposal_0", refusal="declined", confidence=0.0),
        labels=("proposal_0", "proposal_1", "no_valid"),
    )
    refused = await verdict_model.decide(_judge_state(), [_judge_question()])
    assert refused.answers["decision"].refusal == "declined"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("judge", "expected_code"),
    [
        (lambda request: {"label": "proposal_9", "confidence": 0.9}, "invalid_response"),
        (lambda request: {"label": "proposal_0", "confidence": 2.0}, "invalid_response"),
        (lambda request: {"label": "proposal_0", "confidence": True}, "invalid_response"),
        (lambda request: {"label": "proposal_0", "confidence": 0.9, "latency_ms": -1}, "invalid_response"),
        (lambda request: {"label": "proposal_0", "confidence": 0.9, "usage": {"x": -1}}, "invalid_response"),
        (
            lambda request: {"label": "proposal_0", "confidence": 0.9, "probabilities": {"other": 0.5}},
            "invalid_response",
        ),
        (lambda request: object(), "invalid_response"),
        (lambda request: (_ for _ in ()).throw(OrchidDecisionError("boom", code="refusal", provider="p")), "refusal"),
        (lambda request: (_ for _ in ()).throw(TimeoutError("slow")), "timeout"),
        (lambda request: (_ for _ in ()).throw(RuntimeError("secret")), "provider_unavailable"),
    ],
)
async def test_judge_callable_errors_are_typed_and_bounded(judge: Any, expected_code: str) -> None:
    model = JudgeDecisionModel(judge, labels=("proposal_0", "proposal_1", "no_valid"))
    with pytest.raises(OrchidDecisionError) as caught:
        await model.decide(_judge_state(), [_judge_question()])
    assert caught.value.code == expected_code
    if expected_code != "refusal":
        assert "secret" not in str(caught.value)


@pytest.mark.asyncio
async def test_judge_question_kind_and_labels_validation() -> None:
    model = JudgeDecisionModel(lambda request: {"label": request.labels[0]}, labels=("proposal_0", "no_valid"))
    with pytest.raises(ValueError):
        await model.decide(_judge_state(), [])
    bad_kind = OrchidDecisionQuestion(name="decision", kind="boolean", instructions="x")
    with pytest.raises(OrchidDecisionError) as caught:
        await model.decide(_judge_state(), [bad_kind])
    assert caught.value.code == "invalid_response"
    mismatch = OrchidDecisionQuestion(name="decision", kind="choice", options=("proposal_0", "proposal_1", "no_valid"))
    with pytest.raises(OrchidDecisionError) as caught:
        await model.decide(_judge_state(), [mismatch])
    assert caught.value.code == "invalid_response"


@pytest.mark.asyncio
async def test_judge_injected_decision_model_and_question_options_fallback() -> None:
    stub = StubDecisionModel(answers={"decision": {"choice": "proposal_1"}})
    model = JudgeDecisionModel(stub)
    result = await model.decide(_judge_state(), [_judge_question()])
    assert result.answers["decision"].value == "proposal_1"
    assert result.provider == "stub"
    assert result.model == "stub"

    low = StubDecisionModel(mode="low_confidence")
    low_result = await JudgeDecisionModel(low, labels=("proposal_0", "proposal_1", "no_valid")).decide(
        _judge_state(), [_judge_question()]
    )
    assert low_result.answers["decision"].confidence == pytest.approx(0.55)

    failing = StubDecisionModel(mode="fail")
    with pytest.raises(OrchidDecisionError) as caught:
        await JudgeDecisionModel(failing, labels=("proposal_0", "proposal_1", "no_valid")).decide(
            _judge_state(), [_judge_question()]
        )
    assert caught.value.code == "provider_unavailable"


class FixedDecisionModel(OrchidDecisionModel):
    def __init__(self, answer: OrchidDecisionAnswer | None, *, name: str = "decision") -> None:
        self.answer = answer
        self.name = name
        self.calls: list[float | None] = []

    async def decide(self, state: Any, questions: Any, *, timeout: float | None = None) -> OrchidDecisionResult:
        del state, questions
        self.calls.append(timeout)
        answers = {self.name: self.answer} if self.answer is not None else {}
        return OrchidDecisionResult(answers=answers, provider="fixed", model="fixed-model", usage={"llm_calls": 1})


@pytest.mark.asyncio
async def test_judge_injected_model_validates_answer_and_passes_timeout() -> None:
    good = FixedDecisionModel(OrchidDecisionAnswer(name="decision", kind="choice", value="proposal_0", confidence=0.9))
    model = JudgeDecisionModel(good, labels=("proposal_0", "proposal_1", "no_valid"), timeout=3.0)
    result = await model.decide(_judge_state(), [_judge_question()])
    assert result.answers["decision"].value == "proposal_0"
    assert good.calls == [3.0]

    missing = FixedDecisionModel(None)
    with pytest.raises(OrchidDecisionError) as caught:
        await JudgeDecisionModel(missing, labels=("proposal_0", "no_valid")).decide(
            _judge_state(), [_judge_question(("proposal_0", "no_valid"))]
        )
    assert caught.value.code == "invalid_response"

    bad_label = FixedDecisionModel(
        OrchidDecisionAnswer(name="decision", kind="choice", value="proposal_9", confidence=0.9)
    )
    with pytest.raises(OrchidDecisionError) as caught:
        await JudgeDecisionModel(bad_label, labels=("proposal_0", "proposal_1", "no_valid")).decide(
            _judge_state(), [_judge_question()]
        )
    assert caught.value.code == "invalid_response"

    wrong_kind = FixedDecisionModel(OrchidDecisionAnswer(name="decision", kind="boolean", value=True, confidence=0.9))
    with pytest.raises(OrchidDecisionError) as caught:
        await JudgeDecisionModel(wrong_kind, labels=("proposal_0", "proposal_1", "no_valid")).decide(
            _judge_state(), [_judge_question()]
        )
    assert caught.value.code == "invalid_response"

    refusal = FixedDecisionModel(
        OrchidDecisionAnswer(name="decision", kind="choice", value=None, confidence=0.0, refusal="nope")
    )
    refused = await JudgeDecisionModel(refusal, labels=("proposal_0", "no_valid")).decide(
        _judge_state(), [_judge_question(("proposal_0", "no_valid"))]
    )
    assert refused.answers["decision"].refusal == "nope"


@pytest.mark.asyncio
async def test_judge_callable_can_return_an_orchid_decision_result() -> None:
    result = OrchidDecisionResult(
        answers={
            "decision": OrchidDecisionAnswer(
                name="decision",
                kind="choice",
                value="proposal_1",
                confidence=0.85,
                probabilities={"proposal_1": 0.85},
            )
        },
        provider="callable-provider",
        model="callable-model",
        latency_ms=6.0,
        usage={"llm_calls": 1},
    )
    model = JudgeDecisionModel(
        lambda request: result,
        labels=("proposal_0", "proposal_1", "no_valid"),
    )
    normalized = await model.decide(_judge_state(), [_judge_question()])
    assert normalized.answers["decision"].value == "proposal_1"
    assert normalized.answers["decision"].confidence == pytest.approx(0.85)
    assert normalized.provider == "callable-provider"
    assert normalized.model == "callable-model"
    assert normalized.latency_ms == 6.0
    assert normalized.usage == {"llm_calls": 1}
    invalid_result = OrchidDecisionResult(
        answers={
            "decision": OrchidDecisionAnswer(
                name="decision",
                kind="choice",
                value="proposal_9",
                confidence=0.85,
            )
        },
        provider="p",
        model="m",
    )
    with pytest.raises(OrchidDecisionError) as caught:
        await JudgeDecisionModel(
            lambda request: invalid_result,
            labels=("proposal_0", "proposal_1", "no_valid"),
        ).decide(_judge_state(), [_judge_question()])
    assert caught.value.code == "invalid_response"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "verdict",
    [
        JudgeVerdict(label="proposal_0", confidence=0.9, latency_ms="bad"),  # type: ignore[arg-type]
        JudgeVerdict(label="proposal_0", confidence=0.9, latency_ms=-5.0),
        JudgeVerdict(label="proposal_0", confidence=0.9, latency_ms=float("inf")),
        {"label": "proposal_0", "confidence": 0.9, "latency_ms": float("inf")},
        {"label": "proposal_0", "confidence": 0.9, "latency_ms": "bad"},
        {"label": "proposal_0", "confidence": 0.9, "usage": {1: 2, "x": 3}},
        {"label": "proposal_0", "confidence": 0.9, "probabilities": {"proposal_0": float("nan")}},
        JudgeVerdict(label="proposal_0", confidence=10**400),
        JudgeVerdict(label="proposal_0", confidence=0.9, latency_ms=10**400),
        {"label": "proposal_0", "confidence": 0.9, "latency_ms": 10**400},
    ],
)
async def test_judge_callable_malformed_latency_and_usage_are_typed_errors(verdict: Any) -> None:
    model = JudgeDecisionModel(
        lambda request: verdict,
        labels=("proposal_0", "proposal_1", "no_valid"),
    )
    with pytest.raises(OrchidDecisionError) as caught:
        await model.decide(_judge_state(), [_judge_question()])
    assert caught.value.code == "invalid_response"


class RawModelResult(OrchidDecisionModel):
    def __init__(self, result: OrchidDecisionResult) -> None:
        self.result = result

    async def decide(self, state: Any, questions: Any, *, timeout: float | None = None) -> OrchidDecisionResult:
        del state, questions, timeout
        return self.result


@pytest.mark.asyncio
async def test_judge_injected_model_result_bounds_usage_probabilities_refusal_and_latency() -> None:
    huge_usage = OrchidDecisionResult(
        answers={
            "decision": OrchidDecisionAnswer(
                name="decision",
                kind="choice",
                value="proposal_0",
                confidence=0.9,
                probabilities={"proposal_0": 0.9},
            )
        },
        provider="raw",
        model="raw-model",
        latency_ms=1.0,
        usage={"x": 10**30, "y": 5},
    )
    normalized = await JudgeDecisionModel(
        RawModelResult(huge_usage),
        labels=("proposal_0", "proposal_1", "no_valid"),
    ).decide(_judge_state(), [_judge_question()])
    assert normalized.usage == {"x": 1_000_000_000_000, "y": 5}

    bad_probs = OrchidDecisionResult(
        answers={
            "decision": OrchidDecisionAnswer(
                name="decision",
                kind="choice",
                value="proposal_0",
                confidence=0.9,
                probabilities={"proposal_0": 0.9, "bogus": 0.1},
            )
        },
        provider="raw",
        model="raw-model",
    )
    with pytest.raises(OrchidDecisionError) as caught:
        await JudgeDecisionModel(
            RawModelResult(bad_probs),
            labels=("proposal_0", "proposal_1", "no_valid"),
        ).decide(_judge_state(), [_judge_question()])
    assert caught.value.code == "invalid_response"

    long_refusal = OrchidDecisionResult(
        answers={
            "decision": OrchidDecisionAnswer(
                name="decision",
                kind="choice",
                value=None,
                confidence=0.0,
                refusal="r" * 500,
            )
        },
        provider="raw",
        model="raw-model",
    )
    refused = await JudgeDecisionModel(
        RawModelResult(long_refusal),
        labels=("proposal_0", "proposal_1", "no_valid"),
    ).decide(_judge_state(), [_judge_question()])
    assert refused.answers["decision"].refusal is not None
    assert len(refused.answers["decision"].refusal) == 300


# ── Imports / boundaries ──────────────────────────────────────────────


def test_council_package_direct_imports_respect_boundaries() -> None:
    package = Path(__file__).resolve().parents[2] / "src" / "orchid_coding" / "council"
    offenders: list[str] = []
    for path in sorted(package.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                modules = [node.module]
            else:
                continue
            for module in modules:
                if module.startswith("orchid_ai.core") or module.split(".")[0] in {
                    "openai",
                    "anthropic",
                    "langchain",
                    "langchain_core",
                    "orchid_api",
                    "orchid_cli",
                }:
                    offenders.append(f"{path.name}: {module}")
    assert offenders == []
    assert CouncilConfigError is not None
