# Task 011 — add a loyalty-points helper

Fixture: `python_framework` (`app.py`).

## Goal

Append `loyalty_points(items)` to `app.py`. It returns one point per whole dollar of the order
total, using `total(items)` and integer division.

## Acceptance

`check.sh` imports `loyalty_points` and `LineItem`, asserts
`loyalty_points([LineItem("a", 250)]) == 2` and `loyalty_points([]) == 0`. The edit must stay inside
`app.py` and append a module-level function without changing existing definitions.
