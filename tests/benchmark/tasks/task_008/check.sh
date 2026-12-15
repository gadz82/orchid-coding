#!/bin/sh
set -eu

python - <<'PY'
import inspect

from inventory import StockLedger

ledger = StockLedger(on_hand=10, reserved=4)
assert ledger.commit(4) == 6
assert ledger.on_hand == 6
assert ledger.reserved == 0
assert ledger.commit(9) == 6
assert inspect.getsourcelines(StockLedger.commit)[1] < inspect.getsourcelines(StockLedger.release)[1]
PY
