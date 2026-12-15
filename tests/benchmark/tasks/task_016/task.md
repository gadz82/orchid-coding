# Task 016 — parse formatted cents

Fixture: `typescript_app` (`src/format.ts`).

## Goal

Append `parseCents(value)` to `src/format.ts`. It parses `$2.50` back to 250 and `$2` to 200.
Leave `formatCents` unchanged.

## Acceptance

`check.sh` imports both functions and asserts `formatCents(250)` is `"$2.50"`,
`parseCents("$2.50")` is 250 and `parseCents("$2")` is 200. The edit must stay inside
`src/format.ts` and use a module-level append.
