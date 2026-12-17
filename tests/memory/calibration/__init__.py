"""Fixed, labeled promotion-rubric calibration datasets and runner."""

from __future__ import annotations

from .cases import CALIBRATION_CASES_V1, CalibrationCase
from .dataset_v2 import (
    CALIBRATION_CASES_V2,
    DATASET_VERSION,
    MINIMUM_CASES,
    assert_valid_dataset,
    dataset_hash,
    dataset_payload,
    validate_dataset,
)
from .runner import (
    ENV_PROMOTION_MODEL,
    CalibrationOutcome,
    CalibrationReport,
    ThresholdResult,
    evaluate_threshold_sweep,
    main,
    render_summary,
    render_threshold_sweep,
    run_calibration,
    run_candidate_sweep,
    select_default_decision,
    summarize_audit_rows,
)

CALIBRATION_CASES = CALIBRATION_CASES_V2

__all__ = [
    "CALIBRATION_CASES",
    "CALIBRATION_CASES_V1",
    "CALIBRATION_CASES_V2",
    "DATASET_VERSION",
    "ENV_PROMOTION_MODEL",
    "MINIMUM_CASES",
    "CalibrationCase",
    "CalibrationOutcome",
    "CalibrationReport",
    "ThresholdResult",
    "assert_valid_dataset",
    "dataset_hash",
    "dataset_payload",
    "evaluate_threshold_sweep",
    "main",
    "render_summary",
    "render_threshold_sweep",
    "run_calibration",
    "run_candidate_sweep",
    "select_default_decision",
    "summarize_audit_rows",
    "validate_dataset",
]
