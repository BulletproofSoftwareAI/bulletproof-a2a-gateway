# Comprehensive Briefing Document: bulletproof-a2a-gateway (v1.2.15)

*Note: This briefing document describes bulletproof-a2a-gateway 1.2.15 in Bulletproof suite v1.0.0, released 2026-11-28, public at github.com/BulletproofSoftwareAI/bulletproof-a2a-gateway, open for anyone to install.*

---

## Executive Summary

The **bulletproof-a2a-gateway** (version 1.2.15, shipped in Bulletproof suite v1.0.0) is an agent-runtime agnostic, FastAPI-based gateway that facilitates authenticated, rate-limited, and audited communication between autonomous agents and external callers. Acting as a secure front door for agent invocation, the gateway abstracts underlying CLI and agent framework details. It accepts requests via two primary entry surfaces—an asynchronous REST API and a synchronous Model Context Protocol (MCP) JSON-RPC bridge—and routes them through a single enforcement pipeline comprising authentication, rate limiting, capability registry filtering, subprocess invocation, and best-effort audit logging.

Version 1.2.15 strengthens the gateway's security posture and error handling. Crucially, agent process standard error (`stderr`) and internal execution tracebacks are withheld from callers to prevent internal infrastructure leakage. Instead, callers receive generic error messages containing unique reference IDs, while detailed execution logs and raw `stderr` are captured server-side under those specific IDs. Additionally, recent releases enforce strict gateway secret isolation from child agent processes, sanitize log output against injection attacks, validate registry configuration at startup, and ensure robust JSON serialization across all audit paths.

---

## Detailed Analysis of Key Themes

### 1. Architectural Foundation and Gateway Purpose

The gateway bridges external clients (or orchestrating agents) with execution runtimes without embedding framework-specific logic. 

* **Dual Interface, Unified Pipeline**: Both REST (`/api/v1/...`) and MCP (`/mcp`) requests pass through identical core logic: authentication check (`X-API-Key`) -> sliding-window rate limiter -> capability registry lookup -> invoker execution -> audit event dispatch.
* **Execution Disparity**: REST operates asynchronously (accepting requests with HTTP 202 and returning a `job_id` for polling), whereas MCP operates synchronously (`tools/call` blocks until execution completes and returns stdout inline).
* **Runtime Agnosticism**: Agents are declared in YAML registries. The gateway executes agents using configurable command templates rather than direct code integration.

```
                         X-API-Key
 external caller ────────────────────────► ┌─────────────────────────┐
 (REST or MCP)                              │  A2A Gateway (FastAPI)  │
                                            │                         │
                                            │  auth ─► rate_limit ──► │
                                            │  registry ────────────► │
                                            │  invoker ─────────────► │──► Agent Runtime Process
                                            │  audit (best-effort) ───┼──► HTTP Event Sink
                                            └─────────────────────────┘
```

### 2. Capability Registry and Discovery

The gateway uses YAML files as the single source of truth for reachable agents. The primary registry is located at `registry/capabilities.yaml`. For Claude Code conductor suites, an optional 36-agent registry is provided at `registry/capabilities.conductor.yaml`.

Every agent entry in the registry defines specific metadata and operational limits:

| Field | Type | Required / Default | Operational Meaning |
| :--- | :--- | :--- | :--- |
| `agent_id` | String | Required | Unique identifier used by callers and substituted into `{agent_id}` templates. |
| `description` | String | Required | Human-readable overview exposed in discovery and MCP `tools/list`. |
| `externally_callable` | Boolean | Default: `true` | Serves as the outside-world allowlist. Must be an unquoted YAML boolean (`true` or `false`); invalid values fail startup. |
| `trust_level` | String | Default: `standard` | Controls authorization tier (`standard` or `elevated`). Any value other than these exact strings fails startup. |
| `capabilities` | List | **Required** | Task types served (e.g., `code_review`). Must be non-empty; missing or empty lists fail startup. |
| `allowed_tools` | List | Default: `[]` | Advisory list of tools used by the agent. Published on authenticated REST discovery, omitted from public agent cards, and not enforced by the gateway. |
| `max_tokens` | Integer | Default: `16384` | Advisory token budget surfaced in discovery annotations. |

