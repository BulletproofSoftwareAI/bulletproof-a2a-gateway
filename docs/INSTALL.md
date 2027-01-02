# Install & Run — bulletproof-a2a-gateway

## Prerequisites

- **Python 3.11+** (the Docker image uses `python:3.12-slim`; CI tests on 3.12).
- **pip.**
- **An agent runtime — whatever `A2A_INVOKER_TEMPLATE` points at.** The gateway itself has no
  CLI dependency; it renders a command template and runs it as a subprocess. See
  [`src/invoker.py`](../src/invoker.py) and [`examples/README.md`](../examples/README.md) for
  worked configurations, including an optional one for the Claude Code conductor agents.
- (Optional) **An HTTP audit sink** to receive audit events — see [ADMINISTRATOR.md](ADMINISTRATOR.md).

If you don't have an agent runtime wired up yet, use the `echo` executor (below) to verify the
install with zero dependencies.

## 1. Local (uvicorn)

```bash
git clone https://github.com/BulletproofSoftwareAI/bulletproof-a2a-gateway.git
cd bulletproof-a2a-gateway

python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
# Edit .env and set API_KEYS (see "Configuration" below). REQUIRED — the server
# returns HTTP 500 on any authenticated route if no keys are configured.

# Generate a key:
python3 -c "import secrets; print(secrets.token_urlsafe(32))"
```

Start the server. `python -m src` loads `./.env` (variables already set in your environment
win) and listens on `HOST`:`PORT` (default `0.0.0.0:8100`):

```bash
python -m src
```

Running uvicorn directly does not load `.env`; export it first:

```bash
set -a && . ./.env && set +a
uvicorn src.main:app --host "${HOST:-0.0.0.0}" --port "${PORT:-8100}"
```

### Dependencies

`requirements.in` declares the direct dependencies as compatible-release ranges (patch/minor
updates flow in on regeneration, a major bump stays an explicit decision). `requirements.txt`
is the hash-pinned lock compiled from it, and is what `pip install -r requirements.txt` and the
Dockerfile install; see [SBOM.md](SBOM.md) for the locked versions and how to regenerate.

```
fastapi>=0.115,<1.0
uvicorn[standard]>=0.30,<1.0
pydantic>=2.7,<3.0
httpx>=0.27,<1.0
pyyaml>=6.0,<7.0
cryptography>=50.0.2,<51.0
bulletproof-authz-broker @ https://github.com/BulletproofSoftwareAI/bulletproof-authz-broker/archive/5ef4282d9b118ed2c399ed0c71e6ff716aa9910b.tar.gz
```

## 2. Docker

The included [`Dockerfile`](../Dockerfile) builds on `python:3.12-slim`, runs as a **non-root
user** (`appuser`, uid 10001), exposes **8100**, and has a healthcheck that uses Python's
standard library (the image contains neither `curl` nor `pip`).

```bash
docker build -t a2a-gateway .

docker run --rm -p 8100:8100 \
  -e API_KEYS="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')" \
  -e A2A_INVOKER_EXECUTOR=echo \
  a2a-gateway
```

> **Runtime caveat.** The image does **not** contain any agent runtime. Discovery (`/health`,
> `/api/v1/agents`, `/.well-known/agent.json`, MCP `tools/list`) works out of the box with any
> executor. **Actual agent invocation** with the `subprocess` executor requires whatever
> `A2A_INVOKER_TEMPLATE` names to be reachable from inside the container (e.g. mounted in, or
> run the gateway on a host that has it). This is by design — the gateway is a front door, not
> a bundle of the agents. Use `A2A_INVOKER_EXECUTOR=echo` to verify the container works before
> wiring up a real runtime.

Verify the container runs as non-root:

```bash
docker run --rm --entrypoint sh a2a-gateway -c 'id -un'   # -> appuser
```

### Docker Compose

