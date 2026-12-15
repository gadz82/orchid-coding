# Task 007 — cap a reservation at stock on hand

Fixture: `python_framework` (`inventory.py`).

## Goal

`StockLedger.reserve(quantity)` must never reserve more than `on_hand`; it returns the current
reserved quantity after applying the capped reservation.

## Acceptance

`check.sh` builds `StockLedger(on_hand=5)`, asserts `reserve(3) == 3`, then asserts `reserve(4) == 5`
and `ledger.reserved == 5`. The edit must stay inside `inventory.py` and anchor the existing
`StockLedger.reserve` method.
