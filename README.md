# bulletproof-a2a-gateway

**An agent-to-agent gateway: authenticated, rate-limited, audited invocation between agents.**

![bulletproof-a2a-gateway — overview](docs/media/infographic.png)

> 📚 **Docs:** [`docs/`](docs/) (overview, install, how-to-use, administrator, SBOM, security scan).
> 🎬 **Media:** slide deck, briefing doc and explainer video in [`media/`](media/). The picture above, the deck and the briefing describe 1.4.1; the video is still the one for 1.2.15.

`bulletproof-a2a-gateway` is a FastAPI service that lets agents (and external
callers) invoke other agents' capabilities safely. It authenticates callers,
limits requests per `caller_id`, audits each invocation it starts, and bridges to MCP so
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
- **Authorization** — with `AAB_URL` set, every invoke needs a signed allow from
  [bulletproof-authz-broker](https://github.com/BulletproofSoftwareAI/bulletproof-authz-broker)
  and is refused when the broker does not answer. In the broker's observe mode it only records what its policy would refuse
  ([details](docs/ADMINISTRATOR.md#authorization-aab)). Off without it.
- **Rate limiting** — requests/minute per API key (`RATE_LIMIT_KEY_RPM`) and per `caller_id`, which the caller chooses (`RATE_LIMIT_RPM`).
- **Audit** — each invocation it starts POSTs a JSON event to a sink of your choosing. Refused calls and page reads send none.
- **MCP bridge** — every registered agent is also exposed as an MCP tool, unless it is marked `externally_callable: false`.
- **Page reads** — `POST /api/v1/web/read` reads a web page for an agent through
  the authz broker's web adapter: the broker must grant the read, and the page
  comes back only inside the converter's untrusted-content envelope, with
  nothing from the page outside it
  ([details](docs/ADMINISTRATOR.md#page-reads-post-apiv1webread)). Host grants
  bite only in the broker's **enforce** mode: for an agent class in **observe**
  mode (where the broker's starter policy and `aab enroll` put every agent) the
  broker allows a read of any host and records what it would have decided
  (identity, freeze and chain failures still deny, and the gateway's own URL,
  address and envelope checks still apply).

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

### With Docker Compose

```bash
cp .env.example .env
sed -i.bak -e "s/^API_KEYS=.*/API_KEYS=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')/" \
           -e "s/^A2A_INVOKER_EXECUTOR=.*/A2A_INVOKER_EXECUTOR=echo/" .env && rm .env.bak
docker compose up -d --wait   # pulls the published image (pinned by digest in compose.yaml)
KEY=$(sed -n 's/^API_KEYS=//p' .env)

curl -s http://127.0.0.1:8100/health
curl -s http://127.0.0.1:8100/api/v1/agents -H "X-API-Key: $KEY"
JOB=$(curl -s -X POST http://127.0.0.1:8100/api/v1/agents/example-reviewer/invoke \
  -H "X-API-Key: $KEY" -H 'Content-Type: application/json' \
  -d '{"prompt":"hello","caller_id":"readme"}' | python3 -c 'import json,sys; print(json.load(sys.stdin)["job_id"])')
curl -s http://127.0.0.1:8100/api/v1/jobs/$JOB -H "X-API-Key: $KEY"   # echo returns the prompt
```

[`compose.yaml`](compose.yaml) pulls the release image (pinned by digest), reads `.env`, mounts
`./registry` read-only (edit the registry, then `docker compose restart`) and publishes
`127.0.0.1:8100` (`A2A_GATEWAY_PORT` in `.env` moves it). `docker compose down` stops it.

**The image contains the gateway only, no agent runtime.** Discovery, the `echo` executor and
MCP `tools/list` work as shipped. Real invocation with the `subprocess` executor needs the CLI
that `A2A_INVOKER_TEMPLATE` names to exist inside the container (build your own image on top of
this one, or mount it in); otherwise run the gateway on a host that has the runtime (below).
See the runtime caveat in [`docs/INSTALL.md`](docs/INSTALL.md#2-docker). The audit sink default
(`http://localhost:8085/events`) points at the container itself; to reach an event router on the
host, set `A2A_AUDIT_EVENT_ROUTER_URL=http://host.docker.internal:8085/events`. Audit is
best-effort, so an unreachable sink only logs a warning.

Ports follow the suite's shared table:
[bulletproof-marketplace/PORTS.md](https://github.com/BulletproofSoftwareAI/bulletproof-marketplace/blob/main/PORTS.md)
(a2a-gateway owns 8100).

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
| `RATE_LIMIT_KEY_RPM` | 5 x `RATE_LIMIT_RPM` (300) | Requests/minute per API key, whatever `caller_id` it names. Raise it when many callers share one key. |
| `A2A_REGISTRY_PATH` | `registry/capabilities.yaml` | Which registry to load |
| `A2A_INVOKER_EXECUTOR` | `subprocess` | `subprocess` or `echo` |
| `A2A_INVOKER_TEMPLATE` | — | Command that runs an agent. Required for `subprocess`. |
| `A2A_INVOKER_TIMEOUT_S` | `300` | Seconds before a `subprocess` invocation is killed (custom executors are not timed) |
| `A2A_INVOKER_CWD` | *(unset)* | Working directory for the agent process (see `.env.example`) |
| `A2A_AUDIT_EVENT_ROUTER_URL` | `http://localhost:8085/events` | Where audit events are POSTed |
| `A2A_AUDIT_EVENT_ROUTER_TOKEN` | *(empty)* | Bearer token for the audit sink; required by bulletproof-event-router |
| `A2A_AUDIT_TIMEOUT_S` | `1.5` | Audit sink timeout |
| `AAB_URL` | *(unset)* | bulletproof-authz-broker base URL; set, every invoke is authorized by the broker ([authorization](docs/ADMINISTRATOR.md#authorization-aab)) |
| `AAB_NODE_ID` | *(unset)* | The broker's node id (`did:key`), whose signature the gateway trusts. Needed with `AAB_URL`. |
| `AAB_PEP_TOKEN` | *(unset)* | The gateway's token for the broker (role `pep`). Needed with `AAB_URL`. |
| `AAB_REQUIRED` | *(unset)* | `1` refuses every invoke while `AAB_URL` is unset |
| `AAB_WEB_CONVERTER_URL` | *(unset)* | markdown-for-agents base URL for `POST /api/v1/web/read`; unset, the route answers 503 ([page reads](docs/ADMINISTRATOR.md#page-reads-post-apiv1webread)) |
| `AAB_WEB_ALLOWED_PORTS` | `80,443` | Ports a page URL may use |
| `AAB_WEB_MAX_BYTES` | `5000000` | Largest converter answer accepted |
| `AAB_WEB_TIMEOUT_S` | `30` | Converter timeout (seconds) |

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

[bulletproofsoftware](https://github.com/BulletproofSoftwareAI/bulletproofsoftware) runs
the Bulletproof tools as one Docker Compose stack.
[Bulletproof suite v1.1.0](https://github.com/BulletproofSoftwareAI/bulletproofsoftware/releases/tag/v1.1.0)
records:

- **Pinned release.** `components.lock` pins this repo at tag `v1.4.1`, commit
  `58fa32d2333ae75027e5acd10fe280e4863b378b`, for the `python-services` image.
- **How it is built there.** `build/components/a2a-gateway.sh` installs `src/` under
  `/opt/bp/a2a-gateway` in a venv filled from a hash-pinned requirements file. It leaves
  one of v1.4.1's pins out of that venv, in `build/components/a2a-gateway.overrides`:
  `bulletproof-authz-broker`, whose `aab` package it copies from the stack's own broker
  source at the same commit. It installs the stack's own agent
  registry in place of [`registry/capabilities.yaml`](registry/capabilities.yaml). That
  registry lists no agent, so discovery, the agent card and the MCP bridge answer with an
  empty list.
- **How it runs there.** It has its own container, `bulletproofsoftware-a2a-gateway` by
  default, from the `python-services` image. The gateway listens on `127.0.0.1:8100` inside
  it and is reached only through that container's relay on port 8180, by the front door
  and the home app (and by memory when the optional memory delegation is switched on). It keeps no state on disk, and it sends its audit events to the
  stack's event-router. Every invoke needs a decision from the stack's authz-broker
  (`AAB_REQUIRED=1`), and page reads go through the stack's markdown-for-agents
  container.
- **API access there.** The front door relays only the routes that check `X-API-Key`
  themselves (`/api/a2a-gateway/api/v1/agents`, `.../agents/*/invoke`, `.../jobs/*` and
  `/api/a2a-gateway/mcp`), once setup is complete and only when the request has an
  `X-API-Key` header (401 otherwise). The gateway checks the key's value. The page-read
  route is not relayed.

## Security

See [SECURITY.md](SECURITY.md) for the threat model, the trust-level design, and
how to report a vulnerability.

## License

Apache-2.0 © 2026 bulletproofsoftware-ai. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
