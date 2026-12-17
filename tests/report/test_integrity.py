"""Canonical report integrity digests, HMAC signing, key handling and verification."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import stat
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from orchid_coding.config import CodingConfig, load_coding_config
from orchid_coding.config.schema import ReportIntegrityConfig
from orchid_coding.report import (
    INTEGRITY_BEGIN,
    INTEGRITY_END,
    REPORT_INTEGRITY_VERSION,
    EnvSigningKeyProvider,
    FileOrEnvSigningKeyProvider,
    FileSigningKeyProvider,
    HMACReportSigner,
    ReportBuilder,
    ReportIntegrityError,
    ReportIntegrityVerifier,
    StaticSigningKeyProvider,
    VerificationResult,
    canonical_markdown_body,
    canonical_summary_json,
    compute_report_integrity,
    extract_integrity,
    key_fingerprint,
    load_signing_key,
    manifest_from_integrity,
    manifest_json,
    render_integrity_footer,
    render_markdown_with_integrity,
)
from tests.test_report import RUN_ID, fixed_clock, make_store

KEY = b"fixed-test-key-0123456789"
KEY_TEXT = KEY.decode("utf-8")
GOLDEN_BODY = "# Coding run run-1\n\n- Status: completed\n"
GOLDEN_SUMMARY = {"run": {"id": "run-1"}, "counters": {"edits": {"applied": 0}}}
GOLDEN_UNSIGNED = {
    "version": "orchid-coding-report-v1",
    "run_id": "run-1",
    "content_sha256": "0a88a95fe9f518d2fc71ab570e2e64db1601892b1514fe4c62850d07d94a9303",
    "summary_sha256": "d4f08820137159f6b016291272afa0da9a4025308b582f51381c2ba0163ae985",
    "manifest_sha256": "ea4895e8ab657cad35435f328fc0421a950410d7b5c914cddee03c3d9f2f38d9",
    "signed": False,
    "signature_algorithm": None,
    "key_id": None,
    "signature": None,
}
GOLDEN_SIGNED = {
    **GOLDEN_UNSIGNED,
    "signed": True,
    "signature_algorithm": "hmac-sha256",
    "key_id": "0b3e29bafaeae94a",
    "signature": "39fc2603d9546bb200cdb98fd36065c9705832a8dd2708f3bc7a85dc3e74c717",
}


def _signed_integrity(body: str = GOLDEN_BODY, summary: dict[str, Any] | None = None) -> dict[str, Any]:
    payload = GOLDEN_SUMMARY if summary is None else summary
    return compute_report_integrity(
        run_id="run-1",
        markdown_body=body,
        summary=payload,
        signer=HMACReportSigner(StaticSigningKeyProvider(KEY)),
    )


def _write_report(path: Path, *, signed: bool = True, key: bytes = KEY) -> dict[str, Any]:
    summary: dict[str, Any] = {"run": {"id": "run-1"}, "counters": {"edits": {"applied": 0}}}
    signer = HMACReportSigner(StaticSigningKeyProvider(key)) if signed else None
    integrity = compute_report_integrity(
        run_id="run-1",
        markdown_body=GOLDEN_BODY,
        summary=summary,
        signer=signer,
    )
    summary["integrity"] = dict(integrity)
    markdown = render_markdown_with_integrity(GOLDEN_BODY, integrity)
    path.write_text(markdown, encoding="utf-8")
    sidecar = path.with_name(f"{path.stem}.sig.json")
    if integrity["signed"]:
        sidecar.write_text(json.dumps(integrity, sort_keys=True), encoding="utf-8")
    elif sidecar.exists():
        sidecar.unlink()
    return integrity


# ── Canonicalization and golden vectors ───────────────────────────────────


def test_canonical_golden_vectors_unsigned_and_signed() -> None:
    assert canonical_markdown_body(GOLDEN_BODY) == GOLDEN_BODY
    assert canonical_summary_json(GOLDEN_SUMMARY) == ('{"counters":{"edits":{"applied":0}},"run":{"id":"run-1"}}')
    unsigned = compute_report_integrity(run_id="run-1", markdown_body=GOLDEN_BODY, summary=GOLDEN_SUMMARY)
    assert unsigned == GOLDEN_UNSIGNED
    signed = compute_report_integrity(
        run_id="run-1",
        markdown_body=GOLDEN_BODY,
        summary=GOLDEN_SUMMARY,
        signer=HMACReportSigner(StaticSigningKeyProvider(KEY)),
    )
    assert signed == GOLDEN_SIGNED
    assert key_fingerprint(KEY) == "0b3e29bafaeae94a"
    manifest = manifest_from_integrity(signed)
    assert manifest_json(manifest) == (
        '{"content_sha256":"0a88a95fe9f518d2fc71ab570e2e64db1601892b1514fe4c62850d07d94a9303",'
        '"run_id":"run-1",'
        '"summary_sha256":"d4f08820137159f6b016291272afa0da9a4025308b582f51381c2ba0163ae985",'
        '"version":"orchid-coding-report-v1"}'
    )
    expected_signature = hmac.new(KEY, manifest_json(manifest).encode("utf-8"), hashlib.sha256).hexdigest()
    assert signed["signature"] == expected_signature


def test_markdown_round_trip_extract_and_marker_content_survives() -> None:
    body = f"# Coding run run-1\n\nMentions {INTEGRITY_BEGIN} and {INTEGRITY_END} in prose.\n"
    integrity = _signed_integrity(body=body)
    markdown = render_markdown_with_integrity(body, integrity)
    assert markdown.startswith(body.rstrip("\n") + "\n")
    assert markdown.endswith(render_integrity_footer(integrity))
    assert extract_integrity(markdown) == integrity
    assert canonical_markdown_body(markdown) == body
    verified = ReportIntegrityVerifier().verify_markdown(
        markdown, key_provider=StaticSigningKeyProvider(KEY), signature_sidecar=integrity
    )
    assert verified.valid is True and verified.signed is True
    # CRLF copies normalize to the same canonical body and digest.
    crlf = markdown.replace("\n", "\r\n")
    assert canonical_markdown_body(crlf) == body
    assert (
        ReportIntegrityVerifier()
        .verify_markdown(crlf, key_provider=StaticSigningKeyProvider(KEY), signature_sidecar=integrity)
        .valid
        is True
    )


def test_summary_canonicalization_is_key_order_independent_and_excludes_integrity() -> None:
    first = {"b": 2, "a": {"z": 1, "y": [3, 2]}}
    second = {"a": {"y": [3, 2], "z": 1}, "b": 2, "integrity": {"anything": True}}
    assert canonical_summary_json(first) == canonical_summary_json(second)
    first_sha = compute_report_integrity(run_id="run-1", markdown_body=GOLDEN_BODY, summary=first)["summary_sha256"]
    second_sha = compute_report_integrity(run_id="run-1", markdown_body=GOLDEN_BODY, summary=second)["summary_sha256"]
    assert first_sha == second_sha


# ── ReportBuilder integration ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_builder_always_embeds_deterministic_integrity_and_verifies_unsigned() -> None:
    builder = ReportBuilder(clock=fixed_clock)
    first = await builder.build(make_store(), RUN_ID)
    second = await builder.build(make_store(), RUN_ID)

    assert first.markdown == second.markdown
    assert first.to_json() == second.to_json()
    assert first.integrity == second.integrity
    assert first.summary["integrity"] == first.integrity
    assert first.integrity["version"] == REPORT_INTEGRITY_VERSION
    assert first.integrity["run_id"] == RUN_ID
    assert first.integrity["signed"] is False
    assert first.integrity["signature_algorithm"] is None
    assert first.integrity["key_id"] is None
    assert first.integrity["signature"] is None
    assert len(first.integrity["content_sha256"]) == 64
    assert INTEGRITY_BEGIN in first.markdown and INTEGRITY_END in first.markdown
    assert extract_integrity(first.markdown) == first.integrity
    assert canonical_markdown_body(first.markdown) == markdown_body_without_footer(first.markdown)

    verifier = ReportIntegrityVerifier()
    by_markdown = verifier.verify_markdown(first.markdown)
    assert by_markdown.valid is True
    assert by_markdown.signed is False
    assert by_markdown.run_id == RUN_ID
    assert by_markdown.version == REPORT_INTEGRITY_VERSION
    by_summary = verifier.verify_summary(first.summary, markdown=first.markdown)
    assert by_summary.valid is True
    assert by_summary.integrity == first.integrity


def markdown_body_without_footer(markdown: str) -> str:
    return markdown[: markdown.rfind(INTEGRITY_BEGIN)].rstrip("\n") + "\n"


@pytest.mark.asyncio
async def test_signed_builder_writes_sidecar_permissions_and_verifies(tmp_path: Path) -> None:
    builder = ReportBuilder(
        clock=fixed_clock,
        integrity_config=ReportIntegrityConfig(sign=True, key_id=None),
        key_provider=StaticSigningKeyProvider(KEY),
    )
    store = make_store()
    report = await builder.build(store, RUN_ID)
    assert report.integrity["signed"] is True
    assert report.integrity["signature_algorithm"] == "hmac-sha256"
    assert report.integrity["key_id"] == key_fingerprint(KEY)
    assert report.integrity["signature"] == GOLDEN_SIGNED_SIGNATURE_FOR(report)
    assert KEY_TEXT not in report.markdown
    assert KEY_TEXT not in report.to_json()
    assert KEY_TEXT not in json.dumps(dict(report.integrity))
    assert KEY_TEXT not in json.dumps(report.summary)

    directory = tmp_path / "reports"
    path = await builder.write(store, RUN_ID, directory=directory)
    sidecar = directory / f"{RUN_ID}.sig.json"
    assert path == directory / f"{RUN_ID}.md"
    assert sidecar.is_file()
    assert {entry.name for entry in directory.iterdir()} == {path.name, sidecar.name}
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(sidecar.stat().st_mode) == 0o600
    sidecar_payload = json.loads(sidecar.read_text(encoding="utf-8"))
    assert sidecar_payload == dict(report.integrity)
    assert KEY_TEXT not in sidecar.read_text(encoding="utf-8")
    assert store.updates == [(RUN_ID, report.generated_at, {"report_path": str(path)})]

    result = ReportIntegrityVerifier().verify_file(path, key_provider=StaticSigningKeyProvider(KEY))
    assert result.valid is True and result.signed is True
    assert result.integrity == dict(report.integrity)


def GOLDEN_SIGNED_SIGNATURE_FOR(report: Any) -> str:
    manifest = manifest_from_integrity(report.integrity)
    return hmac.new(KEY, manifest_json(manifest).encode("utf-8"), hashlib.sha256).hexdigest()


@pytest.mark.asyncio
async def test_unsigned_write_removes_stale_sidecar_and_signed_write_is_atomic(tmp_path: Path) -> None:
    directory = tmp_path / "reports"
    directory.mkdir()
    sidecar = directory / f"{RUN_ID}.sig.json"
    sidecar.write_text('{"stale": true}\n', encoding="utf-8")
    store = make_store()
    unsigned = ReportBuilder(clock=fixed_clock)
    path = await unsigned.write(store, RUN_ID, directory=directory)
    assert not sidecar.exists()
    assert {entry.name for entry in directory.iterdir()} == {path.name}
    assert ReportIntegrityVerifier().verify_file(path).valid is True

    signed = ReportBuilder(
        clock=fixed_clock,
        integrity_config=ReportIntegrityConfig(sign=True),
        key_provider=StaticSigningKeyProvider(KEY),
    )
    signed_path = await signed.write(store, RUN_ID, directory=directory)
    assert signed_path == path
    assert sidecar.is_file()
    assert {entry.name for entry in directory.iterdir()} == {path.name, sidecar.name}
    assert not any(entry.name.startswith(".") for entry in directory.iterdir())
    assert ReportIntegrityVerifier().verify_file(path, key_provider=StaticSigningKeyProvider(KEY)).valid is True


@pytest.mark.asyncio
async def test_builder_sign_true_fails_closed_without_key_and_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ORCHID_CODING_REPORT_SIGNING_KEY", raising=False)
    builder = ReportBuilder(
        clock=fixed_clock,
        integrity_config=ReportIntegrityConfig(sign=True),
    )
    store = make_store()
    with pytest.raises(ReportIntegrityError) as missing:
        await builder.build(store, RUN_ID)
    assert missing.value.code == "report_signing_key_missing"
    assert "ORCHID_CODING_REPORT_SIGNING_KEY" in str(missing.value)
    directory = tmp_path / "reports"
    with pytest.raises(ReportIntegrityError) as write_missing:
        await builder.write(store, RUN_ID, directory=directory)
    assert write_missing.value.code == "report_signing_key_missing"
    assert not directory.exists()
    assert store.updates == []

    bad_key = tmp_path / "empty.key"
    bad_key.write_bytes(b"\n")
    invalid_builder = ReportBuilder(
        clock=fixed_clock,
        integrity_config=ReportIntegrityConfig(sign=True, key_file=bad_key),
    )
    with pytest.raises(ReportIntegrityError) as invalid:
        await invalid_builder.write(store, RUN_ID, directory=directory)
    assert invalid.value.code == "report_signing_key_invalid"
    assert not directory.exists()


@pytest.mark.asyncio
async def test_builder_signs_from_env_and_file_provider_without_echoing_key(tmp_path: Path) -> None:
    env_builder = ReportBuilder(
        clock=fixed_clock,
        integrity_config=ReportIntegrityConfig(sign=True, key_env="CUSTOM_REPORT_KEY"),
        env={"CUSTOM_REPORT_KEY": KEY_TEXT},
    )
    report = await env_builder.build(make_store(), RUN_ID)
    assert report.integrity["signed"] is True
    assert report.integrity["key_id"] == key_fingerprint(KEY)
    assert KEY_TEXT not in report.markdown

    key_file = tmp_path / "report.key"
    key_file.write_bytes(KEY + b"\n")
    file_builder = ReportBuilder(
        clock=fixed_clock,
        integrity_config=ReportIntegrityConfig(sign=True, key_file=key_file, key_id="operator-key-1"),
    )
    file_report = await file_builder.build(make_store(), RUN_ID)
    assert file_report.integrity["key_id"] == "operator-key-1"
    assert file_report.integrity["signature"] == report.integrity["signature"]
    assert KEY_TEXT not in file_report.markdown


# ── Key providers and errors ──────────────────────────────────────────────


def test_key_providers_validate_and_never_expose_key_material(tmp_path: Path) -> None:
    static_provider = StaticSigningKeyProvider(KEY)
    assert static_provider.load_key() == KEY
    assert KEY_TEXT not in repr(static_provider)
    assert KEY_TEXT not in repr(HMACReportSigner(static_provider))
    assert key_fingerprint(KEY) in repr(static_provider)

    key_file = tmp_path / "report.key"
    key_file.write_bytes(b"  " + KEY + b"\n")
    file_provider = FileSigningKeyProvider(key_file)
    assert file_provider.load_key() == KEY
    assert KEY_TEXT not in repr(file_provider)
    assert load_signing_key(file_provider) == KEY
    assert load_signing_key(KEY) == KEY
    assert load_signing_key(KEY_TEXT) == KEY

    env_provider = EnvSigningKeyProvider("REPORT_KEY", environ={"REPORT_KEY": KEY_TEXT})
    assert env_provider.load_key() == KEY
    assert KEY_TEXT not in repr(env_provider)
    assert "REPORT_KEY" in repr(env_provider)

    with pytest.raises(ReportIntegrityError) as missing_file:
        FileSigningKeyProvider(tmp_path / "missing.key").load_key()
    assert missing_file.value.code == "report_signing_key_missing"
    assert str(tmp_path) in str(missing_file.value)

    empty = tmp_path / "empty.key"
    empty.write_bytes(b"  \n")
    with pytest.raises(ReportIntegrityError) as empty_file:
        FileSigningKeyProvider(empty).load_key()
    assert empty_file.value.code == "report_signing_key_invalid"

    with pytest.raises(ReportIntegrityError) as directory_file:
        FileSigningKeyProvider(tmp_path).load_key()
    assert directory_file.value.code == "report_signing_key_invalid"

    with pytest.raises(ReportIntegrityError) as missing_env:
        EnvSigningKeyProvider("REPORT_KEY", environ={}).load_key()
    assert missing_env.value.code == "report_signing_key_missing"
    assert "REPORT_KEY" in str(missing_env.value)

    blank_env = EnvSigningKeyProvider("REPORT_KEY", environ={"REPORT_KEY": "   "})
    with pytest.raises(ReportIntegrityError) as blank_env_error:
        blank_env.load_key()
    assert blank_env_error.value.code == "report_signing_key_missing"

    # key_file wins over env and a missing file never falls back to the env.
    preferred = FileOrEnvSigningKeyProvider(
        key_file=key_file,
        key_env="REPORT_KEY",
        environ={"REPORT_KEY": "different-key"},
    )
    assert preferred.load_key() == KEY
    fallback = FileOrEnvSigningKeyProvider(key_env="REPORT_KEY", environ={"REPORT_KEY": KEY_TEXT})
    assert fallback.load_key() == KEY
    missing_preferred = FileOrEnvSigningKeyProvider(
        key_file=tmp_path / "missing.key",
        key_env="REPORT_KEY",
        environ={"REPORT_KEY": KEY_TEXT},
    )
    with pytest.raises(ReportIntegrityError) as no_fallback:
        missing_preferred.load_key()
    assert no_fallback.value.code == "report_signing_key_missing"

    with pytest.raises(ReportIntegrityError) as invalid_provider:
        load_signing_key(object())
    assert invalid_provider.value.code == "report_signing_key_invalid"
    with pytest.raises(ReportIntegrityError) as no_key:
        load_signing_key(None)
    assert no_key.value.code == "report_signing_key_missing"

    class ExplodingProvider:
        def load_key(self) -> bytes:
            raise FileNotFoundError("private-key-location")

    with pytest.raises(ReportIntegrityError) as exploding:
        load_signing_key(ExplodingProvider())
    assert exploding.value.code == "report_signing_key_missing"
    assert KEY_TEXT not in str(exploding.value)

    class BadKeyProvider:
        def load_key(self) -> Any:
            return 12345

    with pytest.raises(ReportIntegrityError) as bad_provider:
        load_signing_key(BadKeyProvider())
    assert bad_provider.value.code == "report_signing_key_invalid"

    for error_message in (str(missing_file.value), str(empty_file.value), str(missing_env.value)):
        assert KEY_TEXT not in error_message


# ── Verifier failure matrix ───────────────────────────────────────────────


def test_verifier_accepts_unsigned_markdown_json_and_file(tmp_path: Path) -> None:
    path = tmp_path / "run-1.md"
    integrity = _write_report(path, signed=False)
    verifier = ReportIntegrityVerifier()
    markdown = path.read_text(encoding="utf-8")
    summary = {**GOLDEN_SUMMARY, "integrity": integrity}

    assert verifier.verify_markdown(markdown).valid is True
    assert verifier.verify_summary(summary).valid is True
    assert verifier.verify_summary(summary, markdown=markdown).valid is True
    file_result = verifier.verify_file(path)
    assert file_result.valid is True
    assert file_result.signed is False
    assert file_result.run_id == "run-1"

    json_path = tmp_path / "run-1.json"
    json_path.write_text(json.dumps(summary, sort_keys=True), encoding="utf-8")
    json_result = verifier.verify_file(json_path)
    assert json_result.valid is True
    assert json_result.integrity == integrity


def test_verifier_rejects_tampered_markdown_summary_and_footer() -> None:
    verifier = ReportIntegrityVerifier()
    integrity = _signed_integrity()
    markdown = render_markdown_with_integrity(GOLDEN_BODY, integrity)
    summary = {**GOLDEN_SUMMARY, "integrity": integrity}

    tampered_body = markdown.replace("Status: completed", "Status: failed")
    invalid_body = verifier.verify_markdown(
        tampered_body, key_provider=StaticSigningKeyProvider(KEY), signature_sidecar=integrity
    )
    assert (invalid_body.valid, invalid_body.code) == (False, "report_integrity_invalid")

    tampered_summary = json.loads(json.dumps(summary))
    tampered_summary["counters"]["edits"]["applied"] = 99
    invalid_summary = verifier.verify_summary(tampered_summary, key_provider=StaticSigningKeyProvider(KEY))
    assert (invalid_summary.valid, invalid_summary.code) == (False, "report_integrity_invalid")

    tampered_integrity = json.loads(json.dumps(summary["integrity"]))
    tampered_integrity["manifest_sha256"] = "0" * 64
    tampered_summary["integrity"] = tampered_integrity
    invalid_manifest = verifier.verify_summary(tampered_summary, key_provider=StaticSigningKeyProvider(KEY))
    assert (invalid_manifest.valid, invalid_manifest.code) == (False, "report_integrity_invalid")

    unsigned_summary = json.loads(json.dumps({**GOLDEN_SUMMARY, "integrity": GOLDEN_UNSIGNED}))
    unsigned_summary["counters"]["edits"]["applied"] = 1
    assert verifier.verify_summary(unsigned_summary).code == "report_integrity_invalid"

    for malformed in (
        "# no footer\n",
        markdown[: markdown.rfind(INTEGRITY_END)] + "not-json" + INTEGRITY_END + "\n",
        markdown + markdown[markdown.rfind(INTEGRITY_BEGIN) :],
    ):
        result = verifier.verify_markdown(malformed, key_provider=StaticSigningKeyProvider(KEY))
        assert result.valid is False
        assert result.code == "report_integrity_invalid"

    # Non-terminal footer (trailing prose after the block) is rejected.
    trailing = markdown + "extra prose after footer\n"
    assert (
        verifier.verify_markdown(trailing, key_provider=StaticSigningKeyProvider(KEY)).code
        == "report_integrity_invalid"
    )


def test_verifier_rejects_wrong_key_wrong_key_id_missing_sidecar_and_missing_key(tmp_path: Path) -> None:
    path = tmp_path / "run-1.md"
    _write_report(path, signed=True)
    verifier = ReportIntegrityVerifier()
    markdown = path.read_text(encoding="utf-8")
    integrity = _signed_integrity()
    summary = {**GOLDEN_SUMMARY, "integrity": integrity}

    assert (
        verifier.verify_markdown(
            markdown, key_provider=StaticSigningKeyProvider(KEY), signature_sidecar=integrity
        ).valid
        is True
    )
    wrong_key = verifier.verify_markdown(
        markdown, key_provider=StaticSigningKeyProvider(b"another-key"), signature_sidecar=integrity
    )
    assert (wrong_key.valid, wrong_key.code) == (False, "report_signature_invalid")
    wrong_id = verifier.verify_markdown(
        markdown,
        key_provider=StaticSigningKeyProvider(KEY),
        signature_sidecar=integrity,
        expected_key_id="other-key-id",
    )
    assert (wrong_id.valid, wrong_id.code) == (False, "report_signature_invalid")
    missing_key = verifier.verify_markdown(markdown, signature_sidecar=integrity)
    assert (missing_key.valid, missing_key.code) == (False, "report_signing_key_missing")
    missing_summary_key = verifier.verify_summary(summary, signature_sidecar=integrity)
    assert (missing_summary_key.valid, missing_summary_key.code) == (False, "report_signing_key_missing")

    sidecar_path = tmp_path / "run-1.sig.json"
    sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
    tampered_sidecar = {**sidecar, "key_id": "other"}
    sidecar_path.write_text(json.dumps(tampered_sidecar), encoding="utf-8")
    assert verifier.verify_file(path, key_provider=StaticSigningKeyProvider(KEY)).code == "report_signature_invalid"

    sidecar_path.write_text("not-json", encoding="utf-8")
    assert verifier.verify_file(path, key_provider=StaticSigningKeyProvider(KEY)).code == "report_signature_invalid"
    sidecar_path.unlink()
    missing_sidecar = verifier.verify_file(path, key_provider=StaticSigningKeyProvider(KEY))
    assert (missing_sidecar.valid, missing_sidecar.code) == (False, "report_signature_invalid")

    # An unsigned report carrying an unexpected sidecar is refused.
    unsigned_path = tmp_path / "unsigned.md"
    unsigned_integrity = _write_report(unsigned_path, signed=False)
    unsigned_path.with_name("unsigned.sig.json").write_text(json.dumps(unsigned_integrity), encoding="utf-8")
    unexpected = verifier.verify_file(unsigned_path)
    assert (unexpected.valid, unexpected.code) == (False, "report_signature_invalid")

    # Summary verification checks markdown content when supplied.
    wrong_markdown = markdown.replace("Status: completed", "Status: failed")
    assert verifier.verify_summary(
        summary, key_provider=StaticSigningKeyProvider(KEY), markdown=wrong_markdown
    ).code == ("report_integrity_invalid")


def test_verifier_accepts_signed_summary_via_embedded_signature_and_optional_sidecar() -> None:
    verifier = ReportIntegrityVerifier()
    integrity = _signed_integrity()
    summary = json.loads(json.dumps({**GOLDEN_SUMMARY, "integrity": integrity}))

    embedded = verifier.verify_summary(summary, key_provider=StaticSigningKeyProvider(KEY))
    assert embedded.valid is True and embedded.signed is True
    assert embedded.integrity == integrity
    wrong_key = verifier.verify_summary(summary, key_provider=StaticSigningKeyProvider(b"wrong-key"))
    assert (wrong_key.valid, wrong_key.code) == (False, "report_signature_invalid")
    missing_key = verifier.verify_summary(summary)
    assert (missing_key.valid, missing_key.code) == (False, "report_signing_key_missing")

    matching = verifier.verify_summary(summary, key_provider=StaticSigningKeyProvider(KEY), signature_sidecar=integrity)
    assert matching.valid is True
    mismatched = verifier.verify_summary(
        summary,
        key_provider=StaticSigningKeyProvider(KEY),
        signature_sidecar={**integrity, "key_id": "other"},
    )
    assert (mismatched.valid, mismatched.code) == (False, "report_signature_invalid")

    tampered = json.loads(json.dumps(summary))
    tampered["integrity"]["signature"] = "0" * 64
    tampered_result = verifier.verify_summary(tampered, key_provider=StaticSigningKeyProvider(KEY))
    assert (tampered_result.valid, tampered_result.code) == (False, "report_signature_invalid")


@pytest.mark.asyncio
async def test_signed_summary_exported_after_write_verifies_with_embedded_signature(tmp_path: Path) -> None:
    builder = ReportBuilder(
        clock=fixed_clock,
        integrity_config=ReportIntegrityConfig(sign=True),
        key_provider=StaticSigningKeyProvider(KEY),
    )
    store = make_store()
    await builder.write(store, RUN_ID, directory=tmp_path)
    sidecar_path = tmp_path / f"{RUN_ID}.sig.json"
    assert sidecar_path.is_file()

    later_builder = ReportBuilder(
        clock=lambda: datetime(2026, 12, 10, 12, 5, tzinfo=UTC),
        integrity_config=ReportIntegrityConfig(sign=True),
        key_provider=StaticSigningKeyProvider(KEY),
    )
    exported = await later_builder.build(store, RUN_ID)
    assert exported.integrity != json.loads(sidecar_path.read_text(encoding="utf-8"))
    summary_path = tmp_path / f"{RUN_ID}.json"
    summary_path.write_text(exported.to_json(), encoding="utf-8")

    verifier = ReportIntegrityVerifier()
    assert verifier.verify_file(summary_path, key_provider=StaticSigningKeyProvider(KEY)).valid is True
    # The markdown sidecar describes a different report and fails as an explicit cross-check.
    mismatch = verifier.verify_file(summary_path, key_provider=StaticSigningKeyProvider(KEY), sidecar_path=sidecar_path)
    assert (mismatch.valid, mismatch.code) == (False, "report_signature_invalid")
    matching_sidecar = tmp_path / "export.sig.json"
    matching_sidecar.write_text(json.dumps(exported.integrity, sort_keys=True), encoding="utf-8")
    assert (
        verifier.verify_file(
            summary_path, key_provider=StaticSigningKeyProvider(KEY), sidecar_path=matching_sidecar
        ).valid
        is True
    )
    missing_sidecar = verifier.verify_file(
        summary_path,
        key_provider=StaticSigningKeyProvider(KEY),
        sidecar_path=tmp_path / "missing.sig.json",
    )
    assert (missing_sidecar.valid, missing_sidecar.code) == (False, "report_signature_invalid")


def test_verifier_rejects_invalid_utf8_sidecar_and_main_report(tmp_path: Path) -> None:
    path = tmp_path / "run-1.md"
    _write_report(path, signed=True)
    sidecar = tmp_path / "run-1.sig.json"
    sidecar.write_bytes(b"\xff\xfe\x00\x80")
    markdown = path.read_text(encoding="utf-8")
    verifier = ReportIntegrityVerifier()

    file_result = verifier.verify_file(path, key_provider=StaticSigningKeyProvider(KEY))
    assert (file_result.valid, file_result.code) == (False, "report_signature_invalid")
    markdown_result = verifier.verify_markdown(
        markdown, key_provider=StaticSigningKeyProvider(KEY), signature_sidecar=sidecar
    )
    assert (markdown_result.valid, markdown_result.code) == (False, "report_signature_invalid")

    invalid_main = tmp_path / "invalid.md"
    invalid_main.write_bytes(b"\xff\xfe\x00")
    invalid_result = verifier.verify_file(invalid_main)
    assert (invalid_result.valid, invalid_result.code) == (False, "report_integrity_invalid")


@pytest.mark.asyncio
async def test_signing_key_never_leaks_to_logs_store_or_artifacts(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG")
    builder = ReportBuilder(
        clock=fixed_clock,
        integrity_config=ReportIntegrityConfig(sign=True),
        key_provider=StaticSigningKeyProvider(KEY),
    )
    store = make_store()
    path = await builder.write(store, RUN_ID, directory=tmp_path)
    sidecar = tmp_path / f"{RUN_ID}.sig.json"
    assert KEY_TEXT not in caplog.text
    assert KEY_TEXT not in str(store.run)
    assert KEY_TEXT not in str(store.updates)
    for artifact in (path, sidecar):
        assert KEY_TEXT not in artifact.read_text(encoding="utf-8")


def test_verifier_reports_invalid_key_provider_and_serializes_result_without_key() -> None:
    provider = StaticSigningKeyProvider(KEY)
    integrity = _signed_integrity()
    markdown = render_markdown_with_integrity(GOLDEN_BODY, integrity)
    result = ReportIntegrityVerifier().verify_markdown(markdown, key_provider=provider, signature_sidecar=integrity)
    assert isinstance(result, VerificationResult)
    payload = result.to_dict()
    assert payload["valid"] is True
    assert payload["signed"] is True
    assert payload["code"] is None
    assert KEY_TEXT not in json.dumps(payload)

    class InvalidKeyProvider:
        def load_key(self) -> bytes:
            raise ReportIntegrityError("bad key", code="report_signing_key_invalid")

    invalid = ReportIntegrityVerifier().verify_markdown(
        markdown, key_provider=InvalidKeyProvider(), signature_sidecar=integrity
    )
    assert (invalid.valid, invalid.code) == (False, "report_signing_key_invalid")
    assert KEY_TEXT not in json.dumps(invalid.to_dict())


def test_verifier_rejects_tampered_signature_and_algorithm() -> None:
    verifier = ReportIntegrityVerifier()
    integrity = _signed_integrity()
    markdown = render_markdown_with_integrity(GOLDEN_BODY, integrity)
    tampered = {**integrity, "signature": "0" * 64}
    tampered_markdown = render_markdown_with_integrity(GOLDEN_BODY, tampered)
    assert verifier.verify_markdown(
        tampered_markdown, key_provider=StaticSigningKeyProvider(KEY), signature_sidecar=tampered
    ).code == ("report_signature_invalid")
    bad_algorithm = {**integrity, "signature_algorithm": "ed25519"}
    bad_algorithm_markdown = render_markdown_with_integrity(GOLDEN_BODY, bad_algorithm)
    assert verifier.verify_markdown(
        bad_algorithm_markdown, key_provider=StaticSigningKeyProvider(KEY), signature_sidecar=bad_algorithm
    ).code == ("report_signature_invalid")
    unsigned_with_signature = {**GOLDEN_UNSIGNED, "signature": "0" * 64}
    unsigned_markdown = render_markdown_with_integrity(GOLDEN_BODY, unsigned_with_signature)
    assert verifier.verify_markdown(unsigned_markdown).code == "report_signature_invalid"
    assert markdown.count(INTEGRITY_BEGIN) == 1


# ── Configuration ─────────────────────────────────────────────────────────


def test_report_integrity_config_defaults_are_unsigned_and_strict() -> None:
    roles = {"roles": {"planner": {"agent": "p"}, "implementer": {"agent": "i"}, "verifier": {"agent": "v"}}}
    config = CodingConfig.model_validate(roles)
    assert config.report.integrity.sign is False
    assert config.report.integrity.key_file is None
    assert config.report.integrity.key_env == "ORCHID_CODING_REPORT_SIGNING_KEY"
    assert config.report.integrity.key_id is None
    old_config = CodingConfig.model_validate(roles)
    assert old_config.report.integrity.sign is False

    with pytest.raises(ValidationError, match="bogus"):
        CodingConfig.model_validate({**roles, "report": {"integrity": {"bogus": True}}})
    with pytest.raises(ValidationError):
        CodingConfig.model_validate({**roles, "report": {"integrity": {"sign": "not-a-bool"}}})
    for bad_env in ("", "   ", "BAD-NAME", "1ABC", "A B"):
        with pytest.raises(ValidationError):
            ReportIntegrityConfig(key_env=bad_env)
    with pytest.raises(ValidationError):
        ReportIntegrityConfig(key_id="   ")
    assert ReportIntegrityConfig(sign=True, key_file="keys/report.key", key_env="MY_KEY", key_id="k1").key_id == "k1"


def test_loader_resolves_report_key_file_relative_to_declaring_layer(tmp_path: Path) -> None:
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    key_path = config_dir / "keys" / "report.key"
    key_path.parent.mkdir()
    key_path.write_bytes(KEY)
    config_path = config_dir / "agents.yaml"
    config_path.write_text(
        "coding:\n"
        "  enabled: false\n"
        "  report:\n"
        "    integrity:\n"
        "      sign: true\n"
        "      key_file: keys/report.key\n"
        "      key_env: CUSTOM_REPORT_KEY\n"
        "      key_id: operator-1\n",
        encoding="utf-8",
    )

    loaded = load_coding_config(config_path, home=tmp_path / "home", validate_targets=False)

    assert loaded.config.report.integrity.sign is True
    assert loaded.config.report.integrity.key_file == key_path.resolve()
    assert loaded.config.report.integrity.key_env == "CUSTOM_REPORT_KEY"
    assert loaded.config.report.integrity.key_id == "operator-1"


def test_loader_keeps_report_signing_off_for_configs_without_the_block(tmp_path: Path) -> None:
    config_path = tmp_path / "agents.yaml"
    config_path.write_text("coding:\n  enabled: false\n", encoding="utf-8")
    loaded = load_coding_config(config_path, home=tmp_path / "home", validate_targets=False)
    integrity = loaded.config.report.integrity
    assert integrity.sign is False
    assert integrity.key_file is None
    assert integrity.key_env == "ORCHID_CODING_REPORT_SIGNING_KEY"
    assert integrity.key_id is None
    assert os.sep in str(config_path)
