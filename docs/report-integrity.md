# Report integrity: SHA-256 digests and optional HMAC-SHA256 signing

Every run report built by `ReportBuilder` (the Markdown written to
`~/.orchid/coding/reports/<run_id>.md` and the JSON summary returned by `orchid coding report
--output json`) carries a deterministic canonical SHA-256 integrity manifest. Signing is opt-in:
when `coding.report.integrity.sign` is true the manifest is signed with HMAC-SHA256 using an
operator key and a detached sidecar is written next to the report. Verification works from the
standard-library primitives, the facade, the `orchid coding verify` CLI and the tenant-scoped HTTP
report route. No new runtime dependency is required (`hashlib`, `hmac` and `json` only).

## Canonicalization (`orchid-coding-report-v1`)

The canonical form is versioned as `orchid-coding-report-v1`:

- **Canonical Markdown body** = the rendered report Markdown with the terminal integrity footer
  block excluded (`<!-- orchid-coding:integrity:begin -->` ... `<!-- orchid-coding:integrity:end -->`),
  line endings normalized to LF and trailing newlines collapsed to one. The builder computes the
  digest over the redacted body before appending the footer; prose that happens to mention the
  marker strings is preserved because only a terminal footer is treated as the integrity block.
- **Canonical summary** = the redacted JSON summary mapping with the `integrity` key excluded,
  serialized as `json.dumps(summary, sort_keys=True, separators=(",", ":"), ensure_ascii=False)`.
- `content_sha256` = lowercase hex SHA-256 of the canonical Markdown body's UTF-8 bytes.
- `summary_sha256` = lowercase hex SHA-256 of the canonical summary's UTF-8 bytes.
- `manifest` = canonical UTF-8 JSON
  `{"content_sha256": ..., "run_id": ..., "summary_sha256": ..., "version": "orchid-coding-report-v1"}`
  (keys sorted, compact separators).
- `manifest_sha256` = lowercase hex SHA-256 of the manifest UTF-8 bytes.

The footer embeds the same JSON object as `RunReport.summary["integrity"]`:

```json
{
  "version": "orchid-coding-report-v1",
  "run_id": "run-1",
  "content_sha256": "<64 hex>",
  "summary_sha256": "<64 hex>",
  "manifest_sha256": "<64 hex>",
  "signed": false,
  "signature_algorithm": null,
  "key_id": null,
  "signature": null
}
```

When signed, `signed` is `true`, `signature_algorithm` is `"hmac-sha256"`, `key_id` identifies the
key (default `sha256(key)[:16]`, or the configured `key_id`) and `signature` is the lowercase hex
HMAC-SHA256 of the manifest UTF-8 bytes. Redaction happens before hashing, so the digest covers
the redacted artifacts that are actually written.

Golden vector (fixed test key shown for illustration only; never reuse it):

```text
body    = "# Coding run run-1\n\n- Status: completed\n"
summary = {"counters":{"edits":{"applied":0}},"run":{"id":"run-1"}}
unsigned: content_sha256=0a88a95fe9f518d2fc71ab570e2e64db1601892b1514fe4c62850d07d94a9303
          summary_sha256=d4f08820137159f6b016291272afa0da9a4025308b582f51381c2ba0163ae985
          manifest_sha256=ea4895e8ab657cad35435f328fc0421a950410d7b5c914cddee03c3d9f2f38d9
key     = "fixed-test-key-0123456789" -> key_id=0b3e29bafaeae94a
signed:   signature=39fc2603d9546bb200cdb98fd36065c9705832a8dd2708f3bc7a85dc3e74c717
```

The digest is always computed, even unsigned (`signed: false`, null signature fields). It detects
accidental corruption and tampering; it is not a secret and does not authenticate an adversary who
can recompute the digest. Signing with an operator-held key adds authentication.

## Configuration

`coding.report.integrity` is additive and strict; configs without it keep signing off:

```yaml
coding:
  report:
    integrity:
      sign: false                                # true requires a valid key (fail closed)
      key_file: null                             # path resolved against the config file dir
      key_env: ORCHID_CODING_REPORT_SIGNING_KEY  # env var name holding key bytes
      key_id: null                               # optional stable id; default sha256(key)[:16]
```

