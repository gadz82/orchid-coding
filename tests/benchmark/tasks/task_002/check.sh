#!/bin/sh
set -eu

python - <<'PY'
import ast
from pathlib import Path

from app import LineItem

item = LineItem("a", 1000, 2)
assert item.discounted(10) == 1800
assert item.discounted(0) == 2000
tree = ast.parse(Path("app.py").read_text(encoding="utf-8"))
line_item = next(
    node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "LineItem"
)
lines = {
    node.name: node.lineno
    for node in line_item.body
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    and node.name in {"discounted", "subtotal"}
}
assert lines["discounted"] < lines["subtotal"]
PY
