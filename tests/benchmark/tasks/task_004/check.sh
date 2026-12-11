#!/bin/sh
set -eu

cat > go/benchmark_test.go <<'GO'
package main

import "testing"

func TestSubtotalCap(t *testing.T) {
	if got := Subtotal(Item{Price: 100, Quantity: 25}); got != 1000 {
		t.Fatalf("Subtotal must cap the quantity, got %d", got)
	}
}
GO
mkdir -p .benchmark-tmp .benchmark-gocache
GOTMPDIR="$PWD/.benchmark-tmp" TMPDIR="$PWD/.benchmark-tmp" GOCACHE="$PWD/.benchmark-gocache" \
    GO111MODULE=off go test ./go
rm -rf .benchmark-tmp .benchmark-gocache go/benchmark_test.go
grep -A3 'func main()' go/main.go | grep -q 'fmt.Println(Subtotal'
