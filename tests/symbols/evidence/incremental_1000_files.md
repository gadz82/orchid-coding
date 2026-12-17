# Incremental repo-map evidence — 1,000-file fixture

- Schema: `orchid-coding-symbol-map-evidence-v1`
- Generated: 2026-12-17T08:00:13.969213+00:00
- Commit/base: P-139 worktree (base dcd10d9)
- Environment: Python 3.13.15, macOS-27.2.1-arm64-arm-64bit-Mach-O, 10 CPUs
- Fixture: 1,000 Python files (12 functions each); 2 files modified between warm measurements
- Method: Median of 3 cold builds with a fresh empty SQLite SymbolCache vs 3 incremental refreshes modifying 2 of 1000 files with a warm versioned cache; same deterministic fixture and RepoMapBuilder.

| Measurement | Seconds | Parsed files |
|---|---:|---:|
| Cold full rebuild (empty cache), runs 0.9587, 0.9568, 0.9631 | median 0.9587 | [1000, 1000, 1000] |
| Incremental refresh (warm cache), runs 0.0854, 0.0898, 0.0859 | median 0.0859 | [2, 2, 2] |

- Measured incremental speedup: **11.16x** (target >= 5x)
- Unchanged entries not reparsed: True (hits [998, 998, 998])
- Existing 1,000-file cold rebuild target (<2s no-cache) remains covered by `tests/symbols/test_repo_map.py`; this cached cold fixture also stays below 2s.

## Notes / caveats

- Timing is local wall-clock and machine-dependent; evidence ratio is measured, not tuned.
- Incremental still scans and hashes the target tree for content correctness; cache reuse avoids reparsing unchanged files.
- Cold full rebuild remains below the 2s target on the measured host.
