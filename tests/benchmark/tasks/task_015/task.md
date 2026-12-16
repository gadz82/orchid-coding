# Task 015 — cap quantities at a hard limit

Fixture: `typescript_app` (`src/catalog.ts`).

## Goal

`capQuantity(item, limit)` must cap at the caller's limit and never above 10, whichever is lower.
Return a copy and leave the input unchanged.

## Acceptance

`check.sh` imports `capQuantity`, asserts `capQuantity({ quantity: 25 }, 25).quantity` is 10,
`capQuantity({ quantity: 6 }, 4).quantity` is 4, and the input object still has its original
quantity. The edit must stay inside `src/catalog.ts` and anchor the `capQuantity` function.
