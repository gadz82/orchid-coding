# Task 004 — cap bulk quantity in Go

Fixture: `polyglot` (`go/main.go`).

## Goal

`Subtotal` must cap `item.Quantity` at 10 before multiplying. Leave `Total` and `main` unchanged.

## Acceptance

`check.sh` compiles a temporary Go test that calls `Subtotal` directly and asserts 1000 for 25
units at 100, and asserts `main` still prints `Subtotal(...)`. The edit must stay inside
`go/main.go` and anchor the `return` line of `Subtotal`.
