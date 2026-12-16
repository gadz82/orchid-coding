# Task 018 — add a discount rule type

Fixture: `polyglot` (`go/shipping.go`).

## Goal

Add a `DiscountRule` struct before `RateCard`, with one exported `Percent int` field. Leave the
existing rate card unchanged.

## Acceptance

`check.sh` compiles a temporary Go test that builds `DiscountRule{Percent: 10}` and asserts the
field value, and asserts `RateCard{Base: 100, PerUnit: 5}` still compiles. The edit must stay inside
`go/shipping.go` and anchor the `RateCard` type with an insert-before operation.
