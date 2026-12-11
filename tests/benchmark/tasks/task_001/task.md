# Task 001 — service fee on `total`

Fixture: `python_framework` (`app.py`).

## Goal

`total(items)` must add a 10% service fee to the sum of the line subtotals and return whole cents,
rounding down.

## Acceptance

`check.sh` imports `app` and asserts that two items at 1000 cents each total 2200, and that an empty
order totals 0. The edit must stay inside `app.py` and anchor the existing `total` function.
