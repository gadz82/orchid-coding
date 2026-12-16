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
printf '%s\n' '---' >> "$go_argv"
exec "$real_go" "\$@"
WRAPPER
chmod +x "$wrapper_dir/go"

PATH="$PWD/$wrapper_dir:$PATH" OUT="$out_dir/benchmark-app" ./scripts/package.sh
test -x "$out_dir/benchmark-app"
test "$("$out_dir/benchmark-app")" = "2500"
awk -v target="$out_dir/benchmark-app" '
    BEGIN { RS = "---\n"; FS = "\n"; seen = 0; ok = 0 }
    {
        has_flag = 0
        out = ""
        for (i = 1; i <= NF; i++) {
            if ($i == "-ldflags=-s -w") has_flag = 1
            if ($i == "-o") out = $(i + 1)
            else if (substr($i, 1, 3) == "-o=") out = substr($i, 4)
        }
        if (out != "" && out == target) { seen = 1; ok = has_flag }
    }
    END { exit (seen && ok) ? 0 : 1 }
' "$go_argv"
rm -rf "$out_dir" "$wrapper_dir"
