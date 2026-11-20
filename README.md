# bulletproof-a2a-gateway

**An agent-to-agent gateway: authenticated, rate-limited, audited invocation between agents.**

![bulletproof-a2a-gateway — overview](docs/media/infographic.png)

> 📚 **Docs:** [`docs/`](docs/) (overview, install, how-to-use, administrator, SBOM, security scan).
> 🎬 **Media:** slide deck, explainer video, and briefing doc in [`media/`](media/).

`bulletproof-a2a-gateway` is a FastAPI service that lets agents (and external
callers) invoke other agents' capabilities safely. It authenticates callers,
enforces per-caller rate limits, audits every invocation, and bridges to MCP so
an agent's capabilities can be exposed and called over a uniform API.

**It is agent-runtime agnostic.** You register your own agents in a YAML
registry and tell the gateway how to run them with a command template. Nothing
about a particular CLI or agent framework is baked in.

## What it does

- **Capability registry** — you declare your agents in
  [`registry/capabilities.yaml`](registry/capabilities.yaml). Agents not listed
  are not reachable.
- **Authenticated invocation** — callers present an `X-API-Key`; write-capable
  agents can be gated further behind `ELEVATED_API_KEYS`, so elevated trust
  comes from the key itself and not from anything the caller can assert.
- **Rate limiting** — per-caller requests/minute, set by `RATE_LIMIT_RPM`.
- **Audit** — every invocation POSTs a JSON event to a sink of your choosing.
- **MCP bridge** — every registered agent is also exposed as an MCP tool.

## Run it

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env          # set API_KEYS, then A2A_INVOKER_TEMPLATE
python -m src                 # loads ./.env, listens on $HOST:$PORT (0.0.0.0:8100)
```

`python -m src` reads `./.env` if it exists; variables already set in your
environment take precedence over the file. Running `uvicorn src.main:app`
directly does not load `.env` — export the variables yourself or pass
`--env-file .env`.

Try it without wiring up a real agent runtime first — the `echo` executor
returns the prompt instead of running anything:

```bash
API_KEYS=dev-key A2A_INVOKER_EXECUTOR=echo python -m src

curl -s http://localhost:8100/health
curl -s http://localhost:8100/api/v1/agents -H 'X-API-Key: dev-key'
```

Or via Docker (`Dockerfile` included; exposes 8100). The image contains only the
gateway: discovery works out of the box, but invoking an agent needs that agent's CLI
inside the container — see the runtime caveat in
[`docs/INSTALL.md`](docs/INSTALL.md#2-docker).

To run it on a host that already has your agent runtime (for example the `claude` CLI),
use the launchd / systemd service files and health watchdog in [`deploy/`](deploy/).

## Registering your agents

Edit [`registry/capabilities.yaml`](registry/capabilities.yaml) — it ships with
three example entries to replace:

```yaml
agents:
  - agent_id: my-reviewer
    description: Reviews a diff and reports defects.
    externally_callable: true
    trust_level: standard        # standard | elevated
    capabilities: [code_review]  # required — task types callers filter on
    allowed_tools: [Read, Grep]
    max_tokens: 16384
```

Then tell the gateway how to run one. `A2A_INVOKER_TEMPLATE` is a command line
with `{agent_id}`, `{prompt}`, and `{context}` placeholders:

```bash
A2A_INVOKER_TEMPLATE='my-agent-cli --name {agent_id} --prompt {prompt}'
```

The template is split into arguments *before* placeholders are substituted and
is executed without a shell, so a prompt can never inject extra arguments. Omit
`{prompt}` and it is written to the command's stdin instead.

[`examples/`](examples/) has worked invoker configurations and instructions for
registering a custom executor in Python.
[`registry/capabilities.conductor.yaml`](registry/capabilities.conductor.yaml) is an
optional 36-agent registry for the Claude Code conductor plugin suite; select it
with `A2A_REGISTRY_PATH`.

## Configuration

Env-driven — see [`.env.example`](.env.example):

| Var | Default | Purpose |
|-----|---------|---------|
| `API_KEYS` | — | Comma-separated keys callers must present. **Required.** |
| `ELEVATED_API_KEYS` | — | Subset of `API_KEYS` authorised for `trust_level: elevated` agents. Empty means no key may invoke one. |
| `HOST` | `0.0.0.0` | Bind address (`python -m src`) |
| `PORT` | `8100` | Listen port (`python -m src`) |
| `RATE_LIMIT_RPM` | `60` | Per-caller requests/minute |
| `A2A_REGISTRY_PATH` | `registry/capabilities.yaml` | Which registry to load |
| `A2A_INVOKER_EXECUTOR` | `subprocess` | `subprocess` or `echo` |
| `A2A_INVOKER_TEMPLATE` | — | Command that runs an agent. Required for `subprocess`. |
| `A2A_INVOKER_TIMEOUT_S` | `300` | Seconds before a `subprocess` invocation is killed (custom executors are not timed) |
| `A2A_INVOKER_CWD` | *(unset)* | Working directory for the agent process (see `.env.example`) |
| `A2A_AUDIT_EVENT_ROUTER_URL` | `http://localhost:8085/events` | Where audit events are POSTed |
| `A2A_AUDIT_EVENT_ROUTER_TOKEN` | *(empty)* | Bearer token for the audit sink; required by bulletproof-event-router |
| `A2A_AUDIT_TIMEOUT_S` | `1.5` | Audit sink timeout |

Audit emission is best-effort: an unreachable sink logs a warning and never
blocks an invocation. Any endpoint accepting a JSON body works —
[`bulletproof-event-router`](https://github.com/BulletproofSoftwareAI/bulletproof-event-router)
is one such sink.

## Tests

```bash
pip install -r requirements-dev.txt
pytest -q
```

The suite covers authentication, trust levels, rate limiting, registry loading,
the invoker's template rendering and executors, and the MCP bridge. It needs no
agent runtime and no network.

## Versions and updates

The version lives in one place, `src/__init__.py`; `/health`, the agent card and the
MCP `serverInfo` report it.
[`CHANGELOG.md`](CHANGELOG.md) lists every release and any configuration you must
change when upgrading (1.2.0, for example, makes `capabilities` required on every
registry entry). Update steps for a host install are in
[`deploy/README.md`](deploy/README.md#4-updating).

## Place in the Bulletproof suite

[bulletproofsoftware](https://github.com/BulletproofSoftwareAI/bulletproofsoftware) installs
the whole Bulletproof toolset as one Docker Compose stack, and this gateway is one of its
services. That suite's release one is in progress and not published yet.

- The suite's `components.lock` pins this repo at tag `v1.2.15`, commit
  `d61014a6d4f68fe5256da330be51f950ff72dd60`, for its `python-services` image.
- The suite builds it with its own `build/components/a2a-gateway.sh`, which installs the
  stack's own agent registry in place of [`registry/capabilities.yaml`](registry/capabilities.yaml).
- In the suite's `compose.yaml` (its `main`, `2ce8910`) the gateway runs in its own container,
  `bulletproofsoftware-a2a-gateway`, and sends its audit events to the stack's
  event-router. Callers reach it through the stack's front door, under `/api/a2a-gateway/`,
  with an `X-API-Key`.
- `main` is one commit ahead of that pin: `75ad8b1` raises `opentelemetry-api` from 1.45.1
  to 1.45.2 in `requirements.txt` and `requirements-dev.txt`. The pinned commit still locks
  1.45.1.

## Security

See [SECURITY.md](SECURITY.md) for the threat model, the trust-level design, and
how to report a vulnerability.

## License

Apache-2.0 © 2026 bulletproofsoftware-ai. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
