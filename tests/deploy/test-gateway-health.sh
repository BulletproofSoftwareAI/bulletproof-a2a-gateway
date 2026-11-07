#!/bin/bash
# Bats-free test for deploy/gateway-health.sh.
#
# The restart command is injected through A2A_GATEWAY_RESTART_CMD, so the
# built-in service-manager branches are never reached and no real service is
# touched. The probe targets 127.0.0.1:1, where nothing listens, so every run
# takes the unhealthy path.
#
# Usage: bash tests/deploy/test-gateway-health.sh   (exit 0 = all passed)

set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCRIPT="${GATEWAY_HEALTH_SCRIPT:-$HERE/../../deploy/gateway-health.sh}"
TMP="$(mktemp -d "${TMPDIR:-/tmp}/gw-health-test.XXXXXX")"
trap 'rm -f "$TMP"/*; rmdir "$TMP"' EXIT

fail=0
pass=0

make_stub() {  # make_stub <path> <exit-code>
    printf '#!/bin/sh\necho "stub restart ran"\nexit %s\n' "$2" >"$1"
    chmod 700 "$1"
}

run_case() {  # run_case <stub-exit-code>
    local want="$1" log="$TMP/health-$1.log" stub="$TMP/restart-$1" got
    make_stub "$stub" "$want"
    A2A_GATEWAY_HEALTH_URL="http://127.0.0.1:1/health" \
        A2A_GATEWAY_HEALTH_LOG="$log" \
        A2A_GATEWAY_RESTART_CMD="$stub" \
        bash "$SCRIPT"
    got=$?

    if [ "$got" = "$want" ]; then
        pass=$((pass + 1))
    else
        echo "FAIL stub exit $want: script exited $got, want $want"
        fail=$((fail + 1))
    fi
    if grep -q "restart exit=$want\$" "$log"; then
        pass=$((pass + 1))
    else
        echo "FAIL stub exit $want: log lacks 'restart exit=$want':"
        sed 's/^/    /' "$log"
        fail=$((fail + 1))
    fi
    if grep -q "returned 000 — running $stub" "$log" && grep -q "stub restart ran" "$log"; then
        pass=$((pass + 1))
    else
        echo "FAIL stub exit $want: log does not show the injected restart running:"
        sed 's/^/    /' "$log"
        fail=$((fail + 1))
    fi
}

run_case 3
run_case 0

echo "gateway-health tests: $pass passed, $fail failed"
[ "$fail" -eq 0 ]
