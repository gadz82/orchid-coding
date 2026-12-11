#!/bin/sh
set -eu
GO111MODULE=off go build -o ./benchmark-app ./go/main.go
