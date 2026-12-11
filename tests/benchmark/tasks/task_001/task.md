# Task 001 — service fee on `total`

Fixture: `python_framework` (`app.py`).

## Goal

`total(items)` must add a 10% service fee to the sum of the line subtotals and return whole cents,
rounding down.

## Acceptance

`check.sh` imports `app` and asserts that two 15-cent items total 33 (a per-item fee would
produce 32, so the fee must be on the summed subtotal), and that an empty order totals 0. The edit
must stay inside `app.py` and anchor the existing `total` function.
