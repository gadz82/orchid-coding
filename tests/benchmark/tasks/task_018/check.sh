#!/bin/sh
set -eu

cat > go/benchmark_discount_rule_test.go <<'GO'
package main

import "testing"

func TestDiscountRule(t *testing.T) {
	rule := DiscountRule{Percent: 10}
	if rule.Percent != 10 {
		t.Fatalf("expected 10, got %d", rule.Percent)
	}
	rate := RateCard{Base: 100, PerUnit: 5}
	if rate.Base != 100 {
		t.Fatalf("rate card changed")
	}
}
GO
mkdir -p .benchmark-tmp .benchmark-gocache
GOTMPDIR="$PWD/.benchmark-tmp" TMPDIR="$PWD/.benchmark-tmp" GOCACHE="$PWD/.benchmark-gocache" \
    GO111MODULE=off go test ./go
rm -rf .benchmark-tmp .benchmark-gocache go/benchmark_discount_rule_test.go
