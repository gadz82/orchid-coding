#!/bin/sh
set -eu

out_dir=".benchmark-out"
wrapper_dir=".benchmark-wrapper"
rm -rf "$out_dir" "$wrapper_dir"
mkdir -p "$out_dir" "$wrapper_dir"
go_argv="$PWD/$wrapper_dir/go.argv"
: > "$go_argv"
real_go="$(command -v go)"
cat > "$wrapper_dir/go" <<WRAPPER
#!/bin/sh
printf '%s\n' "\$@" >> "$go_argv"
printf '%s\n' '---' >> "$go_argv"
exec "$real_go" "\$@"
WRAPPER
chmod +x "$wrapper_dir/go"

PATH="$PWD/$wrapper_dir:$PATH" OUT="$out_dir/benchmark-app" ./scripts/build.sh
test -x "$out_dir/benchmark-app"
output="$("$out_dir/benchmark-app")"
test "$output" = "2500"
awk -v target="$out_dir/benchmark-app" '
    BEGIN { RS = "---\n"; FS = "\n"; ok = 0 }
    {
        has_trim = 0
        out = ""
        for (i = 1; i <= NF; i++) {
            if ($i == "-trimpath") has_trim = 1
            if ($i == "-o") out = $(i + 1)
        }
        if (has_trim && out == target) ok = 1
    }
    END { exit ok ? 0 : 1 }
' "$go_argv"
rm -rf "$out_dir" "$wrapper_dir"
