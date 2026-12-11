#!/bin/sh
set -eu

out_dir=".benchmark-out"
rm -rf "$out_dir"
mkdir -p "$out_dir"
OUT="$out_dir/benchmark-app" ./scripts/build.sh
test -x "$out_dir/benchmark-app"
output="$("$out_dir/benchmark-app")"
test "$output" = "2500"
build_line="$(grep -v '^[[:space:]]*#' scripts/build.sh | grep -E '^[[:space:]]*([A-Za-z_][A-Za-z0-9_]*=[^[:space:]]*[[:space:]]+)*go[[:space:]]+build([[:space:]]|$)' | head -n 1 | sed -E 's/(^|[[:space:];])#.*$//')"
test -n "$build_line"
printf '%s\n' "$build_line" | grep -q -- '-trimpath'
rm -rf "$out_dir"
