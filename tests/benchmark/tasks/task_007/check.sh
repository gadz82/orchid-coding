#!/bin/sh
set -eu

python - <<'PY'
from inventory import StockLedger

ledger = StockLedger(on_hand=5)
assert ledger.reserve(3) == 3
assert ledger.reserve(4) == 5
assert ledger.reserved == 5
PY
