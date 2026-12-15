# Task 012 — add a service fee to stock value

Fixture: `typescript_app` (`src/catalog.ts`).

## Goal

`stockValue(items)` must add a 10% service fee to the summed stock value and return whole currency
units, rounding down.

## Acceptance

`check.sh` imports `stockValue` and asserts a 100-unit line becomes 110, an empty list becomes 0,
and a 150-unit line becomes 165. The edit must stay inside `src/catalog.ts` and anchor the
`stockValue` function.
