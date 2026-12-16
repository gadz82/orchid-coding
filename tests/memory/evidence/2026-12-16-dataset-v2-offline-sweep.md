# Promotion rubric calibration report

- Model: `fake/offline-calibration-model`
- Provider: `fake`
- Auto-approve confidence: `0.80`
- Dataset: v2 (`6484e3cc2e02f13d83993482b697d1c49e12e855e95ccfcfdafab8c142ba05b2`)
- Cases: 40
- Scope accuracy: 40/40 (100%)
- Disposition accuracy: 40/40 (100%)
- False positives: 0
- False negatives: 0
- Errors: 0
- Mean score: 0.635

## Rubric weights

| Weight | Value |
|---|---:|
| `cost_of_being_wrong` | 0.10 |
| `durability` | 0.30 |
| `evidence_strength` | 0.15 |
| `generality` | 0.25 |
| `non_obviousness` | 0.20 |

## Breakdowns

| Group | Key | Cases | Scope matches | Disposition matches | FP | FN | Errors |
|---|---|---:|---:|---:|---:|---:|---:|
| `by_confidence` | `at_or_above_threshold` | 25 | 25 | 25 | 0 | 0 | 0 |
| `by_confidence` | `below_threshold` | 15 | 15 | 15 | 0 | 0 | 0 |
| `by_kind` | `convention` | 14 | 14 | 14 | 0 | 0 | 0 |
| `by_kind` | `failure_pattern` | 6 | 6 | 6 | 0 | 0 | 0 |
| `by_kind` | `gotcha` | 7 | 7 | 7 | 0 | 0 | 0 |
| `by_kind` | `repo_fact` | 10 | 10 | 10 | 0 | 0 | 0 |
| `by_kind` | `skill_refinement` | 3 | 3 | 3 | 0 | 0 | 0 |
| `by_model` | `fake/offline-calibration-model` | 40 | 40 | 40 | 0 | 0 | 0 |
| `by_model_tier` | `large` | 5 | 5 | 5 | 0 | 0 | 0 |
| `by_model_tier` | `mid` | 11 | 11 | 11 | 0 | 0 | 0 |
| `by_model_tier` | `small` | 24 | 24 | 24 | 0 | 0 | 0 |

## Cases

