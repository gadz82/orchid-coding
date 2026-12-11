#!/bin/sh
set -eu

python - <<'PY'
from app import LineItem

item = LineItem("a", 1000, 2)
assert item.discounted(10) == 1800
assert item.discounted(0) == 2000
PY
