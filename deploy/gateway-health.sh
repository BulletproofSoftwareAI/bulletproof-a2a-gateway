#!/bin/bash
# Health watchdog for a host-run bulletproof-a2a-gateway.
#
# launchd KeepAlive and systemd Restart= only restart a process that has
# EXITED. A uvicorn that is hung, or answering 500, has not. Run this every
# minute (deploy/launchd/*.health.plist or deploy/systemd/*-health.timer): it
# probes /health and restarts the service on anything but HTTP 200.
#
# Deliberately not fail-closed: a failed probe restarts the service and nothing
# more. A watchdog that escalates on a transient blip is worse than the blip.
#
# Configuration (all optional):
#   A2A_GATEWAY_HEALTH_URL  Default: http://127.0.0.1:${A2A_GATEWAY_PORT:-8100}/health
#   A2A_GATEWAY_LABEL       launchd label. Default: com.example.a2a-gateway
#   A2A_GATEWAY_UNIT        systemd --user unit. Default: a2a-gateway.service
#   A2A_GATEWAY_HEALTH_LOG  Default: ${TMPDIR:-/tmp}/a2a-gateway-health.log
#   A2A_GATEWAY_RESTART_CMD Path to an executable (no arguments) that restarts
#                           the service. When set it replaces the built-in
#                           launchd/systemd restart, e.g. for another service
#                           manager or a test stub.

set -uo pipefail

URL="${A2A_GATEWAY_HEALTH_URL:-http://127.0.0.1:${A2A_GATEWAY_PORT:-8100}/health}"
LABEL="${A2A_GATEWAY_LABEL:-com.example.a2a-gateway}"
UNIT="${A2A_GATEWAY_UNIT:-a2a-gateway.service}"
LOG="${A2A_GATEWAY_HEALTH_LOG:-${TMPDIR:-/tmp}/a2a-gateway-health.log}"

ts() { date -u +"%Y-%m-%dT%H:%M:%SZ"; }

# curl prints 000 itself when no HTTP response arrives.
code="$(curl -s -m 5 -o /dev/null -w '%{http_code}' "$URL" 2>/dev/null)" || true
code="${code:-000}"

# Quiet on success: this runs every minute and must not fill the disk.
[ "$code" = "200" ] && exit 0

RESTART_CMD="${A2A_GATEWAY_RESTART_CMD:-}"

if [ -n "$RESTART_CMD" ]; then
    echo "$(ts) UNHEALTHY: GET $URL returned $code — running $RESTART_CMD" >>"$LOG"
    "$RESTART_CMD" >>"$LOG" 2>&1
    rc=$?
elif command -v launchctl >/dev/null 2>&1; then
    echo "$(ts) UNHEALTHY: GET $URL returned $code — kickstarting $LABEL" >>"$LOG"
    launchctl kickstart -k "gui/$(id -u)/$LABEL" >>"$LOG" 2>&1
    rc=$?
elif command -v systemctl >/dev/null 2>&1; then
    echo "$(ts) UNHEALTHY: GET $URL returned $code — restarting $UNIT" >>"$LOG"
    systemctl --user restart "$UNIT" >>"$LOG" 2>&1
    rc=$?
else
    echo "$(ts) UNHEALTHY: GET $URL returned $code — no launchctl/systemctl to restart with" >>"$LOG"
    exit 1
fi
# Capture the status above, before $(ts) runs: a command substitution resets $?.
echo "$(ts) restart exit=$rc" >>"$LOG"
exit "$rc"
