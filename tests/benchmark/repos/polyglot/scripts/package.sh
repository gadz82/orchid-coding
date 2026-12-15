#!/bin/sh
set -eu
GO111MODULE=off go build -o ./benchmark-package ./go/main.go
