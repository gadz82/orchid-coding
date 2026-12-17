"""Canonical report integrity digest and optional HMAC-SHA256 signing.

Stdlib-only canonicalization, key-provider port, signer and verifier for
``orchid-coding-report-v1``. Reports always carry a SHA-256 digest over the
canonical Markdown body and redacted JSON summary; signing is opt-in and uses a
detached sidecar plus a footer/JSON integrity object. Key material is never
included in reports, errors or reprs.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar, Protocol

__all__ = [
    "INTEGRITY_BEGIN",
    "INTEGRITY_END",
    "REPORT_INTEGRITY_VERSION",
    "EnvSigningKeyProvider",
    "FileOrEnvSigningKeyProvider",
    "FileSigningKeyProvider",
    "HMACReportSigner",
    "ReportIntegrityError",
    "ReportIntegrityVerifier",
    "SigningKeyProvider",
    "StaticSigningKeyProvider",
    "VerificationResult",
    "canonical_markdown_body",
    "canonical_summary_json",
    "compute_report_integrity",
    "extract_integrity",
    "key_fingerprint",
    "load_signing_key",
    "manifest_from_integrity",
    "manifest_json",
    "render_integrity_footer",
    "render_markdown_with_integrity",
]

REPORT_INTEGRITY_VERSION = "orchid-coding-report-v1"
SIGNATURE_ALGORITHM = "hmac-sha256"
INTEGRITY_BEGIN = "<!-- orchid-coding:integrity:begin -->"
INTEGRITY_END = "<!-- orchid-coding:integrity:end -->"
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SIGNATURE_RE = re.compile(r"^[0-9a-f]{64}$")
_REQUIRED_INTEGRITY = (
    "version",
    "run_id",
    "content_sha256",
    "summary_sha256",
    "manifest_sha256",
    "signed",
    "signature_algorithm",
    "key_id",
    "signature",
)


class ReportIntegrityError(RuntimeError):
    """Stable typed failure for signing/key/integrity verification."""

    code: ClassVar[str] = "report_integrity_invalid"

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code


class SigningKeyProvider(Protocol):
    """Port returning raw signing-key bytes; never logs or echoes the key."""

    def load_key(self) -> bytes: ...


def _json_canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _footer_bounds(text: str) -> tuple[int, int, int, int] | None:
    """Return (begin_start, payload_start, payload_end, end_end) for a terminal footer."""

    starts = [match.start() for match in re.finditer(re.escape(INTEGRITY_BEGIN), text)]
    if not starts:
        return None
    payload_start = starts[-1] + len(INTEGRITY_BEGIN)
    last_end = text.rfind(INTEGRITY_END)
    if last_end < payload_start:
        return None
    if text[last_end + len(INTEGRITY_END) :].strip():
        return None
    return starts[-1], payload_start, last_end, last_end + len(INTEGRITY_END)


def canonical_markdown_body(markdown: str) -> str:
    """Return the canonical Markdown body with any terminal integrity footer excluded."""

    if not isinstance(markdown, str):
        raise TypeError("markdown must be text")
    text = markdown.replace("\r\n", "\n").replace("\r", "\n")
    bounds = _footer_bounds(text)
    body = text[: bounds[0]] if bounds is not None else text
    return body.rstrip("\n") + "\n"


def canonical_summary_json(summary: Mapping[str, Any]) -> str:
    """Canonical redacted summary JSON excluding the integrity object."""

    if not isinstance(summary, Mapping):
        raise TypeError("summary must be a mapping")
    payload = {key: value for key, value in summary.items() if key != "integrity"}
    return _json_canonical(payload)


def manifest_from_integrity(integrity: Mapping[str, Any]) -> dict[str, Any]:
    """Build the canonical manifest mapping from integrity fields."""

    return {
        "version": integrity.get("version"),
        "run_id": integrity.get("run_id"),
        "content_sha256": integrity.get("content_sha256"),
        "summary_sha256": integrity.get("summary_sha256"),
    }


def manifest_json(manifest: Mapping[str, Any]) -> str:
    return _json_canonical(dict(manifest))


def key_fingerprint(key: bytes) -> str:
    if not isinstance(key, (bytes, bytearray)):
        raise ReportIntegrityError("signing key must be bytes", code="report_signing_key_invalid")
    return hashlib.sha256(bytes(key)).hexdigest()[:16]


def _clean_key(raw: Any, *, missing_code: str = "report_signing_key_missing") -> bytes:
    if raw is None:
        raise ReportIntegrityError("report signing key is missing", code=missing_code)
    if isinstance(raw, str):
        raw = raw.encode("utf-8")
    if not isinstance(raw, (bytes, bytearray)):
        raise ReportIntegrityError("report signing key is invalid", code="report_signing_key_invalid")
    key = bytes(raw).strip()
    if not key:
        raise ReportIntegrityError("report signing key is empty", code="report_signing_key_invalid")
    return key


class StaticSigningKeyProvider:
    """Deterministic key provider for tests/embedders; repr never contains key."""

    def __init__(self, key: bytes | str) -> None:
        self.__key = _clean_key(key)

    def load_key(self) -> bytes:
        return self.__key

    def __repr__(self) -> str:
        return f"StaticSigningKeyProvider(key_id={key_fingerprint(self.__key)!r})"


class FileSigningKeyProvider:
    """Read key bytes from a file (missing file -> missing; bad/empty/unreadable -> invalid)."""

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path).expanduser()

    def load_key(self) -> bytes:
        if not self._path.exists():
            raise ReportIntegrityError(
                f"report signing key file {self._path} is missing",
                code="report_signing_key_missing",
            )
        if self._path.is_dir():
            raise ReportIntegrityError("report signing key file is invalid", code="report_signing_key_invalid")
        try:
            raw = self._path.read_bytes()
        except OSError:
            raise ReportIntegrityError(
                "report signing key file is unreadable",
                code="report_signing_key_invalid",
            ) from None
        return _clean_key(raw, missing_code="report_signing_key_invalid")

    def __repr__(self) -> str:
        return f"FileSigningKeyProvider(path={str(self._path)!r})"


class EnvSigningKeyProvider:
    """Read key bytes from one environment variable; never echoes the value."""

    def __init__(self, env_name: str, *, environ: Mapping[str, str] | None = None) -> None:
        self._env_name = env_name
        self._environ = environ

    def load_key(self) -> bytes:
        environment = os.environ if self._environ is None else self._environ
        value = environment.get(self._env_name)
        if value is None or not str(value).strip():
            raise ReportIntegrityError(
                f"report signing key environment variable {self._env_name} is missing",
                code="report_signing_key_missing",
            )
        return _clean_key(value, missing_code="report_signing_key_missing")

    def __repr__(self) -> str:
        return f"EnvSigningKeyProvider(env_name={self._env_name!r})"


class FileOrEnvSigningKeyProvider:
    """Use key_file when configured (wins); otherwise key_env."""

    def __init__(
        self,
        *,
        key_file: str | Path | None = None,
        key_env: str = "ORCHID_CODING_REPORT_SIGNING_KEY",
        environ: Mapping[str, str] | None = None,
    ) -> None:
        self._file = FileSigningKeyProvider(key_file) if key_file is not None else None
        self._env = EnvSigningKeyProvider(key_env, environ=environ)

    def load_key(self) -> bytes:
        if self._file is not None:
            return self._file.load_key()
        return self._env.load_key()

    def __repr__(self) -> str:
        return f"FileOrEnvSigningKeyProvider(file={self._file is not None!r})"


def load_signing_key(provider: Any) -> bytes:
    """Resolve key bytes through a provider port or a direct bytes/str key."""

    if provider is None:
        raise ReportIntegrityError("report signing key is missing", code="report_signing_key_missing")
    if isinstance(provider, (bytes, bytearray, str)):
        return _clean_key(provider)
    for name in ("load_key", "get_key", "key"):
        attribute = getattr(provider, name, None)
        if callable(attribute):
            try:
                value = attribute()
            except ReportIntegrityError:
                raise
            except FileNotFoundError:
                raise ReportIntegrityError("report signing key is missing", code="report_signing_key_missing") from None
            except OSError:
                raise ReportIntegrityError("report signing key is invalid", code="report_signing_key_invalid") from None
            return _clean_key(value)
        if isinstance(attribute, (bytes, bytearray, str)):
            return _clean_key(attribute)
    raise ReportIntegrityError("report signing key provider is invalid", code="report_signing_key_invalid")


class HMACReportSigner:
    """Sign a canonical report manifest with lowercase hex HMAC-SHA256."""

    def __init__(self, key_provider: SigningKeyProvider | bytes | str | None, *, key_id: str | None = None) -> None:
        self._provider = key_provider
        self._key_id = key_id

    @property
    def key_provider(self) -> Any:
        return self._provider

    def sign_manifest(self, manifest: Mapping[str, Any] | str) -> tuple[str, str]:
        key = load_signing_key(self._provider)
        payload = manifest if isinstance(manifest, str) else manifest_json(manifest)
        signature = hmac.new(key, payload.encode("utf-8"), hashlib.sha256).hexdigest()
        return self._key_id or key_fingerprint(key), signature

    def __repr__(self) -> str:
        return f"HMACReportSigner(key_id={self._key_id!r})"


def compute_report_integrity(
    *,
    run_id: str,
    markdown_body: str,
    summary: Mapping[str, Any],
    signer: HMACReportSigner | None = None,
) -> dict[str, Any]:
    """Compute the integrity object, optionally signing the canonical manifest."""

    if not isinstance(run_id, str) or not run_id.strip():
        raise ValueError("run_id must be non-empty text")
    body = canonical_markdown_body(markdown_body)
    content_sha256 = hashlib.sha256(body.encode("utf-8")).hexdigest()
    summary_sha256 = hashlib.sha256(canonical_summary_json(summary).encode("utf-8")).hexdigest()
    manifest = {
        "version": REPORT_INTEGRITY_VERSION,
        "run_id": run_id,
        "content_sha256": content_sha256,
        "summary_sha256": summary_sha256,
    }
    encoded_manifest = manifest_json(manifest)
    manifest_sha256 = hashlib.sha256(encoded_manifest.encode("utf-8")).hexdigest()
    integrity: dict[str, Any] = {
        "version": REPORT_INTEGRITY_VERSION,
        "run_id": run_id,
        "content_sha256": content_sha256,
        "summary_sha256": summary_sha256,
        "manifest_sha256": manifest_sha256,
        "signed": False,
        "signature_algorithm": None,
        "key_id": None,
        "signature": None,
    }
    if signer is not None:
        key_id, signature = signer.sign_manifest(encoded_manifest)
        integrity.update(
            {
                "signed": True,
                "signature_algorithm": SIGNATURE_ALGORITHM,
                "key_id": key_id,
                "signature": signature,
            }
        )
    return integrity


def render_integrity_footer(integrity: Mapping[str, Any]) -> str:
    return f"{INTEGRITY_BEGIN}\n{_json_canonical(dict(integrity))}\n{INTEGRITY_END}\n"


def render_markdown_with_integrity(markdown_body: str, integrity: Mapping[str, Any]) -> str:
    body = canonical_markdown_body(markdown_body)
    return body + "\n" + render_integrity_footer(integrity)


def extract_integrity(markdown: str) -> dict[str, Any]:
    """Extract and validate the terminal integrity JSON footer from Markdown."""

    if not isinstance(markdown, str):
        raise ReportIntegrityError("report markdown is not text", code="report_integrity_invalid")
    text = markdown.replace("\r\n", "\n").replace("\r", "\n")
    bounds = _footer_bounds(text)
    if bounds is None:
        raise ReportIntegrityError("report integrity footer is missing or malformed", code="report_integrity_invalid")
    _begin_start, payload_start, payload_end, _end_end = bounds
    payload = text[payload_start:payload_end].strip()
    if not payload:
        raise ReportIntegrityError("report integrity footer is empty", code="report_integrity_invalid")
    try:
        parsed = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise ReportIntegrityError("report integrity footer is not JSON", code="report_integrity_invalid") from exc
    if not isinstance(parsed, dict):
        raise ReportIntegrityError("report integrity footer is not an object", code="report_integrity_invalid")
    _validate_integrity_shape(parsed)
    return parsed


def _validate_integrity_shape(integrity: Mapping[str, Any]) -> None:
    if not isinstance(integrity, Mapping):
        raise ReportIntegrityError("report integrity must be a mapping", code="report_integrity_invalid")
    missing = [key for key in _REQUIRED_INTEGRITY if key not in integrity]
    if missing:
        raise ReportIntegrityError(
            f"report integrity is missing field(s): {', '.join(missing)}",
            code="report_integrity_invalid",
        )
    if integrity.get("version") != REPORT_INTEGRITY_VERSION:
        raise ReportIntegrityError("unsupported report integrity version", code="report_integrity_invalid")
    for key in ("run_id",):
        if not isinstance(integrity.get(key), str) or not str(integrity.get(key)).strip():
            raise ReportIntegrityError(f"report integrity {key} is invalid", code="report_integrity_invalid")
    for key in ("content_sha256", "summary_sha256", "manifest_sha256"):
        value = integrity.get(key)
        if not isinstance(value, str) or _SHA256_RE.fullmatch(value) is None:
            raise ReportIntegrityError(f"report integrity {key} is invalid", code="report_integrity_invalid")
    if not isinstance(integrity.get("signed"), bool):
        raise ReportIntegrityError("report integrity signed flag is invalid", code="report_integrity_invalid")
    signed = integrity["signed"]
    if signed:
        if integrity.get("signature_algorithm") != SIGNATURE_ALGORITHM:
            raise ReportIntegrityError("report signature algorithm is invalid", code="report_signature_invalid")
        if not isinstance(integrity.get("key_id"), str) or not str(integrity.get("key_id")).strip():
            raise ReportIntegrityError("report signature key_id is invalid", code="report_signature_invalid")
        if not isinstance(integrity.get("signature"), str) or _SIGNATURE_RE.fullmatch(integrity["signature"]) is None:
            raise ReportIntegrityError("report signature is invalid", code="report_signature_invalid")
    else:
        if any(integrity.get(key) is not None for key in ("signature_algorithm", "key_id", "signature")):
            raise ReportIntegrityError(
                "unsigned report contains unexpected signature fields", code="report_signature_invalid"
            )


@dataclass(frozen=True, slots=True)
class VerificationResult:
    valid: bool
    signed: bool
    run_id: str | None = None
    version: str | None = None
    integrity: Mapping[str, Any] = field(default_factory=dict)
    code: str | None = None
    detail: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "signed": self.signed,
            "run_id": self.run_id,
            "version": self.version,
            "code": self.code,
            "detail": self.detail,
            "integrity": dict(self.integrity),
        }


# ORCHID-MEM: 01a2832e-a5fb-7ccf-88df-7462be260918 — Canonical report digest/HMAC integrity, key providers and verifier with stable failure codes.
class ReportIntegrityVerifier:
    """Verify canonical digests and optional detached HMAC signatures."""

    def _failure(
        self,
        code: str,
        detail: str,
        integrity: Mapping[str, Any] | None = None,
    ) -> VerificationResult:
        value = dict(integrity or {})
        return VerificationResult(
            valid=False,
            signed=bool(value.get("signed", False)),
            run_id=value.get("run_id") if isinstance(value.get("run_id"), str) else None,
            version=value.get("version") if isinstance(value.get("version"), str) else None,
            integrity=value,
            code=code,
            detail=detail,
        )

    def _success(self, integrity: Mapping[str, Any]) -> VerificationResult:
        return VerificationResult(
            valid=True,
            signed=bool(integrity.get("signed", False)),
            run_id=str(integrity.get("run_id")),
            version=str(integrity.get("version")),
            integrity=dict(integrity),
        )

    def _verify_common(
        self,
        integrity: Any,
        *,
        content_sha256: str | None = None,
        summary_sha256: str | None = None,
        key_provider: Any = None,
        signature_sidecar: Any = None,
        expected_key_id: str | None = None,
        require_sidecar: bool = True,
    ) -> VerificationResult:
        try:
            _validate_integrity_shape(integrity)
        except ReportIntegrityError as exc:
            return self._failure(exc.code, str(exc), integrity if isinstance(integrity, Mapping) else None)
        value = dict(integrity)
        if content_sha256 is not None and not hmac.compare_digest(str(value["content_sha256"]), content_sha256):
            return self._failure("report_integrity_invalid", "report content digest mismatch", value)
        if summary_sha256 is not None and not hmac.compare_digest(str(value["summary_sha256"]), summary_sha256):
            return self._failure("report_integrity_invalid", "report summary digest mismatch", value)
        manifest = manifest_from_integrity(value)
        encoded_manifest = manifest_json(manifest)
        recomputed_manifest_sha = hashlib.sha256(encoded_manifest.encode("utf-8")).hexdigest()
        if not hmac.compare_digest(str(value["manifest_sha256"]), recomputed_manifest_sha):
            return self._failure("report_integrity_invalid", "report manifest digest mismatch", value)

        if not value["signed"]:
            if signature_sidecar is not None:
                return self._failure(
                    "report_signature_invalid", "unexpected signature sidecar for unsigned report", value
                )
            return self._success(value)

        try:
            signing_key = load_signing_key(key_provider)
        except ReportIntegrityError as exc:
            return self._failure(exc.code, str(exc), value)
        if signature_sidecar is None:
            if require_sidecar:
                return self._failure("report_signature_invalid", "signature sidecar is missing", value)
        else:
            if isinstance(signature_sidecar, (str, Path)):
                try:
                    raw_sidecar = Path(signature_sidecar).read_bytes().decode("utf-8")
                    sidecar = json.loads(raw_sidecar)
                except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                    return self._failure(
                        "report_signature_invalid", "signature sidecar is unreadable or invalid JSON", value
                    )
            else:
                sidecar = signature_sidecar
            if not isinstance(sidecar, Mapping):
                return self._failure("report_signature_invalid", "signature sidecar is not an object", value)
            for key in _REQUIRED_INTEGRITY:
                if key not in sidecar or sidecar.get(key) != value.get(key):
                    return self._failure("report_signature_invalid", f"signature sidecar mismatch for {key}", value)
        if expected_key_id is not None and str(value.get("key_id")) != expected_key_id:
            return self._failure("report_signature_invalid", "signature key_id does not match expected key_id", value)
        expected_signature = hmac.new(signing_key, encoded_manifest.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(str(value["signature"]), expected_signature):
            return self._failure("report_signature_invalid", "report signature does not match key/manifest", value)
        return self._success(value)

    def verify_markdown(
        self,
        markdown: str,
        *,
        key_provider: Any = None,
        signature_sidecar: Any = None,
        expected_key_id: str | None = None,
        summary: Mapping[str, Any] | None = None,
    ) -> VerificationResult:
        try:
            integrity = extract_integrity(markdown)
        except ReportIntegrityError as exc:
            return self._failure(exc.code, str(exc))
        body = canonical_markdown_body(markdown)
        content_sha = hashlib.sha256(body.encode("utf-8")).hexdigest()
        summary_sha: str | None = None
        if summary is not None:
            summary_sha = hashlib.sha256(canonical_summary_json(summary).encode("utf-8")).hexdigest()
        return self._verify_common(
            integrity,
            content_sha256=content_sha,
            summary_sha256=summary_sha,
            key_provider=key_provider,
            signature_sidecar=signature_sidecar,
            expected_key_id=expected_key_id,
        )

    def verify_summary(
        self,
        summary: Mapping[str, Any],
        *,
        key_provider: Any = None,
        signature_sidecar: Any = None,
        expected_key_id: str | None = None,
        markdown: str | None = None,
    ) -> VerificationResult:
        if not isinstance(summary, Mapping):
            return self._failure("report_integrity_invalid", "report summary is not an object")
        integrity = summary.get("integrity")
        try:
            _validate_integrity_shape(integrity)  # type: ignore[arg-type]
        except ReportIntegrityError as exc:
            return self._failure(exc.code, str(exc), integrity if isinstance(integrity, Mapping) else None)
        summary_sha = hashlib.sha256(canonical_summary_json(summary).encode("utf-8")).hexdigest()
        content_sha: str | None = None
        if markdown is not None:
            content_sha = hashlib.sha256(canonical_markdown_body(markdown).encode("utf-8")).hexdigest()
        return self._verify_common(
            integrity,
            content_sha256=content_sha,
            summary_sha256=summary_sha,
            key_provider=key_provider,
            signature_sidecar=signature_sidecar,
            expected_key_id=expected_key_id,
            require_sidecar=False,
        )

    def verify_file(
        self,
        path: str | Path,
        *,
        key_provider: Any = None,
        key_file: str | Path | None = None,
        key_env: str | None = None,
        key_id: str | None = None,
        environ: Mapping[str, str] | None = None,
        sidecar_path: str | Path | None = None,
    ) -> VerificationResult:
        target = Path(path).expanduser()
        provider = key_provider
        if provider is None and key_file is not None:
            provider = FileSigningKeyProvider(key_file)
        elif provider is None and key_env is not None:
            provider = EnvSigningKeyProvider(key_env, environ=environ)
        raw = target.read_bytes()
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            return self._failure("report_integrity_invalid", "report file is not valid UTF-8")
        explicit_sidecar = Path(sidecar_path).expanduser() if sidecar_path is not None else None
        if target.suffix.lower() == ".json":
            try:
                payload = json.loads(text)
            except json.JSONDecodeError:
                return self._failure("report_integrity_invalid", "report JSON is invalid")
            if not isinstance(payload, Mapping):
                return self._failure("report_integrity_invalid", "report JSON is not an object")
            sidecar: Any = None
            if explicit_sidecar is not None:
                if not explicit_sidecar.exists():
                    return self._failure("report_signature_invalid", "signature sidecar is missing")
                sidecar = self._read_sidecar(explicit_sidecar)
            return self.verify_summary(
                payload, key_provider=provider, signature_sidecar=sidecar, expected_key_id=key_id
            )
        sidecar_file = explicit_sidecar if explicit_sidecar is not None else self._default_sidecar(target)
        sidecar = self._read_sidecar(sidecar_file)
        return self.verify_markdown(
            text,
            key_provider=provider,
            signature_sidecar=sidecar,
            expected_key_id=key_id,
        )

    @staticmethod
    def _default_sidecar(report_path: Path) -> Path | None:
        if report_path.suffix.lower() == ".json" and report_path.name.endswith(".sig.json"):
            return None
        stem = report_path.stem if report_path.suffix else report_path.name
        candidate = report_path.with_name(f"{stem}.sig.json")
        return candidate

    @staticmethod
    def _read_sidecar(path: Path | None) -> Any:
        if path is None or not path.exists():
            return None
        try:
            payload = json.loads(path.read_bytes().decode("utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return {"__invalid__": True}
        return payload
