#!/bin/sh
set -eu

python - <<'PY'
from pathlib import Path

from app import LineItem

item = LineItem("a", 1000, 2)
assert item.discounted(10) == 1800
assert item.discounted(0) == 2000
source = Path("app.py").read_text(encoding="utf-8")
assert source.index("def discounted") < source.index("def subtotal")
PY
