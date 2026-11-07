# Briefing Document: Bulletproof-A2A-Gateway

> **Current as of 1.2.0 (2026-10-29).** The slide deck (`bulletproof-a2a-gateway-deck.pdf`) and
> the explainer video (`system-overview.mp4`) in this folder were produced from the 1.1.0-era
> documentation. They describe a fixed 15-agent registry, a hard-coded CLI command, header-based
> trust and several gaps that have since been closed. Where they disagree with this document or
> with [`docs/`](../docs/), this document and `docs/` are correct.

## Executive Summary

The **bulletproof-a2a-gateway** is a FastAPI service that lets agents and external callers invoke
other agents safely. It is a front door, not a bundle of agents: you list your agents in a YAML
registry and give the gateway a command template that runs one. It authenticates every caller,
rate-limits per caller, audits every invocation, and exposes the same agents over REST and the
Model Context Protocol (MCP).

## Core Architecture and Execution Model

The gateway is built on a "two entry surfaces, one core" architecture. Both the REST API and the
MCP bridge funnel requests through the same pipeline: **Authentication → Rate-limiting → Registry
Lookup → Trust check → Invocation → Audit.**

### Dual Surfaces
*   **REST API (`/api/v1/...`):** Asynchronous. An invocation returns a `job_id` (HTTP 202); the
    caller polls `GET /api/v1/jobs/{job_id}` for the result.
*   **MCP Bridge (`/mcp`):** Synchronous JSON-RPC 2.0 (`initialize`, `tools/list`, `tools/call`).
    Each registered agent is one MCP tool. Plugin-qualified ids such as `plugin:agent` are
    published as `plugin__agent`, because MCP clients reject `:` in tool names.

### Execution Mechanics
The invoker (`src/invoker.py`) runs an agent through a pluggable executor:
*   **`subprocess`** (default) runs the command in `A2A_INVOKER_TEMPLATE`, with `{agent_id}`,
    `{prompt}` and `{context}` placeholders. The template is split into arguments *before*
    substitution and executed without a shell, so a prompt cannot inject arguments. Omit
    `{prompt}` and the prompt is written to the command's stdin.
*   **`echo`** returns the prompt without running anything, for smoke tests.
*   **Timeout:** `A2A_INVOKER_TIMEOUT_S`, default 300 seconds.
*   **Runtime:** the agent CLI your template names must be on the gateway's `PATH`. The Docker
    image contains only the gateway, so discovery works out of the box but invoking an agent
    needs that CLI inside the container (or the host launcher in `deploy/`).

## Agent Registry and Trust Levels

`registry/capabilities.yaml` (or the file named by `A2A_REGISTRY_PATH`) is the allowlist: an
agent absent from it is unreachable. The shipped file has three example entries to replace.
`registry/capabilities.conductor.yaml` is an optional 36-agent registry for the Claude Code
conductor plugin suite.

### Registry Metadata
*   **`description`**: Surfaced in discovery and the MCP tool list.
*   **`capabilities`** (required, non-empty, no duplicates): the task types the agent serves.
    Published on the public agent card (`/.well-known/agent.json`); callers filter on exact
    string match. A registry entry without it fails at startup.
*   **`allowed_tools`**: advisory list of tools the agent uses. Shown only on the authenticated
    `GET /api/v1/agents`, never on the public card.
*   **`trust_level`**: `standard` or `elevated`.
*   **`max_tokens`**: token budget surfaced in annotations.

### Trust
`elevated` agents require an API key listed in `ELEVATED_API_KEYS`. Trust comes from the
presented key on **both** REST and MCP; the gateway does not read a caller-supplied
`X-Trust-Level` header. A standard key gets HTTP 403 from an elevated agent.

## Configuration and Operational Reference

Environment-driven. `python -m src` loads `./.env` when it exists (variables already set win)
and listens on `HOST`:`PORT`. Plain `uvicorn src.main:app` and `deploy/run-gateway.sh` do not
load `.env` through the app; export the variables or use the launcher's env file.

