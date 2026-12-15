#!/bin/sh
set -eu

python - <<'PY'
import inspect

from inventory import StockLedger

ledger = StockLedger(on_hand=5, reserved=2)
assert ledger.shortfall(10) == 7
assert ledger.shortfall(2) == 0
assert inspect.getsourcelines(StockLedger.available)[1] < inspect.getsourcelines(StockLedger.shortfall)[1]
PY
