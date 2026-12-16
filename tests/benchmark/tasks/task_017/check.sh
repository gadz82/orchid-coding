#!/bin/sh
set -eu

cat > go/benchmark_shipping_fee_test.go <<'GO'
package main

import "testing"

func TestShippingFeeCap(t *testing.T) {
	if got := ShippingFee(3); got != 15 {
		t.Fatalf("expected 15, got %d", got)
	}
	if got := ShippingFee(25); got != 50 {
		t.Fatalf("expected the unit cap, got %d", got)
	}
}
GO
mkdir -p .benchmark-tmp .benchmark-gocache
GOTMPDIR="$PWD/.benchmark-tmp" TMPDIR="$PWD/.benchmark-tmp" GOCACHE="$PWD/.benchmark-gocache" \
    GO111MODULE=off go test ./go
rm -rf .benchmark-tmp .benchmark-gocache go/benchmark_shipping_fee_test.go
