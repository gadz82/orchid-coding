# Task 020 — configure the package build

Fixture: `polyglot` (`scripts/package.sh`).

## Goal

Make `scripts/package.sh` write to `${OUT:-./benchmark-package}` and pass `-ldflags="-s -w"` to
`go build`. Leave `go/main.go`, `go/shipping.go` and the other scripts unchanged.

## Acceptance

`check.sh` wraps `go`, runs the script with a custom `OUT`, asserts the binary appears there and
prints 2500, and asserts the actual `go build` invocation contains the exact `-ldflags=-s -w`
argument (an echo or comment does not count). The edit must stay inside `scripts/package.sh`.