#### Discovery Surfaces
* **Public Agent Card (`GET /.well-known/agent.json`)**: Unauthenticated endpoint advertising protocol versions, rate limits, and individual agent cards containing `capabilities`. To prevent information disclosure, `allowed_tools` is omitted from this card.
* **Authenticated Discovery (`GET /api/v1/agents`)**: Requires `X-API-Key`. Returns complete agent metadata, including `allowed_tools`.

### 3. Agent Execution Model and Invocation Mechanics

The gateway uses pluggable executors to execute agent workloads via `A2A_INVOKER_EXECUTOR`:

* **`subprocess` Executor (Default)**: Renders `A2A_INVOKER_TEMPLATE` and executes it as an asynchronous process subject to a timeout (`A2A_INVOKER_TIMEOUT_S`, default 300 seconds).
* **`echo` Executor**: Returns the rendered prompt without running a subprocess; used to smoke-test authentication, rate limits, and discovery.

#### Command Template Security
`A2A_INVOKER_TEMPLATE` is tokenized using `shlex.split` *before* placeholder substitution (`{agent_id}`, `{prompt}`, `{context}`) and invoked directly using `create_subprocess_exec` without a shell. This prevents command injection and extra argument injection via malicious prompts. If `{prompt}` is omitted from the template string, the gateway writes the prompt directly to the process's `stdin`.

### 4. Safety Properties and Security Architecture

#### Secret Isolation (v1.2.14+)
Child agent processes run as subprocesses of the gateway. To prevent agents from inspecting their process environment to steal host credentials, the subprocess executor removes `GATEWAY_SECRET_ENV` variables from child environments:
* `API_KEYS`
* `ELEVATED_API_KEYS`
* `A2A_AUDIT_EVENT_ROUTER_TOKEN`
* `A2A_GATEWAY_ENV_FILE`

#### Working Directory Restrictions
When `A2A_INVOKER_CWD` is unset and the gateway directory contains its environment file (`.env` or named by `A2A_GATEWAY_ENV_FILE`), agent processes automatically start in `$HOME` rather than the gateway's working directory. This prevents agents from opening relative `.env` files.

#### Authorization and Trust Levels
* **Standard Trust**: Accessible to any caller presenting a valid key listed in `API_KEYS`.
* **Elevated Trust**: Requires the presented key to be explicitly listed in both `API_KEYS` and `ELEVATED_API_KEYS`. 
* **Header Immunity**: The gateway ignores caller-asserted headers such as `X-Trust-Level`. Elevated privilege is derived exclusively from key matching.

#### Error Masking and Reference IDs (v1.2.15)
To eliminate information leakage (e.g., file paths, internal URLs, or stack traces):
1. **REST Jobs**: Unhandled exceptions or non-zero exits return a generic error message: `agent exited with code <n> (reference <id>); the detail is in the gateway log`.
2. **MCP Tool Runs**: Failed runs return `isError: true`. If the run wrote `stdout`, the output text is formatted as the generic error line, a blank line, followed by the complete `stdout`.
3. **Gateway Logs**: Server logs record the full exception or `stderr` tagged with the matching reference ID: `Agent <id> failed (rc=<n>) (reference <ref>): <stderr>`.

#### Log Anti-Forgery and Single-Line Enforcement (`log_safety.py`)
All gateway loggers wrap output using a specialized filter that converts multi-line tracebacks and control characters (CR, LF, TAB, VT, FF, ANSI escapes, lone surrogates) into single-line escaped strings. This prevents untrusted agent output or prompt inputs from forging log lines.

#### Strict JSON Audit Encoding (`audit.json_safe`)
Audit events sent to `A2A_AUDIT_EVENT_ROUTER_URL` are strictly sanitized prior to JSON serialization:
* Non-finite floats (`NaN`, `Infinity`) become `"nan"`, `"inf"`.
* Lone surrogates are replaced with `U+FFFD`.
* Integers exceeding 4,300 digits (which cause Python `json.dumps` failures) are converted to the string marker `"<int too large for text: N bits>"`.
* Exception messages embedded in audit events are capped at 4,096 characters (`audit.MAX_EVENT_ERROR_CHARS`).

---

## Endpoints and Usage Reference

### REST API Reference

#### Authentication
All non-public endpoints require the `X-API-Key` HTTP header. Missing headers yield `401 Unauthorized`, unconfigured server keys yield `500 Internal Server Error`, and invalid keys yield `403 Forbidden`.

