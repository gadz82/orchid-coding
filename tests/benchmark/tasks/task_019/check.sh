#!/bin/sh
set -eu

cat > go/benchmark_total_with_shipping_test.go <<'GO'
package main

import "testing"

func TestTotalWithShipping(t *testing.T) {
	items := []Item{{Price: 100, Quantity: 2}}
	if got := TotalWithShipping(items); got != 205 {
		t.Fatalf("expected 205, got %d", got)
	}
}
GO
mkdir -p .benchmark-tmp .benchmark-gocache
GOTMPDIR="$PWD/.benchmark-tmp" TMPDIR="$PWD/.benchmark-tmp" GOCACHE="$PWD/.benchmark-gocache" \
    GO111MODULE=off go test ./go
rm -rf .benchmark-tmp .benchmark-gocache go/benchmark_total_with_shipping_test.go