[`compose.yaml`](../compose.yaml) runs the published image with the settings in `.env`; the README has
the [commands](../README.md#with-docker-compose).

The `compose.yaml` inside a release tag names the image of the release before it, because an image
digest exists only after the release. Every release after 1.5.0 therefore attaches
`bulletproof-a2a-gateway-docker-compose.yml`: the same file, set to exactly that release's
image. To install one release, check out its tag and put that file in place of `compose.yaml`.
Set `v` to the release, newer than 1.5.0. On macOS, write `shasum -a 256` for `sha256sum`:

```bash
v=X.Y.Z
base=https://github.com/BulletproofSoftwareAI/bulletproof-a2a-gateway/releases/download/v$v
curl -fsSLO "$base/bulletproof-a2a-gateway-docker-compose.yml"
curl -fsSLO "$base/SHA256SUMS"
sha256sum -c --ignore-missing SHA256SUMS &&
  mv bulletproof-a2a-gateway-docker-compose.yml compose.yaml &&
  docker compose up -d --wait
```

#### Go back to the release before

The `compose.yaml` inside a release tag starts the release before it. To go back, take that file from the tag of the release
you are running now. From 1.5.1 back to 1.5.0:

```bash
curl -fsSLO https://raw.githubusercontent.com/BulletproofSoftwareAI/bulletproof-a2a-gateway/v1.5.1/compose.yaml &&
  docker compose up -d --wait
```

This replaces `compose.yaml`, so carry over your own changes to that file. `.env` stays. The `compose.yaml` of the 1.5.0 tag
starts 1.4.1, which ignores `RATE_LIMIT_KEY_RPM`.

## 3. Configuration — environment variables

All of these are documented in [`.env.example`](../.env.example):

| Var | Default | Purpose |
|-----|---------|---------|
| `HOST` | `0.0.0.0` | Bind address |
| `PORT` | `8100` | Listen port |
| `API_KEYS` | — | Comma-separated keys callers must present in `X-API-Key`. **Required.** |
| `ELEVATED_API_KEYS` | — | Subset of `API_KEYS` authorised for `trust_level: elevated` agents. Empty means no key may invoke one. |
| `RATE_LIMIT_RPM` | `60` | Per-caller requests/minute. In-process, so it applies per worker. |
| `RATE_LIMIT_KEY_RPM` | 5 x `RATE_LIMIT_RPM` (300) | Requests/minute per API key, whatever `caller_id` it names. Raise it when many callers share one key. |
| `A2A_REGISTRY_PATH` | `registry/capabilities.yaml` | Which capabilities registry to load. |
| `A2A_INVOKER_EXECUTOR` | `subprocess` | `subprocess` (runs a real command) or `echo` (returns the prompt, no execution — for smoke tests). |
| `A2A_INVOKER_TEMPLATE` | — | Command line with `{agent_id}`, `{prompt}`, `{context}` placeholders. Required when `A2A_INVOKER_EXECUTOR=subprocess`. |
| `A2A_INVOKER_TIMEOUT_S` | `300` | Seconds before a `subprocess` invocation is killed (custom executors are not timed). |
| `A2A_INVOKER_CWD` | *(unset)* | Working directory for the agent process. Unset: the gateway's directory, unless that directory holds the gateway's env file, in which case `$HOME`. |
| `A2A_AUDIT_EVENT_ROUTER_URL` | `http://localhost:8085/events` | Where audit events are POSTed. Any HTTP endpoint accepting a JSON body works. |
| `A2A_AUDIT_EVENT_ROUTER_TOKEN` | *(empty)* | Sent to the sink as `Authorization: Bearer`. Required by bulletproof-event-router, which rejects unauthenticated events (401). |
| `A2A_AUDIT_TIMEOUT_S` | `1.5` | Seconds to wait for the audit sink before giving up. |

The optional `AAB_*` settings turn on authorization through bulletproof-authz-broker and page
reads; see [ADMINISTRATOR.md](ADMINISTRATOR.md#configuration-environment-variables).

Audit emission is best-effort: an unreachable sink logs a warning and never blocks an
invocation. [`bulletproof-event-router`](https://github.com/BulletproofSoftwareAI/bulletproof-event-router)
is one optional sink that understands these events — the gateway works with any HTTP endpoint
that accepts a JSON body.

## 4. Smoke test

With the server running (local example uses port 8100; add your key):

```bash
# Health — no auth
curl -s http://localhost:8100/health

# Public A2A agent card — no auth
curl -s http://localhost:8100/.well-known/agent.json

# Discover agents — requires X-API-Key
curl -s http://localhost:8100/api/v1/agents -H "X-API-Key: <your-key>"
```

You should see `agent_count: 3` in `/health` and 3 entries from `/api/v1/agents` — the example
registry shipped in `registry/capabilities.yaml`.

The fastest way to verify a fresh install end to end, with no agent runtime at all, is the
`echo` executor:

```bash
API_KEYS=dev-key A2A_INVOKER_EXECUTOR=echo python -m src

curl -s -X POST http://localhost:8100/api/v1/agents/example-reviewer/invoke \
  -H "X-API-Key: dev-key" -H "Content-Type: application/json" \
  -d '{"prompt": "hello", "caller_id": "smoke-test"}'
```

Poll the returned `job_id` (see [HOW-TO-USE.md](HOW-TO-USE.md)) and you should see the `echo`
executor's output: a first line `[echo executor] agent=example-reviewer`, then the prompt it
was given.

See [HOW-TO-USE.md](HOW-TO-USE.md) for invocation, polling, and the MCP bridge.

## 5. Run the tests

```bash
pip install -r requirements-dev.txt
pytest -q
```

The suite covers authentication, trust levels, rate limiting, registry loading, the
invoker's template rendering and executors, and the MCP bridge. It needs no agent runtime and
no network.

## License

Apache-2.0 © 2026 bulletproofsoftware-ai. See [LICENSE](../LICENSE) and [NOTICE](../NOTICE).