#### 1. Public Health Check
* **Method/Path**: `GET /health`
* **Response Sample**:
```json
{
  "service": "a2a-gateway",
  "agent_count": 3,
  "timestamp": "2026-12-14T16:57:52.687410+00:00",
  "contract": "health/v1",
  "name": "a2a-gateway",
  "version": "1.2.18",
  "status": "ok",
  "checks": [
    {"name": "registry", "status": "ok", "detail": "3 agents"},
    {"name": "api_keys", "status": "ok", "detail": "1 configured"},
    {"name": "authz_broker", "status": "off", "detail": "not configured"},
    {"name": "audit_sink", "status": "off", "detail": "not configured"}
  ]
}
```

#### 2. Agent Discovery
* **Method/Path**: `GET /api/v1/agents`
* **Header**: `X-API-Key: <key>`
* **Response Sample**:
```json
{
  "count": 3,
  "agents": [
    {
      "agent_id": "example-reviewer",
      "description": "Reviews a supplied diff or file for correctness, style, and obvious defects. Read-only.",
      "capabilities": ["code_review", "quality_assurance"],
      "allowed_tools": ["Read", "Glob", "Grep"],
      "max_tokens": 16384,
      "trust_level": "standard",
      "externally_callable": true
    }
  ]
}
```

#### 3. Invoke Agent (Asynchronous)
* **Method/Path**: `POST /api/v1/agents/{agent_id}/invoke`
* **Header**: `X-API-Key: <key>`
* **Request Body Parameters**:
  * `prompt` (string, required): 1–100,000 characters.
  * `context` (string, optional): ≤ 100,000 characters.
  * `caller_id` (string, required): 1–256 characters (used for rate limiting and audit tracking).
* **Response**: `202 Accepted` returning `{"job_id": "<uuid>", "status": "pending"}`.

#### 4. Poll Job Status
* **Method/Path**: `GET /api/v1/jobs/{job_id}`
* **Header**: `X-API-Key: <key>`
* **Status Lifecycle**: `pending` → `running` → `completed` | `failed`.
* **Response Sample**:
```json
{
  "job_id": "1f0e...uuid",
  "agent_id": "example-reviewer",
  "caller_id": "ci-pipeline-42",
  "status": "completed",
  "result": "agent output text",
  "error": null,
  "created_at": "2026-07-24T19:00:00+00:00",
  "completed_at": "2026-07-24T19:00:37+00:00"
}
```

---

### MCP Bridge Reference

The MCP bridge exposes agents as standard MCP tools via JSON-RPC 2.0 over HTTP at `POST /mcp`.

#### 1. Bridge Initialization (`method: "initialize"`)
Returns protocol capabilities and server version:
```json
{
  "jsonrpc": "2.0",
  "id": 1,
  "result": {
    "protocolVersion": "2024-11-05",
    "capabilities": { "tools": { "listChanged": false } },
    "serverInfo": { "name": "a2a-gateway-mcp-bridge", "version": "1.2.15" }
  }
}
```

#### 2. Tool Listing (`method: "tools/list"`)
Exposes registered agents as tools. Agent IDs containing colons (e.g., `conductor-dev:conductor-architect`) are translated to use double underscores (`conductor-dev__conductor-architect`) to maintain compatibility with strict LLM tool-name parsers.

#### 3. Tool Invocation (`method: "tools/call"`)
Synchronously executes an agent and returns stdout inline:
* **Caller ID Handling**: `caller_id` is optional in the MCP schema and defaults to `"mcp-client"`.
* **Failed Execution Formatting (v1.2.15)**:
  If a run fails and yields both error and stdout, the `text` field contains the generic reference error, followed by a blank line, followed by stdout:
```json
{
  "jsonrpc": "2.0",
  "id": 3,
  "result": {
    "content": [
      {
        "type": "text",
        "text": "agent exited with code 1 (reference ref-99);\n\npartial stdout output"
      }
    ],
    "isError": true
  }
}
```

#### MCP JSON-RPC Error Codes
| Code | Meaning |
| :--- | :--- |
| `-32700` | Parse error (invalid JSON, non-object body, or lone surrogate escape `\ud800`). |
| `-32601` | Method not found, or requested tool name unknown. |
| `-32602` | Invalid params (invalid arguments schema, parameter length exceeded, non-string `caller_id`). |
| `-32603` | Trust check failed (insufficient key privilege) or agent execution threw an internal exception. |
| `-32429` | Rate limit exceeded (custom bridge code). |

