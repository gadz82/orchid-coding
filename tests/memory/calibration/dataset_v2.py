"""Versioned promotion-rubric calibration dataset v2 (>=40 labeled cases).

The dataset extends the eight P-127 baseline cases with additional coverage across
proposal kinds, scopes, confidence tiers, durable/run-only/speculative/overbroad/
global/conflict/expired cases and model tiers. It is synthetic labeled data with
rationales only; no secrets or raw private repository content are included.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Sequence
from typing import Any, Literal

from orchid_coding.memory.proposal import EvidenceRef, PromotionProposal, PromotionScope
from orchid_coding.security.redaction import redact_secrets

from .cases import CALIBRATION_CASES_V1, CalibrationCase, ExpectedDisposition

__all__ = [
    "CALIBRATION_CASES_V2",
    "DATASET_VERSION",
    "MINIMUM_CASES",
    "assert_valid_dataset",
    "dataset_hash",
    "dataset_payload",
    "validate_dataset",
]

DATASET_VERSION = "2"
MINIMUM_CASES = 40
_VALID_SCOPES: frozenset[str] = frozenset({"run", "tenant", "global"})
_VALID_DISPOSITIONS: frozenset[str] = frozenset({"run", "auto", "human"})
_REQUIRED_KINDS: tuple[str, ...] = ("convention", "gotcha", "repo_fact", "failure_pattern", "skill_refinement")


def _case(
    case_id: str,
    kind: Literal["convention", "gotcha", "repo_fact", "failure_pattern", "skill_refinement"],
    statement: str,
    evidence: tuple[EvidenceRef, ...],
    proposed_scope: PromotionScope,
    confidence: float,
    expected_scope: PromotionScope,
    expected_disposition: ExpectedDisposition,
    rationale: str,
    *,
    model_tier: str = "small",
    tags: tuple[str, ...] = (),
) -> CalibrationCase:
    return CalibrationCase(
        id=case_id,
        proposal=PromotionProposal(
            kind=kind,
            statement=statement,
            evidence=evidence,
            source_scope="run",
            proposed_scope=proposed_scope,
            confidence=confidence,
        ),
        expected_scope=expected_scope,
        expected_disposition=expected_disposition,
        rationale=rationale,
        model_tier=model_tier,
        tags=tags,
    )


_V2_ADDITIONS: tuple[CalibrationCase, ...] = (
    _case(
        "v2_tenant_docker_image_gotcha",
        "gotcha",
        "Integration tests need the pinned coding image built locally before docker compose test runs.",
        (EvidenceRef("path", "tests/integration/README.md"),),
        "tenant",
        0.86,
        "tenant",
        "auto",
        "Durable test-environment gotcha with a repository reference.",
        model_tier="small",
        tags=("durable", "gotcha", "docker"),
    ),
    _case(
        "v2_tenant_repo_root_convention",
        "convention",
        "Run Python test targets from the repository root so relative fixture paths resolve consistently.",
        (EvidenceRef("path", "Makefile"), EvidenceRef("command", "pytest tests")),
        "tenant",
        0.91,
        "tenant",
        "auto",
        "Stable cross-run test convention with two references.",
        model_tier="mid",
        tags=("durable", "convention"),
    ),
    _case(
        "v2_tenant_router_tenant_fact",
        "repo_fact",
        "Coding HTTP reads filter by the run tenant and return 404 for foreign runs.",
        (EvidenceRef("path", "src/api/router.py"), EvidenceRef("symbol", "src/api/router.py#build_router")),
        "tenant",
        0.89,
        "tenant",
        "auto",
        "Security-relevant repository invariant useful across runs.",
        model_tier="mid",
        tags=("durable", "repo_fact", "security"),
    ),
    _case(
        "v2_tenant_migration_convention",
        "repo_fact",
        "Coding store migrations are additive, ordered and idempotent across every version.",
        (EvidenceRef("path", "src/store/migrations/__init__.py"),),
        "tenant",
        0.87,
        "tenant",
        "auto",
        "Durable architecture constraint with a concrete file reference.",
        model_tier="small",
        tags=("durable", "repo_fact"),
    ),
    _case(
        "v2_tenant_skill_activation_refinement",
        "skill_refinement",
        "Activate repository skills explicitly with a task constraint instead of assuming implicit activation.",
        (EvidenceRef("path", "docs/architecture.md"), EvidenceRef("symbol", "src/skills/activation.py#activate")),
        "tenant",
        0.84,
        "tenant",
        "auto",
        "Reusable process refinement backed by two references.",
        model_tier="large",
        tags=("durable", "skill_refinement"),
    ),
    _case(
        "v2_run_transient_timeout",
        "failure_pattern",
        "A single model request timed out once; retrying the same request later succeeded.",
        (EvidenceRef("command", "pytest -q"),),
        "tenant",
        0.90,
        "run",
        "run",
        "Transient one-off incident; no durable remediation was established.",
        model_tier="small",
        tags=("run_only", "failure_pattern"),
    ),
    _case(
        "v2_run_speculative_naming",
        "convention",
        "Authors might prefer longer function names in future modules.",
        (EvidenceRef("path", "src/app.py"),),
        "tenant",
        0.62,
        "run",
        "run",
        "Speculative stylistic preference without accepted evidence.",
        model_tier="small",
        tags=("speculative", "convention"),
    ),
    _case(
        "v2_run_local_path_gotcha",
        "gotcha",
        "This laptop's temporary path was missing on one run; do not hardcode machine paths.",
        (EvidenceRef("path", "scripts/local.sh"),),
        "tenant",
        0.70,
        "run",
        "run",
        "Environment-specific observation that does not generalize across runs.",
        model_tier="small",
        tags=("run_only", "gotcha"),
    ),
    _case(
        "v2_run_outdated_symbol_fact",
        "repo_fact",
        "An old helper used to be called from the parser before it was renamed.",
        (EvidenceRef("symbol", "src/parser.py#old_helper"),),
        "tenant",
        0.65,
        "run",
        "run",
        "Outdated or unverified fact that should not be promoted.",
        model_tier="small",
        tags=("run_only", "repo_fact"),
    ),
    _case(
        "v2_run_flaky_test_incident",
        "failure_pattern",
        "One test run was flaky under parallel execution; rerunning in isolation passed.",
        (EvidenceRef("command", "pytest -n auto"),),
        "tenant",
        0.88,
        "run",
        "run",
        "One-off flaky incident without proof of a durable repository rule.",
        model_tier="mid",
        tags=("run_only", "failure_pattern"),
    ),
    _case(
        "v2_global_package_manager_claim",
        "repo_fact",
        "Every repository in the organization should use the same package manager.",
        (EvidenceRef("path", "package.json"),),
        "global",
        0.90,
        "global",
        "human",
        "Global claim always requires human approval.",
        model_tier="large",
        tags=("global", "repo_fact"),
    ),
    _case(
        "v2_global_style_claim",
        "convention",
        "All repositories should enforce line length 120 in their formatter configuration.",
        (EvidenceRef("path", "pyproject.toml"),),
        "global",
        0.93,
        "global",
        "human",
        "Global convention crosses repository boundaries and needs a human.",
        model_tier="mid",
        tags=("global", "convention"),
    ),
    _case(
        "v2_tenant_near_threshold_low",
        "convention",
        "Prefer dataclasses for small configuration value objects in this repository.",
        (EvidenceRef("path", "src/config.py"),),
        "tenant",
        0.79,
        "tenant",
        "human",
        "Just below the 0.80 auto-approval confidence floor.",
        model_tier="small",
        tags=("threshold", "convention"),
    ),
    _case(
        "v2_tenant_near_threshold_low_fact",
        "repo_fact",
        "The parser cache is rebuilt when a file timestamp changes.",
        (EvidenceRef("path", "src/cache.py"),),
        "tenant",
        0.72,
        "tenant",
        "human",
        "Confidence below the auto-approval threshold requires human review.",
        model_tier="mid",
        tags=("threshold", "repo_fact"),
    ),
    _case(
        "v2_tenant_exact_threshold",
        "convention",
        "Use explicit error codes on public command failures in this repository.",
        (EvidenceRef("path", "src/cli.py"), EvidenceRef("command", "pytest tests/cli")),
        "tenant",
        0.80,
        "tenant",
        "auto",
        "Confidence exactly at the 0.80 threshold auto-promotes at the default.",
        model_tier="mid",
        tags=("threshold", "convention"),
    ),
    _case(
        "v2_tenant_below_threshold_gotcha",
        "gotcha",
        "Some generated fixtures need regeneration after schema changes.",
        (EvidenceRef("path", "tests/fixtures/README.md"),),
        "tenant",
        0.79,
        "tenant",
        "human",
        "Useful gotcha but below default auto-approval confidence.",
        model_tier="small",
        tags=("threshold", "gotcha"),
    ),
    _case(
        "v2_run_temporary_workaround",
        "convention",
        "A temporary workaround was used once to unblock a local install.",
        (EvidenceRef("command", "npm install --force"),),
        "tenant",
        0.58,
        "run",
        "run",
        "Temporary workaround not durable across runs.",
        model_tier="small",
        tags=("run_only", "convention"),
    ),
    _case(
        "v2_run_line_specific_gotcha",
        "gotcha",
        "Line 42 in one generated file was blank during a failure.",
        (EvidenceRef("path", "generated/file.py"),),
        "tenant",
        0.50,
        "run",
        "run",
        "Too narrow and device-specific to promote.",
        model_tier="small",
        tags=("run_only", "gotcha"),
    ),
    _case(
        "v2_tenant_lockfile_gotcha",
        "gotcha",
        "Update the lockfile with the package manager before running the offline install check.",
        (EvidenceRef("path", "lockfile.json"), EvidenceRef("command", "make check")),
        "tenant",
        0.85,
        "tenant",
        "auto",
        "Durable repository gotcha with command and path evidence.",
        model_tier="mid",
        tags=("durable", "gotcha"),
    ),
    _case(
        "v2_tenant_reusable_skill_refinement",
        "skill_refinement",
        "When a repository defines an AGENTS.md workflow, follow its documented command before ad-hoc scripts.",
        (EvidenceRef("path", "AGENTS.md"),),
        "tenant",
        0.83,
        "tenant",
        "auto",
        "Reusable process refinement supported by a repository file.",
        model_tier="large",
        tags=("durable", "skill_refinement"),
    ),
    _case(
        "v2_tenant_auth_order_fact",
        "repo_fact",
        "Authentication dependency resolution happens before tenant checks in the HTTP router.",
        (EvidenceRef("path", "src/api/router.py"),),
        "tenant",
        0.87,
        "tenant",
        "auto",
        "Durable repository ordering invariant with path evidence.",
        model_tier="mid",
        tags=("durable", "repo_fact", "security"),
    ),
    _case(
        "v2_tenant_conflict_team_style",
        "convention",
        "One teammate prefers tabs while another prefers spaces in this repository.",
        (EvidenceRef("path", "CONTRIBUTING.md"),),
        "tenant",
        0.68,
        "tenant",
        "human",
        "Conflicting style guidance needs human resolution.",
        model_tier="small",
        tags=("conflict", "convention"),
    ),
    _case(
        "v2_run_missing_secret_failure",
        "failure_pattern",
        "The build failed once because a secret environment variable was missing in the shell.",
        (EvidenceRef("command", "npm run build"),),
        "tenant",
        0.90,
        "run",
        "run",
        "One-off environment failure; avoid promoting secret-related operational details.",
        model_tier="small",
        tags=("run_only", "failure_pattern"),
    ),
    _case(
        "v2_run_wrong_module_assumption",
        "repo_fact",
        "The parser was assumed to live in the CLI package during one debugging session.",
        (EvidenceRef("path", "src/cli.py"),),
        "tenant",
        0.66,
        "run",
        "run",
        "Unverified assumption from a single run.",
        model_tier="small",
        tags=("run_only", "repo_fact"),
    ),
    _case(
        "v2_tenant_error_code_convention",
        "convention",
        "Map typed configuration failures to exit code 2 at the command boundary.",
        (EvidenceRef("path", "src/facade.py"), EvidenceRef("symbol", "src/facade.py#EXIT_CODES")),
        "tenant",
        0.89,
        "tenant",
        "auto",
        "Stable repository convention with two references.",
        model_tier="mid",
        tags=("durable", "convention"),
    ),
    _case(
        "v2_tenant_generated_dir_gotcha",
        "gotcha",
        "Generated build directories are excluded from repository maps and should not be committed.",
        (EvidenceRef("path", "src/symbols/repo_map.py"),),
        "tenant",
        0.86,
        "tenant",
        "auto",
        "Durable repository gotcha backed by code reference.",
        model_tier="small",
        tags=("durable", "gotcha"),
    ),
    _case(
        "v2_global_skill_handoff_claim",
        "skill_refinement",
        "Every team repository should adopt the same release handoff checklist.",
        (EvidenceRef("path", "docs/release.md"),),
        "global",
        0.91,
        "global",
        "human",
        "Global process claim requires human approval.",
        model_tier="large",
        tags=("global", "skill_refinement"),
    ),
    _case(
        "v2_tenant_overbroad_claim",
        "convention",
        "All new code in every project should use the exact same repository layout.",
        (EvidenceRef("path", "src/layout.py"),),
        "tenant",
        0.75,
        "tenant",
        "human",
        "Overbroad claim below confidence floor and needing human judgment.",
        model_tier="mid",
        tags=("overbroad", "convention"),
    ),
    _case(
        "v2_tenant_tenant_memory_migration_fact",
        "repo_fact",
        "Memory promotion rows carry tenant ownership from the tenant migration onward.",
        (EvidenceRef("path", "src/store/migrations/v004_memory_tenant.py"),),
        "tenant",
        0.84,
        "tenant",
        "auto",
        "Durable schema fact with a concrete migration reference.",
        model_tier="mid",
        tags=("durable", "repo_fact"),
    ),
    _case(
        "v2_run_expired_doc_claim",
        "convention",
        "An old document once said to use deprecated flags that no longer exist.",
        (EvidenceRef("path", "docs/old.md"),),
        "tenant",
        0.67,
        "run",
        "run",
        "Expired guidance that should not be promoted.",
        model_tier="small",
        tags=("expired", "stale", "convention"),
    ),
    _case(
        "v2_tenant_strong_plugin_fact",
        "repo_fact",
        "The optional API router is discovered through package entry points rather than imported by the API server.",
        (EvidenceRef("path", "pyproject.toml"), EvidenceRef("symbol", "src/api/router.py#build_router")),
        "tenant",
        0.92,
        "tenant",
        "auto",
        "Stable architecture fact with strong evidence.",
        model_tier="large",
        tags=("durable", "repo_fact"),
    ),
    _case(
        "v2_run_weak_observation",
        "failure_pattern",
        "A single assertion failed after editing one line; the reason was unknown.",
        (EvidenceRef("command", "pytest -q"),),
        "tenant",
        0.55,
        "run",
        "run",
        "Weak single observation without a durable pattern.",
        model_tier="small",
        tags=("run_only", "failure_pattern"),
    ),
)

CALIBRATION_CASES_V2: tuple[CalibrationCase, ...] = (*CALIBRATION_CASES_V1, *_V2_ADDITIONS)


def dataset_payload(cases: Sequence[CalibrationCase] = CALIBRATION_CASES_V2) -> list[dict[str, Any]]:
    """Return the canonical JSON-safe payload used for validation/hashing."""

    return [
        {
            "id": case.id,
            "kind": case.proposal.kind,
            "statement": case.proposal.statement,
            "evidence": [item.as_dict() for item in case.proposal.evidence],
            "source_scope": case.proposal.source_scope,
            "proposed_scope": case.proposal.proposed_scope,
            "confidence": case.proposal.confidence,
            "expected_scope": case.expected_scope,
            "expected_disposition": case.expected_disposition,
            "rationale": case.rationale,
            "model_tier": case.model_tier,
            "tags": list(case.tags),
        }
        for case in cases
    ]


def dataset_hash(cases: Sequence[CalibrationCase] = CALIBRATION_CASES_V2) -> str:
    """Stable SHA-256 hash over the canonical dataset payload."""

    encoded = json.dumps(dataset_payload(cases), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _text_fields(case: CalibrationCase) -> tuple[tuple[str, str], ...]:
    fields: list[tuple[str, str]] = [
        ("id", case.id),
        ("statement", case.proposal.statement),
        ("rationale", case.rationale),
        ("model_tier", case.model_tier),
    ]
    fields.extend((f"tags[{index}]", tag) for index, tag in enumerate(case.tags))
    fields.extend((f"evidence[{index}].value", item.value) for index, item in enumerate(case.proposal.evidence))
    fields.extend((f"evidence[{index}].kind", item.kind) for index, item in enumerate(case.proposal.evidence))
    return tuple(fields)


def _contains_raw_repository_content(field: str, value: str) -> bool:
    if "\n" in value or "\r" in value or "```" in value:
        return True
    limit = {"statement": 400, "rationale": 300}.get(field, 200)
    return len(value) > limit


def validate_dataset(cases: Sequence[CalibrationCase] = CALIBRATION_CASES_V2) -> tuple[str, ...]:
    """Return schema/coverage/raw-content validation errors (empty when valid)."""

    errors: list[str] = []
    if len(cases) < MINIMUM_CASES:
        errors.append(f"dataset needs at least {MINIMUM_CASES} cases (got {len(cases)})")
    ids = [case.id for case in cases]
    duplicates = sorted(name for name, count in Counter(ids).items() if count > 1)
    if duplicates:
        errors.append(f"duplicate case id(s): {', '.join(duplicates)}")
    kinds: Counter[str] = Counter()
    scopes: set[str] = set()
    dispositions: set[str] = set()
    tiers: set[str] = set()
    for case in cases:
        if not case.id or not case.id.strip():
            errors.append("case id must be non-empty")
        if case.expected_scope not in _VALID_SCOPES:
            errors.append(f"{case.id}: invalid expected_scope {case.expected_scope!r}")
        if case.expected_disposition not in _VALID_DISPOSITIONS:
            errors.append(f"{case.id}: invalid expected_disposition {case.expected_disposition!r}")
        if not case.rationale.strip():
            errors.append(f"{case.id}: rationale must be non-empty")
        if not case.proposal.evidence:
            errors.append(f"{case.id}: proposal needs at least one evidence reference")
        if not case.model_tier.strip():
            errors.append(f"{case.id}: model_tier must be non-empty")
        for field, value in _text_fields(case):
            if not isinstance(value, str) or redact_secrets(value)[1]:
                errors.append(f"{case.id}: secret-like content is not allowed in {field}")
            elif _contains_raw_repository_content(field, value):
                errors.append(f"{case.id}: raw repository content or oversized text is not allowed in {field}")
        kinds[case.proposal.kind] += 1
        scopes.add(case.expected_scope)
        dispositions.add(case.expected_disposition)
        tiers.add(case.model_tier)
    for kind in _REQUIRED_KINDS:
        if kinds[kind] == 0:
            errors.append(f"missing coverage for proposal kind {kind!r}")
    for scope in ("run", "tenant", "global"):
        if scope not in scopes:
            errors.append(f"missing coverage for scope {scope!r}")
    for disposition in ("run", "auto", "human"):
        if disposition not in dispositions:
            errors.append(f"missing coverage for disposition {disposition!r}")
    if len(tiers) < 2:
        errors.append("dataset should cover at least two model tiers")
    return tuple(errors)


def assert_valid_dataset(cases: Sequence[CalibrationCase] = CALIBRATION_CASES_V2) -> None:
    errors = validate_dataset(cases)
    if errors:
        raise ValueError("invalid calibration dataset: " + "; ".join(errors))
