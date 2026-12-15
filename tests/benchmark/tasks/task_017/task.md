# Task 017 — cap shipping units

Fixture: `polyglot` (`go/shipping.go`).

## Goal

`ShippingFee(units)` must charge for at most 10 units. Keep the per-unit fee at 5 and leave the
other declarations unchanged.

## Acceptance

`check.sh` compiles a temporary Go test that asserts `ShippingFee(3) == 15`, `ShippingFee(10) == 50`
and `ShippingFee(25) == 50`. The edit must stay inside `go/shipping.go` and anchor the `ShippingFee`
function.
