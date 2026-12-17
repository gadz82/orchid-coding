"""Focused v2 compatibility contracts across config, CLI, store, routes and opt-out paths."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import aiosqlite
import pytest
from langchain_core.messages import AIMessage
from typer.testing import CliRunner

from orchid_coding.agents import CodingRole
from orchid_coding.cli.app import build_app
from orchid_coding.config.loader import CodingConfigError, load_coding_config
from orchid_coding.config.schema import (
    LimitsConfig,
    PromotionConfig,
    PromotionRubricConfig,
    ReviewConfig,
)
from orchid_coding.facade import CodingFacadeError, OrchidCodingAgent
from orchid_coding.memory import EvidenceRef, MemoryGate, PromotionProposal
from orchid_coding.report import (
    HMACReportSigner,
    ReportBuilder,
    ReportIntegrityVerifier,
    StaticSigningKeyProvider,
    compute_report_integrity,
    render_markdown_with_integrity,
)
from orchid_coding.run.orchestrator import CodingOrchestrator
from orchid_coding.store import OrchidSQLiteCodingStore
from orchid_coding.store.migrations import MIGRATIONS, v001_initial
from orchid_coding.store.redacting import redacting_store
from orchid_coding.symbols import RepoMapBuilder, SymbolCache
from tests.cli.test_commands import FakeFacade, make_result
from tests.run.test_orchestrator import (
    IMPLEMENTER_MODEL,
    FakeApplierFactory,
    FakeClock,
    FakeModelFactory,
    FakeSandbox,
    FakeStore,
    _context,
    _implementer_json,
    _ok,
    _real_assembler,
    _roles,
    _task,
)
from tests.test_report import RUN_ID as REPORT_RUN_ID
from tests.test_report import fixed_clock
from tests.test_report import make_store as make_report_store

NOW = "2026-12-16T10:00:00+00:00"
LATER = "2026-12-16T10:02:00+00:00"
VERIFY_KEY = "v2-contract-report-signing-key"


def _write_text(root: Path, relative: str, content: str) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _serialized_map(repo_map: Any) -> list[dict[str, Any]]:
    return [
        {
            "path": entry.path,
            "module_doc": entry.module_doc,
            "imports": list(entry.imports),
            "symbols": [symbol.to_payload() for symbol in entry.symbols],
            "resolved_by": entry.resolved_by,
        }
        for entry in repo_map.files
    ]


def _write_verify_report(
    tmp_path: Path, *, signed: bool = False, name: str = "report.md"
) -> tuple[Path, dict[str, Any]]:
    body = "# Coding run run-1\n\n- Status: completed\n"
    summary: dict[str, Any] = {"run": {"id": "run-1"}}
    signer = HMACReportSigner(StaticSigningKeyProvider(VERIFY_KEY)) if signed else None
    integrity = compute_report_integrity(run_id="run-1", markdown_body=body, summary=summary, signer=signer)
    summary["integrity"] = dict(integrity)
    path = tmp_path / name
    path.write_text(render_markdown_with_integrity(body, integrity), encoding="utf-8")
    sidecar = path.with_name(f"{path.stem}.sig.json")
    if signed:
        sidecar.write_text(json.dumps(integrity, sort_keys=True), encoding="utf-8")
    elif sidecar.exists():
        sidecar.unlink()
    return path, integrity


# ── Configuration and explicit model resolution ──────────────────────────


def test_v1_explicit_config_validates_unchanged_and_v2_defaults_are_off(tmp_path: Path) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    home = tmp_path / "home"
    config_path = tmp_path / "agents.yaml"
    config_path.write_text(
        "\n".join(
            [
                "agents:",
                "  planner:",
                "    description: Planner",
                "    prompt: Plan.",
                "    llm: {model: test/fake}",
                "  implementer:",
                "    description: Implementer",
                "    prompt: Implement.",
                "    llm: {model: test/fake}",
                "  verifier:",
                "    description: Verifier",
                "    prompt: Verify.",
                "    llm: {model: test/fake}",
                "coding:",
                "  workspace:",
                f"    repository: {repository}",
                f"    worktree_root: {tmp_path / 'worktrees'}",
                "  roles:",
                "    planner: {agent: planner}",
                "    implementer: {agent: implementer}",
                "    verifier: {agent: verifier}",
                "  compat: {read_agents_md: false, read_skill_md: false}",
                "  memory: {promotion: {enabled: false}}",
                "  rag: {enabled: false}",
                "  review: {mode: 'off'}",
                "  store:",
                f"    path: {tmp_path / 'coding.db'}",
                "",
            ]
        ),
        encoding="utf-8",
    )

    loaded = load_coding_config(config_path, home=home, validate_targets=False)
    config = loaded.config

    assert config.roles is not None
    assert config.review.mode == "off"
    assert config.review.pool is None
    assert config.council is None
    assert config.memory is not None and config.memory.promotion.enabled is False
    assert config.rag.enabled is False
    assert config.events.retention_events == 5000
    assert config.events.heartbeat_seconds == 15.0
    assert config.cache.max_entries == 50_000
    assert config.report.integrity.sign is False
    assert config.report.integrity.key_file is None
    assert config.report.integrity.key_env == "ORCHID_CODING_REPORT_SIGNING_KEY"
    assert loaded.missing_models == ()


def test_v2_preset_supplies_omitted_roles_and_fails_closed_without_a_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.delenv("ORCHID_CODING_MODEL", raising=False)

    missing = load_coding_config(repository=repository, home=home, env={}, validate_targets=False)
    assert missing.config.roles is not None
    assert missing.config.roles.planner.agent == "planner"
    assert missing.config.roles.implementer.agent == "implementer"
    assert missing.config.roles.verifier.agent == "verifier"
    assert missing.config.roles.reviewer is None
    assert missing.missing_models == ("planner", "implementer", "verifier")
    assert missing.resolved_models == {}

    resolved = load_coding_config(
        repository=repository,
        home=home,
        env={"ORCHID_CODING_MODEL": "test/v2-model"},
        validate_targets=False,
    )
    assert resolved.missing_models == ()
    assert resolved.resolved_models == {
        "planner": "test/v2-model",
        "implementer": "test/v2-model",
        "verifier": "test/v2-model",
    }
    assert resolved.config.report.integrity.sign is False

    with pytest.raises(CodingFacadeError) as fail_closed:
        OrchidCodingAgent.from_config_path(None, repository=repository, home=home)
    assert fail_closed.value.code == "model_not_configured"
    assert fail_closed.value.exit_code == 2
    assert not (home / ".orchid").exists()


def test_decisions_valid_points_load_and_unknown_or_spurious_options_fail(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    valid = tmp_path / "valid.yaml"
    valid.write_text(
        "coding:\n"
        "  enabled: false\n"
        "decision_models:\n"
        "  risk_stub:\n"
        "    protocol: stub\n"
        "    stub:\n"
        "      answers:\n"
        "        diff_risk: {choice: medium}\n"
        "        council_invocation: {value: true}\n"
        "decisions:\n"
        "  points:\n"
        "    diff_risk: {model: risk_stub}\n"
        "    council_invocation: {model: risk_stub}\n",
        encoding="utf-8",
    )
    loaded = load_coding_config(valid, home=home, validate_targets=False)
    assert loaded.config.enabled is False
    assert loaded.config.council is None

    unknown = tmp_path / "unknown.yaml"
    unknown.write_text(
        "coding:\n"
        "  enabled: false\n"
        "decision_models:\n"
        "  risk_stub:\n"
        "    protocol: stub\n"
        "    stub:\n"
        "      answers:\n"
        "        diff_risk: {choice: medium}\n"
        "decisions:\n"
        "  points:\n"
        "    not_a_point: {model: risk_stub}\n",
        encoding="utf-8",
    )
    with pytest.raises(CodingConfigError) as missing_point:
        load_coding_config(unknown, home=home, validate_targets=False)
    assert missing_point.value.code == "config_invalid"
    assert "unknown decision point" in str(missing_point.value)

    spurious = tmp_path / "spurious.yaml"
    spurious.write_text(
        "coding:\n"
        "  enabled: false\n"
        "decision_models:\n"
        "  risk_stub:\n"
        "    protocol: stub\n"
        "    stub:\n"
        "      answers:\n"
        "        diff_risk: {choice: medium}\n"
        "decisions:\n"
        "  points:\n"
        "    diff_risk:\n"
        "      model: risk_stub\n"
        "      options: {unexpected: true}\n",
        encoding="utf-8",
    )
    with pytest.raises(CodingConfigError) as options:
        load_coding_config(spurious, home=home, validate_targets=False)
    assert options.value.code == "config_invalid"
    assert "does not accept options" in str(options.value)


# ── CLI regression matrix and additive commands ──────────────────────────


def test_cli_existing_commands_json_and_exit_codes_stay_stable_with_watch_and_verify(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    facade = FakeFacade()
    facade.result = make_result()
    facade.status_result = make_result()
    app = build_app(lambda _config, _repository: facade)
    runner = CliRunner()

    help_output = runner.invoke(app, ["--help"]).output
    for command in (
        "run",
        "status",
        "show",
        "report",
        "approve",
        "reject",
        "abort",
        "feedback",
        "watch",
        "verify",
        "map",
        "quota",
        "memory",
        "host-tools",
        "interactive",
    ):
        assert command in help_output

    status = runner.invoke(app, ["status", "run-1", "--json", "--color", "always"])
    assert status.exit_code == 0, status.output
    status_payload = json.loads(status.output)
    assert status_payload["run_id"] == "run-1"
    assert {"run_id", "status", "branch", "base_sha", "head_sha", "tasks"} <= set(status_payload)
    assert "\x1b[" not in status.output

    run = runner.invoke(app, ["run", "--goal", "Fix", "--json"])
    assert run.exit_code == 0, run.output
    run_payload = json.loads(run.output)
    assert run_payload["run_id"] == "run-1"
    assert run_payload["status"] == "completed"
    assert "\x1b[" not in run.output

    report = runner.invoke(app, ["report", "run-1", "--output", "json"])
    assert report.exit_code == 0, report.output
    report_payload = json.loads(report.output)
    assert report_payload["run"]["id"] == "run-1"
    assert report_payload["integrity"]["version"] == "orchid-coding-report-v1"
    assert report_payload["integrity"]["signed"] is False
    assert "\x1b[" not in report.output

    watch = runner.invoke(app, ["watch", "run-1", "--json"])
    assert watch.exit_code == 0, watch.output
    assert json.loads(watch.output.strip())["type"] == "run.status"
    assert "\x1b[" not in watch.output

    facade.status_error = TypeError("boom")
    failing = runner.invoke(app, ["status", "run-1", "--json"])
    assert failing.exit_code == 1
    facade.status_error = None
    from orchid_coding.facade import CodingFacadeError

    facade.status_error = CodingFacadeError("run_not_found", "missing")
    not_found = runner.invoke(app, ["status", "missing"])
    assert not_found.exit_code == 5

    unsigned, _ = _write_verify_report(tmp_path, signed=False)
    valid = runner.invoke(build_app(), ["verify", str(unsigned), "--json"])
    assert valid.exit_code == 0
    assert json.loads(valid.output)["valid"] is True
    unsigned.write_text(unsigned.read_text(encoding="utf-8").replace("completed", "failed"), encoding="utf-8")
    tampered = runner.invoke(build_app(), ["verify", str(unsigned), "--json"])
    assert tampered.exit_code == 3
    assert json.loads(tampered.output)["code"] == "report_integrity_invalid"
    missing_file = runner.invoke(build_app(), ["verify", str(tmp_path / "missing.md"), "--json"])
    assert missing_file.exit_code == 5
    assert json.loads(missing_file.output)["error"] == "report_not_found"

    signed, _ = _write_verify_report(tmp_path, signed=True, name="signed.md")
    monkeypatch.delenv("ORCHID_CODING_REPORT_SIGNING_KEY", raising=False)
    missing_key = runner.invoke(build_app(), ["verify", str(signed), "--json"])
    assert missing_key.exit_code == 2
    assert json.loads(missing_key.output)["code"] == "report_signing_key_missing"


# ── Migrations, additive store port and redaction ────────────────────────


@pytest.mark.asyncio
async def test_migrations_v001_v006_are_ordered_idempotent_and_keep_old_rows(tmp_path: Path) -> None:
    assert [module.VERSION for module in MIGRATIONS] == ["001", "002", "003", "004", "005", "006"]
    path = tmp_path / "coding.db"
    async with aiosqlite.connect(path) as connection:
        await v001_initial.up(connection)
        await connection.execute(
            """
            CREATE TABLE _coding_migrations (
                version TEXT PRIMARY KEY,
                description TEXT NOT NULL DEFAULT '',
                applied_at TEXT NOT NULL
            )
            """
        )
        await connection.execute(
            "INSERT INTO _coding_migrations (version, description, applied_at) VALUES (?, ?, ?)",
            ("001", v001_initial.DESCRIPTION, NOW),
        )
        await connection.execute(
            """
            INSERT INTO coding_runs (
                id, goal, status, workspace_path, base_ref, base_sha, branch,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "run-legacy",
                "Legacy goal",
                "completed",
                "/worktrees/legacy",
                "main",
                "a" * 40,
                "feat/legacy",
                NOW,
                LATER,
            ),
        )
        await connection.commit()

    store = OrchidSQLiteCodingStore(path)
    await store.open()
    try:
        run = await store.get_run("run-legacy")
        connection = sqlite3.connect(path)
        try:
            versions = [
                row[0]
                for row in connection.execute("SELECT version FROM _coding_migrations ORDER BY version").fetchall()
            ]
        finally:
            connection.close()
        assert versions == ["001", "002", "003", "004", "005", "006"]
        assert run is not None and run.goal == "Legacy goal"
        assert run.tenant_key is None

        connection = sqlite3.connect(path)
        try:
            tables = {
                row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
            }
            symbol_columns = {row[1] for row in connection.execute("PRAGMA table_info(coding_symbol_cache)")}
            event_columns = {row[1] for row in connection.execute("PRAGMA table_info(coding_run_events)")}
        finally:
            connection.close()
        assert {"coding_run_events", "coding_symbol_cache"} <= tables
        assert {
            "backend_version",
            "scope_hash",
            "target_include_hash",
            "target_exclude_hash",
            "last_used_at",
        } <= symbol_columns
        assert {"run_id", "seq", "event_type", "payload", "created_at"} <= event_columns
        for method in (
            "append_run_event",
            "list_run_events",
            "run_event_bounds",
            "list_symbol_cache",
            "list_symbol_cache_paths",
            "delete_symbol_cache",
            "prune_symbol_cache",
            "symbol_cache_stats",
        ):
            assert callable(getattr(store, method, None))

        secret = "sk-" + "z" * 24
        wrapped = redacting_store(store)
        await wrapped.append_run_event(
            "run-legacy",
            "run.started",
            {"status": "running", "detail": f"token {secret}"},
            at=NOW,
            retention_limit=10,
        )
        events = await wrapped.list_run_events("run-legacy")
        assert len(events) == 1
        assert secret not in json.dumps(events[0].payload)
        assert "[REDACTED:" in events[0].payload["detail"]
        assert await wrapped.run_event_bounds("run-legacy") == (1, 1, 1)
        stats = await wrapped.symbol_cache_stats()
        assert isinstance(stats, dict) and "entries" in stats
    finally:
        await store.close()

    reopened = OrchidSQLiteCodingStore(path)
    await reopened.open()
    try:
        assert (await reopened.get_run("run-legacy")) is not None
        connection = sqlite3.connect(path)
        try:
            versions = [
                row[0]
                for row in connection.execute("SELECT version FROM _coding_migrations ORDER BY version").fetchall()
            ]
        finally:
            connection.close()
        assert versions == ["001", "002", "003", "004", "005", "006"]
    finally:
        await reopened.close()


