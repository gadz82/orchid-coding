# Task 019 — add a total-with-shipping helper

Fixture: `polyglot` (`go/shipping.go`).

## Goal

Append `TotalWithShipping(items)` to `go/shipping.go`. It returns `Total(items)` plus
`ShippingFee(len(items))`; leave existing declarations unchanged.

## Acceptance

`check.sh` compiles a temporary Go test that asserts
`TotalWithShipping([]Item{{Price: 100, Quantity: 2}}) == 205`. The edit must stay inside
`go/shipping.go` and use a module-level append.
