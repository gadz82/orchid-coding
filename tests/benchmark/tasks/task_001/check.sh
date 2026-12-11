#!/bin/sh
set -eu

python - <<'PY'
from app import LineItem, total

# 17 + 29 = 46: floor fee 4 -> 50, round fee 5 -> 51, per-item floor fee 3 -> 49.
assert total([LineItem("a", 17, 1), LineItem("b", 29, 1)]) == 50
assert total([]) == 0
PY
