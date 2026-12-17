# Repository map and incremental symbol cache

`RepoMapBuilder` builds a deterministic, signature-only index of the target worktree. Python files
use `ast`; other text languages use the conservative lexical fallback (optionally tree-sitter for
supported extensions); binaries, symlinks, files over `max_file_bytes` and excluded paths are
skipped. `RepoMap.render` ranks deterministically by task paths/terms and import fan-in, and never
emits function bodies.

## Incremental refresh

`symbols/incremental.py` provides `IncrementalRepoMapRefresher`. `RepoMapBuilder.build(cache=...)`
uses it automatically (`refresh="auto"`) when the cache supports versioned snapshots (the
`SymbolCache` facade and compatible caches); pass `refresh="full"` to force the original full
walk+parse path, or omit the cache for a cache-free full build. Legacy fakes exposing only
`get`/`put` keep the old per-file cache path.

- **Key and scope:** the builder derives `backend_version` (parser version plus tree-sitter
  availability), `scope_hash` (canonical include/exclude/max-file-bytes) and target include/exclude
  hashes, and configures the injected `SymbolCache` key metadata. A changed scope/version has no
  matching snapshot and triggers a full rebuild in the new scope; superseded scope rows for the
  repository are removed when detected.
- **Snapshot:** matching rows are loaded in one batch (`list_entries`), validated and reused by
  exact `(path, content SHA-256)`; corrupt/legacy/empty-metadata/version-mismatched rows are
  misses and are reparsed/replaced. Deleted or renamed-old paths are removed from the cache in a
  batch (`cache.delete`); a rename is treated as delete-old + parse-new (no path-special reuse).
- **Content source of truth:** the current target tree is walked with the same include/exclude,
  max-size, binary, UTF-8 and symlink rules as the full builder; every candidate file is hashed by
  content SHA-256. `cache.get` is not relied on for incremental hits, and mtime is never used as a
  cache key. `git status --porcelain=v1 -z --untracked-files=all` (injectable `git_runner` seam, no
  shell) is consumed as best-effort reconciliation diagnostics (`last_reconciliation`: candidate/
  snapshot/parsed/deleted counts) while the content-hash scan remains authoritative; a missing/
  non-git/failing git binary falls back silently. `clock` records `last_refreshed_at` for the
  refresh timing hook. Only unchanged entries avoid reparsing; added/modified/
  untracked/ignored target files are parsed when missing and written back with `put`.
- **Parity:** incremental and full builds produce byte-identical `RepoMap.files` and rendered
  output; only the `parsed` list/counters differ. `build_with_cache` returns `(RepoMap, stats)`
  with per-refresh `hits`, `misses`, `parsed`, `deleted`, `evicted`, `reused` and `entries`; the
  builder also exposes `last_stats` and `parsed`. `SymbolCache.stats()` reports cumulative
  metadata-only counters (`hits`, `misses`, `entries`, `evicted`, `parsed`) — never file content.
- **Eviction/redaction:** `SymbolCache` enforces `max_entries` (from cache construction or
  builder `max_entries`/`coding.cache.max_entries`) using repo-wide lightweight path/count
  bookkeeping and atomic prune; cache rows store symbol metadata only (no source bodies) and
  remain redacted through `RedactingCodingStore`.

## CLI observability

`orchid coding map --stats` prints cache/refresh counters only (default human `key=value` line,
or `--json` object) and does not print source content; the normal `map` command output is
unchanged when `--stats` is absent. The stats command uses `coding.store.path` and
`coding.cache.max_entries` to exercise the real incremental cache.

## Performance evidence

The deterministic 1,000-file fixture (12 Python functions each) records measured cold full
rebuild (empty cache) versus incremental refresh modifying 2 files in
`tests/symbols/evidence/incremental_1000_files.json` and `.md`. The evidence test recomputes medians
and ratios and verifies unchanged files are not reparsed (`parsed == 2`, `hits == 998`); the
measured speedup must meet the >=5x target on the recorded host. Existing cold 1,000-file <2s tests
and non-LLM overhead targets remain unchanged. Timing varies by host/filesystem; evidence includes
environment/method notes and is not tuned to a threshold.

## Limits and fallback

Incremental refresh still scans/hashes the target tree for correctness (the optimization is
avoiding reparsing unchanged files plus batch snapshot store reads); non-git checkouts and git
errors are fully supported. Cache corruption, missing rows, legacy empty metadata and
version/scope mismatches rebuild cleanly. No model/provider/Docker call is made by the map or
cache; no new dependency or source-body storage is introduced.
