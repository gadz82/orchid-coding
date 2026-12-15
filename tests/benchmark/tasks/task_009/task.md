# Task 009 — report the stock shortfall

Fixture: `python_framework` (`inventory.py`).

## Goal

Add `StockLedger.shortfall(target)` after `available`. It returns how many additional units are
needed to reach `target`, and zero when the target is already met.

## Acceptance

`check.sh` builds `StockLedger(on_hand=5, reserved=2)`, asserts `shortfall(10) == 7` and
`shortfall(2) == 0`, and asserts `shortfall` is defined after `available`. The edit must stay inside
`inventory.py` and anchor `StockLedger.available` with an insert-after operation.
