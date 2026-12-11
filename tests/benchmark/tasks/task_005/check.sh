#!/bin/sh
set -eu

grep -q -e '-trimpath' scripts/build.sh
./scripts/build.sh
test -x ./benchmark-app
output="$(./benchmark-app)"
test "$output" = "2500"