### Primary Environment Variables
| Variable | Default | Purpose |
| :--- | :--- | :--- |
| `API_KEYS` | (required) | Comma-separated keys accepted in `X-API-Key`. With none set, authenticated routes return 500. |
| `ELEVATED_API_KEYS` | (empty) | Subset of `API_KEYS` allowed to invoke `elevated` agents. |
| `HOST` | `0.0.0.0` | Bind address (`python -m src`). |
| `PORT` | `8100` | Listen port (`python -m src`). The Dockerfile also serves on 8100. |
| `RATE_LIMIT_RPM` | 60 | Per-caller requests per minute. |
| `A2A_REGISTRY_PATH` | `registry/capabilities.yaml` | Registry file. |
| `A2A_INVOKER_EXECUTOR` | `subprocess` | `subprocess` or `echo`. |
| `A2A_INVOKER_TEMPLATE` | (required for `subprocess`) | Command that runs an agent. |
| `A2A_AUDIT_EVENT_ROUTER_URL` | `http://localhost:8085/events` | Where audit events are POSTed. |
| `A2A_AUDIT_TIMEOUT_S` | 1.5 | Audit request timeout; failures never block an invocation. |

### Audit and Observability
Best-effort: every invocation POSTs a JSON event (`external.agent_invoked`, `_completed`,
`_failed`) to the audit sink. An unreachable sink logs a warning and the invocation proceeds.

## Security Posture

*   **Non-root container:** runs as `appuser` (uid 10001).
*   **Small image surface:** `python:3.12-slim`, Debian updates applied at build, no `curl` and no
    `pip` in the final image; dependencies installed from a hash-pinned `requirements.txt`.
*   **Supply chain:** GitHub Actions pinned to commit SHAs.
*   **Transport security:** plain HTTP; terminate TLS at a reverse proxy or ingress.
*   **Vulnerability status (Trivy, 2026-10-29):** Python dependencies 0 critical / 0 high. The
    container image has 0 critical and 44 high, all in Debian base packages with no upstream fix;
    they are listed in [`docs/SECURITY-ACCEPTED-RISK.md`](../docs/SECURITY-ACCEPTED-RISK.md).

## Known Gaps (as of 1.2.0)

Closed since the 1.1.0-era briefing:

1.  **Trust enforcement on REST** — closed. REST and MCP both derive elevated trust from the key.
2.  **Port inconsistency** — closed. `.env.example`, README, Dockerfile and both registries use
    8100.
3.  **Inert variables** — closed. `RATE_LIMIT_RPM` is read by `src/rate_limiter.py`;
    `AUDIT_DB_PATH` no longer exists anywhere in the code or configuration.
4.  **Version mismatch** — closed. `/health`, the agent card and the OpenAPI schema all report
    `src/__init__.py`'s `__version__`.

Still open:

1.  **In-memory state.** The job store and the rate-limiter windows live in process memory. A
    restart loses pending jobs and results, and with several replicas each enforces its own
    limit (3 replicas at 60 RPM allow up to 180 RPM in total).
2.  **No job eviction.** Completed jobs stay in memory until the process restarts.
3.  **Agent runtime in Docker.** The image cannot invoke agents until the agent CLI is added to
    it; run on a host with `deploy/` when you need real invocations.
4.  **`caller_id` is self-asserted.** It keys rate limiting and audit correlation but is not
    authenticated.
5.  **Coarse key scoping.** Any valid key reaches every `standard` agent and any elevated key
    reaches every `elevated` agent; no per-agent scope, expiry or revocation list. See
    [`docs/ADMINISTRATOR.md`](../docs/ADMINISTRATOR.md) for the full list of design limits.

## Actionable Insights

*   **Rate limits across replicas:** budget for per-replica limits, or run a single replica.
*   **Restart behaviour:** callers should treat a `404` on `GET /api/v1/jobs/{id}` after a restart
    as "job lost" and resubmit.
*   **Elevated agents:** issue `ELEVATED_API_KEYS` only to callers that need write-capable agents.
*   **Health watchdog:** `deploy/gateway-health.sh` restarts a hung or failing service and logs
    the restart's real exit status.
