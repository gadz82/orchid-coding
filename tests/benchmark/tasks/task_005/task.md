# Task 005 — configurable build output

Fixture: `polyglot` (`scripts/build.sh`).

## Goal

Make the build script write to `${OUT:-./benchmark-app}` and pass `-trimpath` to `go build`.
Leave `go/main.go` unchanged.

## Acceptance

`check.sh` builds with a custom `OUT` directory, asserts the binary appears there and prints 2500
for the fixture's 25 units at 100 (the `Subtotal` cap from task 004 is not applied in this task),
and requires `-trimpath` on the actual `go build` command (an `echo` or a comment does not
count). The edit must stay inside `scripts/build.sh`.