# ── Router registration and tenant contract ──────────────────────────────


def test_events_and_report_routes_are_registered_with_tenant_404_contract() -> None:
    from orchid_coding.api import build_router
    from tests.api.test_router import FakeStore as RouterStore
    from tests.api.test_router import _client, _run

    router = build_router(
        SimpleNamespace(facade=SimpleNamespace()),
        lambda: SimpleNamespace(tenant_key="t1", user_id="u1"),
    )
    paths = {route.path for route in router.routes}
    assert "/coding/runs/{run_id}/events" in paths
    assert "/coding/runs/{run_id}/report" in paths

    store = RouterStore([_run("run-1")], [])
    client, _facade = _client(store, tenants={"run-1": "t1"})
    foreign, _ = _client(store, auth=lambda: SimpleNamespace(tenant_key="t2", user_id="u2"))
    unauth, _ = _client(store, auth=lambda: None)

    assert client.get("/coding/runs/missing/events").status_code == 404
    assert foreign.get("/coding/runs/run-1/events").status_code == 404
    assert unauth.get("/coding/runs/run-1/events").status_code == 401
    assert foreign.get("/coding/runs/run-1/report").status_code == 404
    report = client.get("/coding/runs/run-1/report")
    assert report.status_code == 200
    assert report.json()["integrity"]["version"] == "orchid-coding-report-v1"


