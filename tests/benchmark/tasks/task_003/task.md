# Task 003 — cap bulk quantity

Fixture: `typescript_app` (`src/index.ts`).

## Goal

`total(products)` must cap each product's quantity at 10 before summing its subtotal.

## Acceptance

`check.sh` runs the module with Node's type stripping and asserts that a 25-unit line at 100 plus a
2-unit line at 50 totals 1100, while `subtotal` alone remains 2500 (the cap must live in `total`).
The edit must stay inside `src/index.ts` and anchor the `reduce` return line of `total`.