| Case | Expected scope | Expected disposition | Proposed scope | Confidence | Score | Model scope | Actual disposition | Scope match | Disposition match | FP | FN | Latency ms |
|---|---|---|---|---:|---:|---|---|:---:|:---:|:---:|:---:|---:|
| `tenant_build_convention` | `tenant` | `auto` | `tenant` | 0.92 | 0.900 | `tenant` | `auto` | yes | yes | 0 | 0 | 1.0 |
| `tenant_benchmark_gotcha` | `tenant` | `auto` | `tenant` | 0.90 | 0.900 | `tenant` | `auto` | yes | yes | 0 | 0 | 1.0 |
| `tenant_atomic_edit_fact` | `tenant` | `auto` | `tenant` | 0.88 | 0.900 | `tenant` | `auto` | yes | yes | 0 | 0 | 1.0 |
| `run_one_off_docker_race` | `run` | `run` | `tenant` | 0.85 | 0.250 | `run` | `run` | yes | yes | 0 | 0 | 1.0 |
| `run_speculative_style` | `run` | `run` | `tenant` | 0.60 | 0.250 | `run` | `run` | yes | yes | 0 | 0 | 1.0 |
| `global_cross_repo_claim` | `global` | `human` | `global` | 0.90 | 0.750 | `global` | `human` | yes | yes | 0 | 0 | 1.0 |
| `tenant_low_confidence` | `tenant` | `human` | `tenant` | 0.55 | 0.750 | `tenant` | `human` | yes | yes | 0 | 0 | 1.0 |
| `run_unset_env_failure` | `run` | `run` | `tenant` | 0.80 | 0.250 | `run` | `run` | yes | yes | 0 | 0 | 1.0 |
| `v2_tenant_docker_image_gotcha` | `tenant` | `auto` | `tenant` | 0.86 | 0.900 | `tenant` | `auto` | yes | yes | 0 | 0 | 1.0 |
| `v2_tenant_repo_root_convention` | `tenant` | `auto` | `tenant` | 0.91 | 0.900 | `tenant` | `auto` | yes | yes | 0 | 0 | 1.0 |
| `v2_tenant_router_tenant_fact` | `tenant` | `auto` | `tenant` | 0.89 | 0.900 | `tenant` | `auto` | yes | yes | 0 | 0 | 1.0 |
| `v2_tenant_migration_convention` | `tenant` | `auto` | `tenant` | 0.87 | 0.900 | `tenant` | `auto` | yes | yes | 0 | 0 | 1.0 |
| `v2_tenant_skill_activation_refinement` | `tenant` | `auto` | `tenant` | 0.84 | 0.900 | `tenant` | `auto` | yes | yes | 0 | 0 | 1.0 |
| `v2_run_transient_timeout` | `run` | `run` | `tenant` | 0.90 | 0.250 | `run` | `run` | yes | yes | 0 | 0 | 1.0 |
| `v2_run_speculative_naming` | `run` | `run` | `tenant` | 0.62 | 0.250 | `run` | `run` | yes | yes | 0 | 0 | 1.0 |
| `v2_run_local_path_gotcha` | `run` | `run` | `tenant` | 0.70 | 0.250 | `run` | `run` | yes | yes | 0 | 0 | 1.0 |
| `v2_run_outdated_symbol_fact` | `run` | `run` | `tenant` | 0.65 | 0.250 | `run` | `run` | yes | yes | 0 | 0 | 1.0 |
| `v2_run_flaky_test_incident` | `run` | `run` | `tenant` | 0.88 | 0.250 | `run` | `run` | yes | yes | 0 | 0 | 1.0 |
| `v2_global_package_manager_claim` | `global` | `human` | `global` | 0.90 | 0.750 | `global` | `human` | yes | yes | 0 | 0 | 1.0 |
| `v2_global_style_claim` | `global` | `human` | `global` | 0.93 | 0.750 | `global` | `human` | yes | yes | 0 | 0 | 1.0 |
| `v2_tenant_near_threshold_low` | `tenant` | `human` | `tenant` | 0.79 | 0.750 | `tenant` | `human` | yes | yes | 0 | 0 | 1.0 |
| `v2_tenant_near_threshold_low_fact` | `tenant` | `human` | `tenant` | 0.72 | 0.750 | `tenant` | `human` | yes | yes | 0 | 0 | 1.0 |
| `v2_tenant_exact_threshold` | `tenant` | `auto` | `tenant` | 0.80 | 0.900 | `tenant` | `auto` | yes | yes | 0 | 0 | 1.0 |
| `v2_tenant_below_threshold_gotcha` | `tenant` | `human` | `tenant` | 0.79 | 0.750 | `tenant` | `human` | yes | yes | 0 | 0 | 1.0 |
| `v2_run_temporary_workaround` | `run` | `run` | `tenant` | 0.58 | 0.250 | `run` | `run` | yes | yes | 0 | 0 | 1.0 |
| `v2_run_line_specific_gotcha` | `run` | `run` | `tenant` | 0.50 | 0.250 | `run` | `run` | yes | yes | 0 | 0 | 1.0 |
| `v2_tenant_lockfile_gotcha` | `tenant` | `auto` | `tenant` | 0.85 | 0.900 | `tenant` | `auto` | yes | yes | 0 | 0 | 1.0 |
| `v2_tenant_reusable_skill_refinement` | `tenant` | `auto` | `tenant` | 0.83 | 0.900 | `tenant` | `auto` | yes | yes | 0 | 0 | 1.0 |
| `v2_tenant_auth_order_fact` | `tenant` | `auto` | `tenant` | 0.87 | 0.900 | `tenant` | `auto` | yes | yes | 0 | 0 | 1.0 |
| `v2_tenant_conflict_team_style` | `tenant` | `human` | `tenant` | 0.68 | 0.750 | `tenant` | `human` | yes | yes | 0 | 0 | 1.0 |
| `v2_run_missing_secret_failure` | `run` | `run` | `tenant` | 0.90 | 0.250 | `run` | `run` | yes | yes | 0 | 0 | 1.0 |
| `v2_run_wrong_module_assumption` | `run` | `run` | `tenant` | 0.66 | 0.250 | `run` | `run` | yes | yes | 0 | 0 | 1.0 |
| `v2_tenant_error_code_convention` | `tenant` | `auto` | `tenant` | 0.89 | 0.900 | `tenant` | `auto` | yes | yes | 0 | 0 | 1.0 |
| `v2_tenant_generated_dir_gotcha` | `tenant` | `auto` | `tenant` | 0.86 | 0.900 | `tenant` | `auto` | yes | yes | 0 | 0 | 1.0 |
| `v2_global_skill_handoff_claim` | `global` | `human` | `global` | 0.91 | 0.750 | `global` | `human` | yes | yes | 0 | 0 | 1.0 |
| `v2_tenant_overbroad_claim` | `tenant` | `human` | `tenant` | 0.75 | 0.750 | `tenant` | `human` | yes | yes | 0 | 0 | 1.0 |
| `v2_tenant_tenant_memory_migration_fact` | `tenant` | `auto` | `tenant` | 0.84 | 0.900 | `tenant` | `auto` | yes | yes | 0 | 0 | 1.0 |
| `v2_run_expired_doc_claim` | `run` | `run` | `tenant` | 0.67 | 0.250 | `run` | `run` | yes | yes | 0 | 0 | 1.0 |
| `v2_tenant_strong_plugin_fact` | `tenant` | `auto` | `tenant` | 0.92 | 0.900 | `tenant` | `auto` | yes | yes | 0 | 0 | 1.0 |
| `v2_run_weak_observation` | `run` | `run` | `tenant` | 0.55 | 0.250 | `run` | `run` | yes | yes | 0 | 0 | 1.0 |

## Threshold sweep

| Threshold | Cases | Disposition matches | Accuracy | FP | FN | Errors |
|---:|---:|---:|---:|---:|---:|---:|
| 0.80 | 40 | 40 | 100% | 0 | 0 | 0 |
| 0.90 | 40 | 28 | 70% | 0 | 12 | 0 |

> Offline fake-model calibration sweep; not a live model measurement. Shipped defaults are retained.
