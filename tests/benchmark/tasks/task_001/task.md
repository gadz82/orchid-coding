# Task 001 — service fee on `total`

Fixture: `python_framework` (`app.py`).

## Goal

`total(items)` must add a 10% service fee to the sum of the line subtotals and return whole cents,
rounding down.

## Acceptance

`check.sh` imports `app` and asserts that items of 17 and 29 cents total 50: the fee must be
floor(46/10) = 4 on the summed subtotal (a round would give 51 and a per-item floor 49). An empty
order totals 0. The edit must stay inside `app.py` and anchor the existing `total` function.
