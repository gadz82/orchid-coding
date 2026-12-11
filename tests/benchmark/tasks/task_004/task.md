# Task 004 — cap bulk quantity in Go

Fixture: `polyglot` (`go/main.go`).

## Goal

`Subtotal` must cap `item.Quantity` at 10 before multiplying. Leave `Total` and `main` unchanged.

## Acceptance

`check.sh` runs `go/main.go` and asserts that the printed subtotal for 25 units at 100 is 1000. The
edit must stay inside `go/main.go` and anchor the `return` line of `Subtotal`.
