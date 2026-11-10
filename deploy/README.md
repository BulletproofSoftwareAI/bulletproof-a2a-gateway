# Running the gateway as a host service

The Docker image serves discovery out of the box, but it cannot invoke an agent whose CLI,
plugins and credentials live on the host (see [`docs/INSTALL.md`](../docs/INSTALL.md),
"Runtime caveat"). For that case, run the gateway directly on the host under the service
manager. This directory has everything needed for macOS (launchd) and Linux (systemd).

| File | Purpose |
|------|---------|
| [`run-gateway.sh`](run-gateway.sh) | Launcher: loads a mode-600 env file, fixes `PATH` for your agent CLI, checks config, binds loopback, execs uvicorn. |
| [`gateway-health.sh`](gateway-health.sh) | Watchdog: probes `/health`; restarts the service on anything but HTTP 200. |
| [`launchd/com.example.a2a-gateway.plist`](launchd/com.example.a2a-gateway.plist) | macOS agent for the gateway. |
| [`launchd/com.example.a2a-gateway-health.plist`](launchd/com.example.a2a-gateway-health.plist) | macOS agent running the watchdog every 60 s. |
| [`systemd/a2a-gateway.service`](systemd/a2a-gateway.service) | Linux `systemd --user` unit. |
| [`systemd/a2a-gateway-health.service`](systemd/a2a-gateway-health.service), [`.timer`](systemd/a2a-gateway-health.timer) | Linux watchdog, every 60 s. |

## 1. Install

```bash
git clone https://github.com/BulletproofSoftwareAI/bulletproof-a2a-gateway.git
cd bulletproof-a2a-gateway
git tag -l 'v*'                          # release tags that exist
git checkout v<version>                  # pin one of them; see "Updating" below
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env && chmod 600 .env   # set API_KEYS, A2A_INVOKER_TEMPLATE, ...
```

Release tags (`vMAJOR.MINOR.PATCH`) are created when a version is released, so pin the release
tag of the version you want. If `git tag -l 'v*'` lists none yet, skip the `git checkout` and
stay on the default branch; `/health` reports the version you are running.

`run-gateway.sh` refuses to start if the env file is readable by anyone but you, if
`API_KEYS` is empty, or if the `subprocess` executor's CLI is not on `PATH`. Each refusal exits
78 with a one-line reason in the service log. If you keep keys in a secrets manager instead,
leave the env file out and have your service manager (or a wrapper of your own) export
`API_KEYS` / `ELEVATED_API_KEYS` before calling `run-gateway.sh`.

## 2. Launcher settings

All optional; set them in the plist `EnvironmentVariables` or the unit's `Environment=`.

| Variable | Default | Purpose |
|----------|---------|---------|
| `A2A_GATEWAY_DIR` | parent of `deploy/` | Checkout or release directory to run. |
| `A2A_GATEWAY_PYTHON` | `$A2A_GATEWAY_DIR/.venv/bin/python` | Interpreter with the requirements installed. |
| `A2A_GATEWAY_HOST` | `127.0.0.1` | Bind address. Keep it loopback unless TLS terminates in front. |
| `A2A_GATEWAY_PORT` | `$PORT`, else `8100` | Listen port. |
| `A2A_GATEWAY_ENV_FILE` | `$A2A_GATEWAY_DIR/.env` | Mode-600 `KEY=value` file loaded before start. Agents never receive the keys in it, and while it sits in `A2A_GATEWAY_DIR` they start in `$HOME` (or `A2A_INVOKER_CWD`), not beside it. Prefer a path outside the checkout. |
| `A2A_GATEWAY_EXTRA_PATH` | `$HOME/.local/bin` | Prepended to `PATH` so the invoker finds your agent CLI. |

Watchdog settings:

| Variable | Default | Purpose |
|----------|---------|---------|
| `A2A_GATEWAY_HEALTH_URL` | `http://127.0.0.1:$A2A_GATEWAY_PORT/health` | URL probed. |
| `A2A_GATEWAY_LABEL` | `com.example.a2a-gateway` | launchd label to kickstart. |
| `A2A_GATEWAY_UNIT` | `a2a-gateway.service` | systemd user unit to restart. |
| `A2A_GATEWAY_HEALTH_LOG` | `$TMPDIR/a2a-gateway-health.log` | Where restarts are logged. Silent on success. |
| `A2A_GATEWAY_RESTART_CMD` | unset | Executable (no arguments) run instead of the launchd/systemd restart. The log records its real exit status, and the watchdog exits with it. |

The gateway's own settings (`API_KEYS`, `A2A_REGISTRY_PATH`, `A2A_INVOKER_TEMPLATE`, …) are
documented in the top-level [README](../README.md#configuration) and
[`.env.example`](../.env.example).

## 3. Start

macOS:

```bash
sed "s#/path/to/bulletproof-a2a-gateway#$PWD#g" deploy/launchd/com.example.a2a-gateway.plist \
  > ~/Library/LaunchAgents/com.example.a2a-gateway.plist
sed "s#/path/to/bulletproof-a2a-gateway#$PWD#g" deploy/launchd/com.example.a2a-gateway-health.plist \
  > ~/Library/LaunchAgents/com.example.a2a-gateway-health.plist
launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/com.example.a2a-gateway.plist
launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/com.example.a2a-gateway-health.plist
curl -s http://127.0.0.1:8100/health
```

Linux:

```bash
mkdir -p ~/.config/systemd/user
for f in deploy/systemd/*; do
  sed "s#/path/to/bulletproof-a2a-gateway#$PWD#g" "$f" > ~/.config/systemd/user/"$(basename "$f")"
done
systemctl --user daemon-reload
systemctl --user enable --now a2a-gateway.service a2a-gateway-health.timer
curl -s http://127.0.0.1:8100/health
```

## 4. Updating

Releases are tagged `vMAJOR.MINOR.PATCH`; [`CHANGELOG.md`](../CHANGELOG.md) lists every
change and any config migration. `/health` reports the running version.

```bash
git fetch --tags
git checkout v<new-version>          # read the CHANGELOG "Config migration" notes first
.venv/bin/pip install -r requirements.txt
launchctl kickstart -k "gui/$(id -u)/com.example.a2a-gateway"   # macOS
systemctl --user restart a2a-gateway                             # Linux
curl -s http://127.0.0.1:8100/health                             # shows the new version
```

Keep your own registry outside the checkout (point `A2A_REGISTRY_PATH` at it) so an update
never touches it.