| Key | Type | Default | Notes |
|---|---|---|---|
| `sign` | bool | `false` | When true the builder loads the key and fails closed if missing/invalid before writing anything. |
| `key_file` | path or null | `null` | Key bytes file; relative paths resolve against the file that declared them (`~` expanded). Wins over `key_env`. A missing/invalid file never falls back to the environment. |
| `key_env` | env var name | `ORCHID_CODING_REPORT_SIGNING_KEY` | Must match `[A-Za-z_][A-Za-z0-9_]*`. The value is read at signing time and never logged or stored. |
| `key_id` | string or null | `null` | Non-blank operator label recorded in the integrity object; defaults to the first 16 hex characters of `sha256(key)`. |

Key handling contract:

- Key bytes are loaded only through an injected `SigningKeyProvider` port. The built-in adapters
  are `FileSigningKeyProvider`, `EnvSigningKeyProvider`, `FileOrEnvSigningKeyProvider` and
  `StaticSigningKeyProvider` (tests/embedders); `HMACReportSigner` and
  `ReportIntegrityVerifier` accept any provider with `load_key()`.
- Keys are trimmed of leading/trailing whitespace (a trailing newline in a key file is fine) and
  must be non-empty bytes. Missing key material (no provider, a missing key file, or an unset/blank
  environment variable) raises `ReportIntegrityError` with `report_signing_key_missing`; an existing
  empty or whitespace-only file, an unreadable file/directory, or a non-bytes provider result
  raises `report_signing_key_invalid`.
- Key bytes never appear in reports, summaries, sidecars, error messages, reprs, logs or events.
  Error messages may name the configured file path or environment variable, never its value.
- Fingerprints (`key_id`) identify a key for operators; they are not secret but do not replace
  the key.

## Sidecar and file writes

`ReportBuilder.write` creates the reports directory (mode `0700`) and writes files atomically via a
temporary file plus replace, with mode `0600`:

- `<run_id>.md` always carries the embedded footer.
- `<run_id>.sig.json` is written only when signed. It is the canonical JSON object containing the
  same fields as the footer/integrity object (manifest hashes, `signed`, `signature_algorithm`,
  `key_id`, `signature`) and no key material. Rewriting an unsigned report removes a stale sidecar.
  The sidecar is the detached signature required when verifying the Markdown report; JSON summaries
  returned by `report --output json` embed the same signed integrity object and verify on their own.
- A failure while loading the key/build/signing happens before any file is written or the run row is
  updated. During a run, `_write_report` keeps the completed run result and records
  `report write failed: <typed code>: ...` in the result detail instead of claiming a signed report.

## Verification

`ReportIntegrityVerifier` validates the canonical digests, manifest, footer shape and, for signed
reports, the sidecar signature:

- `verify_markdown(markdown, *, key_provider=None, signature_sidecar=None, expected_key_id=None,
  summary=None)` -> `VerificationResult`.
- `verify_summary(summary, *, key_provider=None, signature_sidecar=None, expected_key_id=None,
  markdown=None)` -> `VerificationResult`. Supplying `markdown` also checks `content_sha256`.
- `verify_file(path, ...)` detects `.json` summary files vs Markdown. Markdown reports read the
  sidecar next to the file (`<stem>.sig.json`) unless `sidecar_path` is given. Signed JSON summaries
  verify using the embedded `integrity` signature; an explicit `sidecar_path` is an optional
  cross-check (a missing/mismatched explicit sidecar fails with `report_signature_invalid`).
  Default sidecar discovery is not applied to JSON summaries, so exporting a summary next to an
  existing Markdown sidecar does not break verification. Invalid UTF-8 in a sidecar yields
  `report_signature_invalid`; invalid UTF-8 in the report file yields `report_integrity_invalid`.

`VerificationResult` is a frozen dataclass with `valid`, `signed`, `run_id`, `version`, `integrity`,
`code`, `detail` and `to_dict()`. Stable failure codes:

| Code | Meaning | CLI exit |
|---|---|---:|
| `report_signing_key_missing` | Signed report/key required but key material is missing. | 2 |
| `report_signing_key_invalid` | Key file/provider is empty, unreadable, a directory or non-bytes. | 2 |
| `report_integrity_invalid` | Missing/malformed footer or summary, or a content/summary/manifest digest mismatch (tampered report/summary). | 3 |
| `report_signature_invalid` | Missing/mismatched sidecar, wrong key or signature, wrong `expected_key_id`, unexpected signature on an unsigned report, or unsupported signature algorithm. | 3 |
| `report_not_found` | Verify target file does not exist (CLI/facade path). | 5 |

