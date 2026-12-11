#!/bin/sh
set -eu

python - <<'PY'
import inspect

from app import LineItem

item = LineItem("a", 1000, 2)
assert item.discounted(10) == 1800
assert item.discounted(0) == 2000
assert LineItem.discounted.__qualname__.startswith("LineItem.")
assert inspect.getsourcelines(LineItem.discounted)[1] < inspect.getsourcelines(LineItem.subtotal)[1]
PY