# ── Opt-out paths: council/review/cache/promotion/report integrity ────────


@pytest.mark.asyncio
async def test_council_absent_and_review_off_keep_the_v1_single_implementer_flow(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.py").write_text("def build():\n    return 0\n", encoding="utf-8")
    factory = FakeModelFactory({IMPLEMENTER_MODEL: [AIMessage(content=_implementer_json())]})
    orchestrator = CodingOrchestrator(
        roles=_roles(),
        model_factory=factory,
        store=FakeStore(),
        sandbox=FakeSandbox([_ok()]),
        applier_factory=FakeApplierFactory(),
        limits=LimitsConfig(),
        clock=FakeClock(),
        assembler_factory=_real_assembler,
        review_config=ReviewConfig(mode="off"),
    )

    outcome = await orchestrator.execute(_task(), _context(root))

    assert outcome.status == "committed"
    assert "council" not in outcome.payload
    assert outcome.payload["review"] == []
    assert factory.created == [IMPLEMENTER_MODEL]
    assert factory.total_calls() == 1


@pytest.mark.asyncio
async def test_single_reviewer_pool_absent_keeps_v1_review_behavior(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.py").write_text("def build():\n    return 0\n", encoding="utf-8")
    reviewed_roles = replace(
        _roles(),
        reviewer=CodingRole(
            name="reviewer",
            agent="reviewer-agent",
            model="reviewer-model",
            prompt="Review the applied change.",
        ),
    )
    factory = FakeModelFactory(
        {
            IMPLEMENTER_MODEL: [AIMessage(content=_implementer_json())],
            "reviewer-model": [AIMessage(content=json.dumps({"decision": "approve", "rationale": "ok"}))],
        }
    )
    store = FakeStore()
    orchestrator = CodingOrchestrator(
        roles=reviewed_roles,
        model_factory=factory,
        store=store,
        sandbox=FakeSandbox([_ok()]),
        applier_factory=FakeApplierFactory(),
        limits=LimitsConfig(),
        clock=FakeClock(),
        assembler_factory=_real_assembler,
        review_config=ReviewConfig(mode="always", pool=None),
    )

    outcome = await orchestrator.execute(_task(), _context(root))

    assert outcome.status == "committed"
    assert len(factory.calls(IMPLEMENTER_MODEL)) == 1
    assert len(factory.calls("reviewer-model")) == 1
    assert outcome.payload["review"][0]["decision"] == "approve"
    assert outcome.payload["review"][0]["model"] == "reviewer-model"
    assert not [decision for decision in store.decisions if decision.point == "diff_risk"]


@pytest.mark.asyncio
async def test_incremental_cache_warm_builds_match_no_cache_and_fallback_is_deterministic(tmp_path: Path) -> None:
    root = tmp_path / "repository"
    _write_text(root, "src/app.py", "def build() -> int:\n    return 1\n")
    _write_text(root, "src/other.py", "class Other:\n    pass\n")
    first = await RepoMapBuilder(root).build(cache=None)
    second = await RepoMapBuilder(root).build(cache=None)
    assert _serialized_map(first) == _serialized_map(second)
    assert first.render(token_budget=10_000) == second.render(token_budget=10_000)

    store = OrchidSQLiteCodingStore(tmp_path / "cache.db")
    await store.open()
    try:
        cache = SymbolCache(store, root)
        cached, stats = await RepoMapBuilder(root).build_with_cache(cache=cache)
        warm, warm_stats = await RepoMapBuilder(root).build_with_cache(cache=cache)
        assert _serialized_map(cached) == _serialized_map(first)
        assert cached.render(token_budget=10_000) == first.render(token_budget=10_000)
        assert stats["parsed"] == 2
        assert _serialized_map(warm) == _serialized_map(first)
        assert warm_stats["parsed"] == 0
        assert warm_stats["hits"] == 2
        assert warm.render(token_budget=10_000) == first.render(token_budget=10_000)

        connection = sqlite3.connect(store.path)
        try:
            connection.execute(
                "UPDATE coding_symbol_cache SET symbols = ? WHERE path = ?",
                ("{not-json", "src/app.py"),
            )
            connection.commit()
        finally:
            connection.close()
        recovered, recovered_stats = await RepoMapBuilder(root).build_with_cache(cache=cache)
        assert _serialized_map(recovered) == _serialized_map(first)
        assert recovered.render(token_budget=10_000) == first.render(token_budget=10_000)
        assert recovered_stats["parsed"] == 2
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_promotion_defaults_retained_and_unsigned_report_digest_valid() -> None:
    rubric = PromotionRubricConfig()
    assert rubric.model_dump() == {
        "durability": 0.30,
        "generality": 0.25,
        "non_obviousness": 0.20,
        "evidence_strength": 0.15,
        "cost_of_being_wrong": 0.10,
    }
    promotion = PromotionConfig()
    assert promotion.enabled is False
    assert promotion.scope_ceiling == "tenant"
    assert promotion.auto_approve_confidence == 0.8
    assert promotion.dedup_threshold == 0.92
    assert promotion.expiry_days == 90
    assert promotion.rubric == PromotionRubricConfig()

    proposal = PromotionProposal(
        kind="convention",
        statement="The repository builds with make -C workspace-py.",
        evidence=(EvidenceRef("path", "Makefile", run_id="run-1"),),
        source_scope="run",
        proposed_scope="tenant",
        confidence=0.9,
    )
    now = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)
    disabled = MemoryGate(PromotionConfig()).evaluate(proposal, now=now)
    assert disabled.action == "reject"
    assert "disabled" in disabled.reason
    enabled = MemoryGate(PromotionConfig(enabled=True)).evaluate(proposal, now=now)
    assert enabled.action == "promote"

    report = await ReportBuilder(clock=fixed_clock).build(make_report_store(), REPORT_RUN_ID)

    assert report.integrity["version"] == "orchid-coding-report-v1"
    assert report.integrity["signed"] is False
    assert report.summary["integrity"] == report.integrity
    assert report.counters.framework_initiated_calls == 0
    verifier = ReportIntegrityVerifier()
    assert verifier.verify_markdown(report.markdown).valid is True
    assert verifier.verify_summary(report.summary, markdown=report.markdown).valid is True
