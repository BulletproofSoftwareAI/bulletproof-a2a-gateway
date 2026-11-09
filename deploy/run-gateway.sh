#!/bin/bash
# Host launcher for bulletproof-a2a-gateway, for launchd (macOS) or systemd (Linux).
#
# Why run on the host and not in Docker: the subprocess executor runs whatever
# A2A_INVOKER_TEMPLATE names (for example `claude -p --agent {agent_id}`). That
# binary, its plugins and its credentials live on the host, so a containerised
# gateway can serve discovery but cannot invoke a real agent. See
# docs/INSTALL.md "Runtime caveat".
#
# Configuration (all optional):
#   A2A_GATEWAY_DIR       Checkout or release directory. Default: the parent of
#                         this script's directory.
#   A2A_GATEWAY_PYTHON    Interpreter with the requirements installed.
#                         Default: $A2A_GATEWAY_DIR/.venv/bin/python
#   A2A_GATEWAY_HOST      Bind address. Default: 127.0.0.1 (loopback only).
#   A2A_GATEWAY_PORT      Listen port. Default: $PORT, else 8100.
#   A2A_GATEWAY_ENV_FILE  File of KEY=value lines (API_KEYS, ELEVATED_API_KEYS,
#                         A2A_* settings) loaded before start. Default:
#                         $A2A_GATEWAY_DIR/.env. Must be mode 600 or 400; a
#                         group- or world-readable file is refused. Skipped if
#                         it does not exist (then the variables must already be
#                         in the environment, e.g. from the service manager or a
#                         secrets tool).
#                         Agents never receive API_KEYS / ELEVATED_API_KEYS
#                         (GATEWAY_SECRET_ENV in src/invoker.py), and while
#                         this file sits in A2A_GATEWAY_DIR they are started
#                         in $HOME rather than next to it, unless
#                         A2A_INVOKER_CWD names a directory. Keeping the file
#                         outside the checkout is better still.
#   A2A_GATEWAY_EXTRA_PATH  Directories prepended to PATH so the invoker can
#                         find your agent CLI. Default: $HOME/.local/bin
#
# Exit 78 (EX_CONFIG) on a configuration error, so launchd/systemd logs show a
# config fault rather than a crash loop with no explanation.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
A2A_GATEWAY_DIR="${A2A_GATEWAY_DIR:-$(dirname "$SCRIPT_DIR")}"
A2A_GATEWAY_PYTHON="${A2A_GATEWAY_PYTHON:-$A2A_GATEWAY_DIR/.venv/bin/python}"
A2A_GATEWAY_HOST="${A2A_GATEWAY_HOST:-127.0.0.1}"
A2A_GATEWAY_ENV_FILE="${A2A_GATEWAY_ENV_FILE:-$A2A_GATEWAY_DIR/.env}"
A2A_GATEWAY_EXTRA_PATH="${A2A_GATEWAY_EXTRA_PATH:-$HOME/.local/bin}"

fail() { echo "FATAL: $*" >&2; exit 78; }

[ -d "$A2A_GATEWAY_DIR/src" ] || fail "A2A_GATEWAY_DIR=$A2A_GATEWAY_DIR has no src/ directory"

# Service managers start with a minimal PATH; without this the invoker reports
# "Invoker command '<cli>' not found in PATH", which looks like a gateway bug.
export PATH="$A2A_GATEWAY_EXTRA_PATH:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

if [ -f "$A2A_GATEWAY_ENV_FILE" ]; then
    # Refuse a key file anyone else can read. Never print its contents.
    # GNU form first: on GNU coreutils `stat -f` means --file-system and prints
    # a file-system report on stdout before failing, which would be captured
    # as the "mode". BSD `stat -c` fails with nothing on stdout.
    mode="$(stat -c '%a' "$A2A_GATEWAY_ENV_FILE" 2>/dev/null || stat -f '%Lp' "$A2A_GATEWAY_ENV_FILE")"
    case "$mode" in
        600|400) ;;
        *) fail "$A2A_GATEWAY_ENV_FILE has mode $mode; run: chmod 600 $A2A_GATEWAY_ENV_FILE" ;;
    esac
    set -a
    # shellcheck source=/dev/null
    . "$A2A_GATEWAY_ENV_FILE"
    set +a
fi

[ -x "$A2A_GATEWAY_PYTHON" ] || fail "no interpreter at $A2A_GATEWAY_PYTHON (create the venv: python3 -m venv .venv && .venv/bin/pip install -r requirements.txt)"
[ -n "${API_KEYS:-}" ] || fail "API_KEYS is not set (put it in $A2A_GATEWAY_ENV_FILE or the service environment)"

if [ "${A2A_INVOKER_EXECUTOR:-subprocess}" = "subprocess" ]; then
    [ -n "${A2A_INVOKER_TEMPLATE:-}" ] || fail "A2A_INVOKER_TEMPLATE is not set (required for the subprocess executor)"
    cli="${A2A_INVOKER_TEMPLATE%% *}"
    command -v "$cli" >/dev/null 2>&1 || fail "agent CLI '$cli' not found on PATH=$PATH (set A2A_GATEWAY_EXTRA_PATH)"
fi

A2A_GATEWAY_PORT="${A2A_GATEWAY_PORT:-${PORT:-8100}}"

# Tells the invoker where the key file is, so it can keep agents out of that
# directory. The invoker removes this variable from every agent environment.
export A2A_GATEWAY_ENV_FILE

cd "$A2A_GATEWAY_DIR"
exec "$A2A_GATEWAY_PYTHON" -m uvicorn src.main:app \
    --host "$A2A_GATEWAY_HOST" --port "$A2A_GATEWAY_PORT" \
    --log-level info --no-access-log
