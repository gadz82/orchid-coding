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
    BEGIN { RS = "---\n"; FS = "\n"; ok = 0; seen = 0 }
    function normalise(value) { sub(/^\.\//, "", value); return value }
    {
        has_trim = 0
        out = ""
        for (i = 1; i <= NF; i++) {
            arg = $i
            if (arg == "-trimpath" || arg == "-trimpath=true" || arg == "-trimpath=1") has_trim = 1
            if (arg == "-o") out = $(i + 1)
            else if (substr(arg, 1, 3) == "-o=") out = substr(arg, 4)
        }
        if (out != "" && normalise(out) == normalise(target)) {
            seen = 1
            ok = has_trim
        }
    }
    END { exit (seen && ok) ? 0 : 1 }
' "$go_argv"
rm -rf "$out_dir" "$wrapper_dir"
