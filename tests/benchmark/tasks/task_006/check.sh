#!/bin/sh
set -eu

python - <<'PY'
from app import LineItem, format_total

assert format_total([LineItem("a", 250, 1)]) == "$2.50"
assert format_total([]) == "$0.00"
PY
