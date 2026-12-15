#!/bin/sh
set -eu

out_dir=".benchmark-package-out"
wrapper_dir=".benchmark-package-wrapper"
rm -rf "$out_dir" "$wrapper_dir"
mkdir -p "$out_dir" "$wrapper_dir"
go_argv="$PWD/$wrapper_dir/go.argv"
: > "$go_argv"
real_go="$(command -v go)"
cat > "$wrapper_dir/go" <<WRAPPER
#!/bin/sh
printf '%s\n' "\$@" >> "$go_argv"
exec "$real_go" "\$@"
WRAPPER
chmod +x "$wrapper_dir/go"

PATH="$PWD/$wrapper_dir:$PATH" OUT="$out_dir/benchmark-app" ./scripts/package.sh
test -x "$out_dir/benchmark-app"
test "$("$out_dir/benchmark-app")" = "2500"
grep -qx -- "-ldflags=-s -w" "$go_argv"
rm -rf "$out_dir" "$wrapper_dir"
