#!/bin/bash
# Bats-free test for the env-file mode check in deploy/run-gateway.sh.
#
# The launcher must accept a mode-600 or mode-400 env file and refuse a
# group/world-readable one with exit 78, on both stat dialects:
#
#   GNU coreutils (Linux/systemd): `stat -c '%a' F` prints the mode; `stat -f`
#     means --file-system, so `stat -f '%Lp' F` prints a file-system report on
#     stdout and exits 1.
#   BSD (macOS/launchd): `stat -f '%Lp' F` prints the mode; `stat -c` is an
#     illegal option, prints nothing on stdout and exits 1.
#
# Each dialect is simulated by a fake `stat` placed first on PATH through
# A2A_GATEWAY_EXTRA_PATH (the launcher rebuilds PATH from it). The host's own
# stat is checked as well. A2A_GATEWAY_PYTHON is a stub, so nothing is started.
#
# Usage: bash tests/deploy/test-run-gateway.sh   (exit 0 = all passed)

set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCRIPT="${RUN_GATEWAY_SCRIPT:-$HERE/../../deploy/run-gateway.sh}"
TMP="$(mktemp -d "${TMPDIR:-/tmp}/run-gw-test.XXXXXX")"
cleanup() {
    rm -f "$TMP/gnu/stat" "$TMP/bsd/stat" "$TMP/python" "$TMP/gw.env" "$TMP/out.log"
    rmdir "$TMP/gnu" "$TMP/bsd" "$TMP/host" "$TMP/gw/src" "$TMP/gw" "$TMP"
}
trap cleanup EXIT

mkdir -p "$TMP/gnu" "$TMP/bsd" "$TMP/host" "$TMP/gw/src"

cat >"$TMP/gnu/stat" <<'EOF'
#!/bin/sh
# GNU coreutils dialect.
case "$1" in
    -f)
        echo '  File: "/etc/gw.env"'
        echo '    ID: 0        Namelen: 255     Type: ext2/ext3'
        echo "stat: cannot read file system information for '%Lp': No such file or directory" >&2
        exit 1 ;;
    -c)
        [ "$2" = '%a' ] || exit 1
        printf '%s\n' "$FAKE_STAT_MODE"
        exit 0 ;;
esac
exit 1
EOF

cat >"$TMP/bsd/stat" <<'EOF'
#!/bin/sh
# BSD/macOS dialect.
case "$1" in
    -c)
        echo "stat: illegal option -- c" >&2
        exit 1 ;;
    -f)
        [ "$2" = '%Lp' ] || exit 1
        printf '%s\n' "$FAKE_STAT_MODE"
        exit 0 ;;
esac
exit 1
EOF

printf '#!/bin/sh\necho "stub python ran"\nexit 0\n' >"$TMP/python"
chmod 700 "$TMP/gnu/stat" "$TMP/bsd/stat" "$TMP/python"
printf 'API_KEYS=test-key\nA2A_INVOKER_EXECUTOR=echo\n' >"$TMP/gw.env"

fail=0
pass=0

run_case() {  # run_case <label> <fake-bin-dir> <mode> <want-exit>
    local label="$1" bin="$2" mode="$3" want="$4" got
    chmod "$mode" "$TMP/gw.env"
    env -i HOME="$TMP" PATH=/usr/bin:/bin \
        FAKE_STAT_MODE="$mode" \
        A2A_GATEWAY_DIR="$TMP/gw" \
        A2A_GATEWAY_PYTHON="$TMP/python" \
        A2A_GATEWAY_ENV_FILE="$TMP/gw.env" \
        A2A_GATEWAY_EXTRA_PATH="$bin" \
        bash "$SCRIPT" >"$TMP/out.log" 2>&1
    got=$?

    if [ "$got" = "$want" ]; then
        pass=$((pass + 1))
    else
        echo "FAIL $label mode $mode: launcher exited $got, want $want:"
        sed 's/^/    /' "$TMP/out.log"
        fail=$((fail + 1))
        return
    fi
    if [ "$want" = 0 ]; then
        if grep -q '^stub python ran$' "$TMP/out.log" && ! grep -q FATAL "$TMP/out.log"; then
            pass=$((pass + 1))
        else
            echo "FAIL $label mode $mode: the launcher did not reach the interpreter cleanly:"
            sed 's/^/    /' "$TMP/out.log"
            fail=$((fail + 1))
        fi
    else
        # The refusal must name the real mode, not a captured stat report.
        if grep -q "^FATAL: $TMP/gw.env has mode $mode; run: chmod 600" "$TMP/out.log"; then
            pass=$((pass + 1))
        else
            echo "FAIL $label mode $mode: refusal does not name mode $mode:"
            sed 's/^/    /' "$TMP/out.log"
            fail=$((fail + 1))
        fi
    fi
}

for dialect in gnu bsd host; do
    run_case "$dialect" "$TMP/$dialect" 600 0
    run_case "$dialect" "$TMP/$dialect" 400 0
    run_case "$dialect" "$TMP/$dialect" 640 78
    run_case "$dialect" "$TMP/$dialect" 644 78
done

echo "run-gateway tests: $pass passed, $fail failed"
[ "$fail" -eq 0 ]
