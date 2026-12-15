# Task 010 — add a requisition value type

Fixture: `python_framework` (`inventory.py`).

## Goal

Add a frozen `Requisition` dataclass before `StockLedger`, with `sku: str` and `quantity: int`
fields. Leave the ledger behaviour unchanged.

## Acceptance

`check.sh` imports `Requisition` and `StockLedger`, asserts `Requisition("widget", 3)` keeps both
fields, and asserts assigning a field raises `dataclasses.FrozenInstanceError`. The edit must stay
inside `inventory.py` and anchor the `StockLedger` type before its definition.
