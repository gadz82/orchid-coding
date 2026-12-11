#!/bin/sh
set -eu

python - <<'PY'
from app import LineItem, total

# Non-uniform line totals distinguish a fee on the sum from a per-item fee.
assert total([LineItem("a", 15, 1), LineItem("b", 15, 1)]) == 33
assert total([]) == 0
PY
