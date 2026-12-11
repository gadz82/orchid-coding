# Task 005 — configurable build output

Fixture: `polyglot` (`scripts/build.sh`).

## Goal

Make the build script write to `${OUT:-./benchmark-app}` and pass `-trimpath` to `go build`.
Leave `go/main.go` unchanged.

## Acceptance

`check.sh` requires `-trimpath` in the script, builds with the script's default worktree-local
`OUT`, and asserts the binary prints 2500 for the fixture's 25 units at 100 (the `Subtotal` cap
from task 004 is not applied in this task). The edit must stay inside `scripts/build.sh`.
