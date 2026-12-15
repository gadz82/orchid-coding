#!/bin/sh
set -eu

python - <<'PY'
from app import LineItem, loyalty_points

assert loyalty_points([LineItem("a", 250, 1)]) == 2
assert loyalty_points([]) == 0
PY
