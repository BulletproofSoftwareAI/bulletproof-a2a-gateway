# Overview — bulletproof-a2a-gateway

`bulletproof-a2a-gateway` is a [FastAPI](https://fastapi.tiangolo.com/) service that lets
agents (and external callers) invoke other agents' capabilities **safely**. It authenticates
callers, limits requests per `caller_id`, audits each invocation it starts, and bridges to the
[Model Context Protocol (MCP)](https://modelcontextprotocol.io/) so the same agents are
reachable from MCP-aware clients (Claude Code, Claude Desktop, the MCP Inspector).

**It is agent-runtime agnostic.** The gateway does not bake in any particular agent CLI or
framework. You declare your agents in a YAML registry and tell the gateway how to run one with
a configurable command template — the invoker is pluggable.

## What it actually does

| Capability | Where it lives | Notes |
|-----------|----------------|-------|
| **Capability registry** | `src/agents.py` + `registry/capabilities.yaml` | YAML is the source of truth. Agents load at import time; every entry is reachable unless it sets `externally_callable: false`. |
| **Authenticated invocation** | `src/auth.py` | Callers present an `X-API-Key` header. Keys come from the `API_KEYS` env var (comma-separated). |
| **Authorization (optional)** | `src/authz.py` | With `AAB_URL` set, every REST and MCP invoke needs a signed allow from [bulletproof-authz-broker](https://github.com/BulletproofSoftwareAI/bulletproof-authz-broker); no answer means refused. See [ADMINISTRATOR.md](ADMINISTRATOR.md#authorization-aab). |
| **Rate limiting** | `src/rate_limiter.py` | In-memory sliding-window limiter, per API key and per `caller_id`, which the caller chooses. Limits are read from `RATE_LIMIT_RPM` (per `caller_id`, default 60 requests / 60 s) and `RATE_LIMIT_KEY_RPM` (per key, default five times that). |
| **Audit** | `src/audit.py` | Each invocation it starts sends best-effort events (start, complete, fail) to an external HTTP sink. Refused calls and page reads send none. Never blocks the invocation. |
| **Async job dispatch** | `src/main.py` | REST invocations run as FastAPI background tasks; callers poll a `job_id`. |
| **Agent execution** | `src/invoker.py` | Pluggable executor (`A2A_INVOKER_EXECUTOR`): `subprocess` (default) runs a configurable command template as an async subprocess; `echo` returns the prompt without executing anything. Timeout is read from `A2A_INVOKER_TIMEOUT_S` (default 300s). |
| **MCP bridge** | `src/adapters/mcp_bridge.py` | JSON-RPC 2.0 over HTTP at `POST /mcp` — `initialize`, `tools/list`, `tools/call`. Each agent becomes one MCP tool. |
| **Page reads** | `src/web_read.py` | `POST /api/v1/web/read` returns a web page inside an untrusted-content envelope, after the broker grants the read. Needs the broker and a [bulletproof-markdown-for-agents](https://github.com/BulletproofSoftwareAI/bulletproof-markdown-for-agents) converter; `503` without them. See [ADMINISTRATOR.md](ADMINISTRATOR.md#page-reads-post-apiv1webread). |

## Architecture at a glance

```
                          X-API-Key
  external caller ───────────────────────►  ┌─────────────────────────┐
  (REST or MCP client)                       │  A2A Gateway (FastAPI)  │
                                             │                          │
                                             │  auth ─► rate_limit ─►   │
                                             │  agents registry ─►      │
                                             │  invoker (pluggable) ─►  │──► your agent runtime
                                             │  audit (best-effort) ────┼──► HTTP event sink
                                             └─────────────────────────┘
```

- **Two entry surfaces, one core.** REST (`/api/v1/...`) and MCP (`/mcp`) both funnel through
  the same auth → rate-limit → registry lookup → invoker → audit path.
- **REST is asynchronous** (returns a `job_id`, HTTP `202`); **MCP is synchronous** (waits for
  the agent and returns the result inline).
- **Trust levels.** Agents are `standard` or `elevated`. Elevated agents require the caller's
  API key to be listed in `ELEVATED_API_KEYS`, enforced on both the REST invoke path (`403`) and
  the MCP `tools/call` path (JSON-RPC `-32603`). Trust follows the credential, so a
  caller-supplied `X-Trust-Level` header is ignored — forging one changes nothing.
- **The invoker is pluggable.** `A2A_INVOKER_TEMPLATE` is a command line with `{agent_id}`,
  `{prompt}`, and `{context}` placeholders. It is tokenised with `shlex.split` *before*
  substitution and run via `create_subprocess_exec` — never a shell — so a prompt can never
  inject extra arguments. If `{prompt}` is omitted, the prompt is written to the command's
  stdin instead.

## The exposed agents

`registry/capabilities.yaml` ships **three example agents**, all `externally_callable: true`,
meant to be replaced with your own:

`example-reviewer` (standard) · `example-researcher` (standard) · `example-builder` (elevated)

Each entry declares a `capabilities` list (the task types it serves — required, published on the
public agent card, and matched by callers with an exact string comparison), an `allowed_tools`
list (advisory — the tools it reaches for, published on the authenticated agent listing only,
not enforced by the gateway) and a `max_tokens` budget.

Claude Code's conductor agent suite is one worked example of wiring a real runtime behind the
gateway — see [`examples/`](../examples/) — but it is entirely optional. The gateway itself has
no dependency on the `claude` CLI or any particular agent framework.

### Conductor registry

For Claude Code deployment, `registry/capabilities.conductor.yaml` is an auto-generated registry
containing **36 plugin-qualified conductor agents** (17 from `conductor-dev`, 19 from `conductor-kernel`).
Agents are marked either `standard` (29 agents) or `elevated` (7 agents, for mutation).
Set `A2A_REGISTRY_PATH=registry/capabilities.conductor.yaml` to use it. See
[ADMINISTRATOR.md](ADMINISTRATOR.md#managing-the-agent-registry) for details on registry configuration.

## What this repo is NOT

- It does **not** bundle or vendor any agents — it invokes whatever `A2A_INVOKER_TEMPLATE`
  points at, which is the operator's choice.
- It does **not** persist jobs. The job store is an in-memory dict (`_jobs`); jobs are lost on
  restart.
- It does **not** ship a database. Audit events are POSTed to an HTTP sink
  (`A2A_AUDIT_EVENT_ROUTER_URL`); there is no local audit database.

## Where to go next

- [INSTALL.md](INSTALL.md) — install and run (local + Docker).
- [HOW-TO-USE.md](HOW-TO-USE.md) — every REST + MCP endpoint with real request/response shapes.
- [ADMINISTRATOR.md](ADMINISTRATOR.md) — configuration, registry management, trust levels, design limits.
- [SBOM.md](SBOM.md) — dependency inventory and license posture.
- [scan/scan-report.md](scan/scan-report.md) — 2026-07-24 source scan (0 critical / 0 high). Current
  dependency and image scan results: [SBOM.md](SBOM.md#supply-chain-scanning) and
  [SECURITY-ACCEPTED-RISK.md](SECURITY-ACCEPTED-RISK.md).

## License

Apache-2.0 © 2026 bulletproofsoftware-ai. See [LICENSE](../LICENSE) and [NOTICE](../NOTICE).
