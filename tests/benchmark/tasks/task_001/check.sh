#!/bin/sh
set -eu

python - <<'PY'
from app import LineItem, total

assert total([LineItem("a", 1000, 2)]) == 2200
assert total([]) == 0
PY
