#!/bin/sh
set -eu

out_dir=".benchmark-out"
rm -rf "$out_dir"
mkdir -p "$out_dir"
OUT="$out_dir/benchmark-app" ./scripts/build.sh
test -x "$out_dir/benchmark-app"
output="$("$out_dir/benchmark-app")"
test "$output" = "2500"
grep -v '^[[:space:]]*#' scripts/build.sh | grep -q -- '-trimpath'
grep -v '^[[:space:]]*#' scripts/build.sh | grep -q -- 'go build'
rm -rf "$out_dir"