---

## Configuration and Administration

### Environment Variables Matrix

| Variable | Default | Purpose & Constraints |
| :--- | :--- | :--- |
| `API_KEYS` | *(empty)* | **Required.** Comma-separated API keys. If empty, all authenticated routes return HTTP 500. |
| `ELEVATED_API_KEYS` | *(empty)* | Comma-separated subset of `API_KEYS` authorized for `elevated` agents. If empty, elevated agents cannot be invoked. |
| `HOST` | `0.0.0.0` | Bind address for `python -m src`. |
| `PORT` | `8100` | Listen port (1–65535). |
| `RATE_LIMIT_RPM` | `60` | Per-caller requests per minute. In-memory sliding window per process. |
| `A2A_REGISTRY_PATH` | `registry/capabilities.yaml` | Path to active agent capability registry. |
| `A2A_INVOKER_EXECUTOR` | `subprocess` | Selected executor (`subprocess` or `echo`). |
| `A2A_INVOKER_TEMPLATE` | *(empty)* | **Required for subprocess.** Command template with `{agent_id}`, `{prompt}`, `{context}`. |
| `A2A_INVOKER_TIMEOUT_S` | `300` | Timeout in seconds before killing subprocesses. Non-finite values fall back to 300. |
| `A2A_INVOKER_CWD` | *(unset)* | Working directory for child agents. Unset defaults to `$HOME` when `.env` sits in the gateway directory. |
| `A2A_AUDIT_EVENT_ROUTER_URL` | `http://localhost:8085/events` | Destination URL for POSTing audit event JSON payloads. |
| `A2A_AUDIT_EVENT_ROUTER_TOKEN` | *(empty)* | Bearer token sent to audit sink (`Authorization: Bearer <token>`). Required by `bulletproof-event-router`. |
| `A2A_AUDIT_TIMEOUT_S` | `1.5` | Audit HTTP request timeout in seconds. Best-effort; failure never blocks invokes. |

### Operational Considerations & System Limits

1. **In-Memory Jobs**: REST job state (`_jobs`) is stored in local process memory. Restarting the gateway clears job history.
2. **Per-Replica Rate Limiting**: `RATE_LIMIT_RPM` operates in-memory. If running multiple load-balanced replicas, effective throughput scales with the replica count ($RPM \times replicas$). Global enforcement must occur at the ingress proxy.
3. **Environment Lifecycle**: Registry layout, `RATE_LIMIT_RPM`, and audit settings are evaluated at import time. Changing them requires a process restart. Invoker templates and API keys are evaluated per request.

---

## Evolution and Security Enhancements in Version 1.2.15

The 1.2.x release cycle addresses security review findings and operational edge cases:

* **1.2.15 (2026-11-14)**:
  * **Stderr Redirection**: Prevents leaking subprocess `stderr` to REST errors or MCP results. Stderr is captured and written strictly to the gateway log.
  * **MCP Result Formatting**: Ensures failed MCP runs with stdout include the error reference ID at the top of the output string.
* **1.2.14 (2026-11-10)**:
  * **Secret Stripping**: Child processes no longer inherit `API_KEYS`, `ELEVATED_API_KEYS`, `A2A_AUDIT_EVENT_ROUTER_TOKEN`, or `A2A_GATEWAY_ENV_FILE`.
  * **Audit Bearer Token**: Added `A2A_AUDIT_EVENT_ROUTER_TOKEN` to satisfy mandatory authentication requirements in downstream event routers.
  * **Default CWD Shift**: Agents start in `$HOME` when `A2A_INVOKER_CWD` is omitted to prevent reading relative host secrets.
* **1.2.10–1.2.13 (2026-11-06)**:
  * **MCP Schema Realignment**: Formally marked `caller_id` as optional with `"default": "mcp-client"`.
  * **Integer Bound Checks**: Restricted valid `return_code` values to signed 64-bit integers ($-2^{63}$ to $2^{63}-1$). Oversized integers trigger formal job failures (`invoke_failed`) or MCP `isError: true`.
  * **Single-Read Enforcement**: Guarded against hostile Python objects by reading result attributes exactly once.
