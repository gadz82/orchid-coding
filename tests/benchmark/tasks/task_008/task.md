# Task 008 — commit reserved stock

Fixture: `python_framework` (`inventory.py`).

## Goal

Add `StockLedger.commit(quantity)` before `release`. It ships at most the reserved quantity,
reduces both `on_hand` and `reserved` by the shipped amount, and returns the remaining available
stock.

## Acceptance

`check.sh` builds `StockLedger(on_hand=10, reserved=4)`, asserts `commit(4) == 6`, asserts
`on_hand == 6` and `reserved == 0`, then asserts `commit(9) == 6` (nothing is reserved, so nothing ships). It also asserts `commit` is
defined before `release`. The edit must stay inside `inventory.py` and anchor
`StockLedger.release` with an insert-before operation.