Unsigned reports verify by digest with no key configured. Signed Markdown reports need their
detached sidecar and a key provider; `verify_markdown` callers pass the sidecar object or path.
Signed JSON summaries (`orchid coding report RUN_ID --output json` or `RunReport.summary`) contain
the signed `integrity` object and verify with the key alone; `signature_sidecar` is an optional
cross-check when supplied. A summary regenerated later (different `generated_at`) therefore
verifies with `orchid coding verify summary.json --key-file ...` without copying the Markdown
sidecar; if you do supply a sidecar it must match that summary's integrity fields. The facade
exposes the same primitive as `await facade.verify_report(path_or_run_id, *, key_provider=None,
key_file=None, key_env=None, key_id=None, sidecar_path=None)`: a path verifies that file; a run id
verifies the recorded report path. Default keys follow explicit overrides, then an injected
`report_key_provider`/`report_signer` provider, then configured `key_file`/`key_env`; a
`report_verifier` can also be injected on the facade.

### CLI

```bash
orchid coding verify ~/.orchid/coding/reports/run-1.md
orchid coding verify ~/.orchid/coding/reports/run-1.md --key-file ~/.orchid/keys/report.key --json
orchid coding verify run-1.md --key-env ORCHID_CODING_REPORT_SIGNING_KEY
orchid coding verify run-1.md --key-file report.key --key-id 0b3e29bafaeae94a --json
orchid coding report run-1 --output json > summary.json
orchid coding verify summary.json --key-file report.key --json   # embedded signature, no sidecar needed
```

Exit codes: `0` valid (signed or unsigned), `3` invalid/tampered report or wrong key/signature/key
id/missing sidecar, `2` missing or invalid key or invalid usage/config (`--key-env` identifier,
`--key-id` blank), `5` report file not found. `--json` prints the `VerificationResult` object
(`valid`, `signed`, `run_id`, `version`, `code`, `detail`, `integrity`) with no ANSI and no key
material; missing-file/usage failures use the standard `{"error": code, "message": ...}` envelope.
`--key-file` wins over `--key-env`; with neither option the default
`ORCHID_CODING_REPORT_SIGNING_KEY` environment variable is tried for signed reports.

### API

`GET /coding/runs/{run_id}/report` is additive and uses the same injected auth/tenant visibility as
other run reads (missing, queued or foreign runs return `404`, never `403`; a closed facade returns
`503`; a missing/invalid signing key configured for generation returns `503`). It returns the
redacted JSON summary including `integrity` by default and `?format=md` returns the redacted
Markdown report capped at the router config `max_report_chars` (default `200000`) with `text/markdown`. No key
material is ever returned. `POST`/decision routes, diff/event routes and existing report CLI
contracts are unchanged.

## Security model and limitations

- **HMAC is symmetric:** verifying a signature requires the same shared key used to sign; anyone
  who can verify can also forge. This matches the chosen stdlib-only design; it authenticates
  origin/integrity for operators holding the key, not public third parties. The HMAC covers the
  canonical manifest (`version`, `run_id`, content/summary hashes); `key_id` is operator metadata
  for key selection and is not itself authenticated. An unsigned report is valid by digest; there
  is no forced-signed verification mode, so strip-to-unsigned is not prevented by the digest alone.
- **Rotation:** `key_id` records which key version produced a signature (default fingerprint). The
  report stores only one signature/key id; there is no multi-signature/key ring. To rotate, write
  new reports with the new key and keep the old key available to verify old reports. Losing a key
  makes its old signatures unverifiable (the canonical digest still detects corruption).
- **No key escrow or HSM:** key files/environment variables are operator-managed; use restrictive
  file permissions (`0600`) and avoid shell history/env leakage. Keys are never persisted by
  `orchid-coding`.
- **Deferred scope:** public-key Ed25519 signing, external timestamping and event-stream hash
  chains are not part of this design (ADR-055; `Q-V2-09` option C, `Q-V2-12` option A).
- **API cap:** the capped `?format=md` HTTP response may truncate the footer; use the original
  file or the JSON summary for digest/signature verification.
- **Migration:** reports written before integrity existed have no footer and fail verification with
  `report_integrity_invalid`; they remain readable as Markdown and regenerating the report with
  `orchid coding report` adds the footer/digest. Unsigned reports remain valid and require no
  sidecar or key; disabling `sign` keeps digests and removes stale sidecars on rewrite.
