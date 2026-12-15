# Task 014 — add an inventory report type

Fixture: `typescript_app` (`src/catalog.ts`).

## Goal

Add an `InventoryReport` class before `Catalog`. It stores a total and exposes
`describe(): string` returning `inventory:<total>`. Leave the existing catalog behaviour unchanged.

## Acceptance

`check.sh` imports `InventoryReport` and `Catalog`, asserts `new InventoryReport(7).describe()` is
`"inventory:7"`, and asserts `new Catalog([]).value()` is 0. The edit must stay inside
`src/catalog.ts` and anchor the `Catalog` type with an insert-before operation.
