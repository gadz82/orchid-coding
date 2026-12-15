#!/bin/sh
set -eu

python - <<'PY'
import dataclasses

from inventory import Requisition, StockLedger

requisition = Requisition("widget", 3)
assert requisition.sku == "widget"
assert requisition.quantity == 3
try:
    requisition.quantity = 4
except dataclasses.FrozenInstanceError:
    pass
else:
    raise AssertionError("Requisition must be frozen")
assert StockLedger(on_hand=2).available() == 2
PY