* **1.2.4–1.2.9 (2026-11-04 to 2026-11-05)**:
  * **Log Anti-Forgery**: Integrated `log_safety.py` across all internal modules to sanitize newlines and non-printable characters.
  * **Exception Safety**: Handled unrenderable/unnameable exceptions without crashing background tasks or swallowing interrupt signals (`KeyboardInterrupt`, `SystemExit`).

---

## Important Quotes with Context

1. **On Internal Error Exposure**:
   > *"Callers no longer receive an agent's stderr... The REST job error and, when the command wrote nothing to stdout, the MCP result text are now agent exited with code <n> (reference <id>); the detail is in the gateway log."*
   * **Context**: Highlights the remediation from the 2026-11-10 security review (triage row 22). It prevents callers from obtaining sensitive host path details or environment traces output by failing agent commands.

2. **On Environment Variable Isolation**:
   > *"Keeping the keys from agents is a partial fix, not a file-system boundary. The agent runs as the same user as the gateway, so an agent with a shell or a file-read tool can still open the gateway's env file by its full path... To close this, supply the keys from the service manager or a secrets tool instead of a file, or run agents as a different user or in a sandbox."*
   * **Context**: Found in `SECURITY.md` and `CHANGELOG.md` (1.2.14). It warns administrators that environment variable stripping does not replace operating system-level process sandboxing or file permission boundaries.

3. **On Registry Validation Constraints**:
   > *"A registry with an entry that has no capabilities, an empty list, a blank item or a duplicate item fails at startup with a message naming the agent."*
   * **Context**: Introduced in v1.2.0, this rule prevents agents from loading with missing capabilities, which would otherwise cause silent matching failures during caller discovery requests.

4. **On Key-Derived Authorization**:
   > *"Trust is read from the presented credential, so it is authorization: a caller-supplied X-Trust-Level header is never read, and forging X-Trust-Level: elevated does not elevate anything."*
   * **Context**: Clarifies that privilege escalation cannot be achieved via header manipulation; elevation relies strictly on cryptographic key identification against `ELEVATED_API_KEYS`.

---

## Actionable Insights and Deployment Checklist

### For System Administrators and Operators
* [ ] **Verify Registry Configuration**: Ensure all entries in `registry/capabilities.yaml` explicitly declare a non-empty `capabilities` list, an unquoted boolean for `externally_callable`, and an exact string (`standard` or `elevated`) for `trust_level`.
* [ ] **Configure Working Directories**: Explicitly set `A2A_INVOKER_CWD` to a dedicated working folder for agent processes rather than relying on default fallbacks.
* [ ] **Set Audit Router Tokens**: If deploying alongside `bulletproof-event-router`, ensure `A2A_AUDIT_EVENT_ROUTER_TOKEN` is set, as unauthenticated audit payloads will return HTTP 401 and be dropped.
* [ ] **Deploy TLS and Front-End Limiting**: Terminate TLS at a reverse proxy (e.g., NGINX) in front of the gateway, and enforce global rate limits at the proxy level if running multiple gateway container replicas.

### For Developers and Integrators
* [ ] **Update Error Parsing Logic**: Update clients that previously parsed raw `stderr` out of REST job error fields. Applications should now track the returned `reference <id>` to allow operators to correlate errors against server logs.
* [ ] **Handle MCP Error Texts**: Ensure MCP clients parsing tool outputs are prepared for `isError: true` responses containing an initial error reference line followed by output text.
* [ ] **Provide Stable Caller IDs**: Pass clear, unique `caller_id` strings on all REST and MCP invocations to ensure accurate audit tracking and avoid sharing rate-limit buckets with other clients.

---

## Verification and Testing

To verify an installation without external dependencies, deploy using the `echo` executor:

```bash
# Set environment variables and start server
API_KEYS=dev-key ELEVATED_API_KEYS=dev-key A2A_INVOKER_EXECUTOR=echo python -m src

# Verify public health endpoint
curl -s http://localhost:8100/health

# Verify authenticated agent discovery
curl -s http://localhost:8100/api/v1/agents -H "X-API-Key: dev-key"

# Perform an asynchronous REST invocation test
curl -s -X POST http://localhost:8100/api/v1/agents/example-reviewer/invoke \
  -H "X-API-Key: dev-key" \
  -H "Content-Type: application/json" \
  -d '{"prompt": "Test verification prompt", "caller_id": "verification-script"}'
```

To run the internal unit and security test suite:

```bash
pip install -r requirements-dev.txt
pytest -q
```