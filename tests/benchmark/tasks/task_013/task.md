# Task 013 — add a discounted-value helper

Fixture: `typescript_app` (`src/catalog.ts`).

## Goal

Add `discountedValue(item, percent)` before `capQuantity`. It returns the line value after removing
`percent` percent, rounding down. Leave the existing functions unchanged.

## Acceptance

`check.sh` imports `discountedValue` and asserts `discountedValue({ price: 1000, quantity: 2 }, 10)`
is 1800 and percent 0 is 2000. The edit must stay inside `src/catalog.ts` and anchor `capQuantity`
with an insert-before operation.
