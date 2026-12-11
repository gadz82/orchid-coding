# Task 002 — add a discount method

Fixture: `python_framework` (`app.py`).

## Goal

Add `LineItem.discounted(percent)`, which returns the line subtotal after removing `percent`
percent, rounding down. Keep the method inside `LineItem`, before `subtotal`.

## Acceptance

`check.sh` builds `LineItem("a", 1000, 2)` and asserts `discounted(10) == 1800` and
`discounted(0) == 2000`, and asserts the source defines `discounted` before `subtotal`. The edit
must stay inside `app.py`.
