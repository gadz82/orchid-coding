# Task 006 — format cents as dollars

Fixture: `python_framework` (`app.py`).

## Goal

`format_total(items)` must render the order total as dollars and cents with two decimal places,
for example `$2.50`, instead of the current `"250 cents"` text.

## Acceptance

`check.sh` imports `format_total` and `LineItem`, asserts `format_total([LineItem("a", 250)])` is
`"$2.50"`, and asserts an empty order is `"$0.00"`. The edit must stay inside `app.py` and anchor
the existing `format_total` function.
