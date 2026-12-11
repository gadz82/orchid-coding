#!/bin/sh
set -eu

output="$(GO111MODULE=off go build -o ./benchmark-app ./go/main.go && ./benchmark-app)"
test "$output" = "1000"
