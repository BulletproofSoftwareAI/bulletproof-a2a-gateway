# How to Use — bulletproof-a2a-gateway

This is the complete, real endpoint reference, taken directly from
[`src/main.py`](../src/main.py), [`src/web_read.py`](../src/web_read.py) and
[`src/adapters/mcp_bridge.py`](../src/adapters/mcp_bridge.py).
Examples run against the registry shipped in `registry/capabilities.yaml` (three example
agents: `example-reviewer`, `example-researcher`, `example-builder`) and use
`http://localhost:8100` (the `.env.example` port) — adjust to your run port.

## Authentication

All authenticated endpoints require the header:

```
X-API-Key: <one of the comma-separated keys in API_KEYS>
```

- Missing header → `401 Missing X-API-Key header`
- No keys configured on the server → `500 No API keys configured on server`
- Unknown key → `403 Invalid API key`

Public (no-auth) endpoints: `GET /health` and `GET /.well-known/agent.json`. FastAPI's
`/docs`, `/redoc` and `/openapi.json` are switched off.

---

## REST API

### `GET /health` — health check (public)

```bash
curl -s http://localhost:8100/health
```

```json
{
  "service": "a2a-gateway",
  "agent_count": 3,
  "timestamp": "2026-12-14T16:57:52.687410+00:00",
  "contract": "health/v1",
  "name": "a2a-gateway",
  "version": "1.5.1",
  "status": "ok",
  "checks": [
    {"name": "registry", "status": "ok", "detail": "3 agents"},
    {"name": "api_keys", "status": "ok", "detail": "1 configured"},
    {"name": "authz_broker", "status": "off", "detail": "not configured"},
    {"name": "audit_sink", "status": "off", "detail": "not configured"}
  ]
}
```

The answer follows the suite's [health/v1](https://github.com/BulletproofSoftwareAI/bulletproof-marketplace/blob/main/contracts/health-v1.md)
contract: HTTP 200 while `status` is `ok` or `degraded`, 503 when `down`. `registry` is required
(the gateway does not start with an agent registry it cannot read). The rest are optional: `api_keys` (`off` while
`API_KEYS` is unset, so every authenticated route refuses), `authz_broker` (`off` without
`AAB_URL`; `degraded` while the broker is unreachable or the node id or PEP token is missing)
and `audit_sink` (`off` without `A2A_AUDIT_EVENT_ROUTER_TOKEN`; `degraded` after a failed audit
POST). `service`, `agent_count` and `timestamp` are kept from the older answer. Before
health/v1, `status` was `"healthy"`.

### `GET /api/v1/agents` — discover agents (auth)

```bash
curl -s http://localhost:8100/api/v1/agents -H "X-API-Key: <key>"
```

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
    // ... example-researcher, example-builder
  ]
}
```

### `POST /api/v1/agents/{agent_id}/invoke` — invoke an agent (auth, async)

Returns `202 Accepted` with a `job_id`. The invocation runs in the background; poll the job for
the result.

Request body:

| Field | Type | Required | Constraints |
|-------|------|----------|-------------|
| `prompt` | string | yes | 1–100000 chars |
| `context` | string | no | ≤ 100000 chars (prepended to the prompt) |
| `caller_id` | string | yes | 1–256 chars — used for rate-limiting and audit; self-declared, not verified |

```bash
curl -s -X POST http://localhost:8100/api/v1/agents/example-reviewer/invoke \
  -H "X-API-Key: <key>" \
  -H "Content-Type: application/json" \
  -d '{
        "prompt": "Review the auth module for missing edge cases",
        "caller_id": "ci-pipeline-42"
      }'
```

```json
{ "job_id": "1f0e...uuid", "status": "pending" }
```

Errors:
- `404` — `Agent '<id>' not found. Use GET /api/v1/agents to discover available agents.`
- `429` — `Rate limit exceeded: 60 requests per 60s` (per `caller_id`, limit from `RATE_LIMIT_RPM`), or
  `Rate limit exceeded for this API key: ...` (limit from `RATE_LIMIT_KEY_RPM`).
- `403` — for `trust_level: elevated` agents (`example-builder`), when the caller's API key is
  not listed in `ELEVATED_API_KEYS`. See "Elevated agents over REST" below.
- With `AAB_URL` set, the broker's answer: `401` (no `X-AAB-Principal`), `403` (denied or
  escalated) or `503` (broker unreachable). See
  [ADMINISTRATOR.md](ADMINISTRATOR.md#authorization-aab).

### Elevated agents over REST

`example-builder` has `trust_level: elevated`. Calling it with an ordinary key — one present in
`API_KEYS` but not in `ELEVATED_API_KEYS` — is rejected:

```bash
curl -s -X POST http://localhost:8100/api/v1/agents/example-builder/invoke \
  -H "X-API-Key: <standard-key>" -H "Content-Type: application/json" \
  -d '{"prompt": "Implement the parser", "caller_id": "ci-pipeline-42"}'
# -> 403 Agent 'example-builder' requires elevated trust; the presented API key
#    is not authorised for elevated-trust agents.
```

Present a key that is listed in `ELEVATED_API_KEYS` to succeed:

```bash
curl -s -X POST http://localhost:8100/api/v1/agents/example-builder/invoke \
  -H "X-API-Key: <elevated-key>" -H "Content-Type: application/json" \
  -d '{"prompt": "Implement the parser", "caller_id": "ci-pipeline-42"}'
```

There is no header to send: the gateway does not read `X-Trust-Level`, so adding one neither
grants nor withholds access. Trust is a property of the key you present. This is enforced
identically on the **MCP** path (see below).

### `GET /api/v1/jobs/{job_id}` — poll a job (auth)

```bash
curl -s http://localhost:8100/api/v1/jobs/<job_id> -H "X-API-Key: <key>"
```

```json
{
  "job_id": "1f0e...uuid",
  "agent_id": "example-reviewer",
  "caller_id": "ci-pipeline-42",
  "status": "completed",
  "result": "…agent stdout…",
  "error": null,
  "created_at": "2026-07-24T19:00:00+00:00",
  "completed_at": "2026-07-24T19:00:37+00:00"
}
```

`status` is one of `pending` → `running` → `completed` | `failed`. On failure, `error` holds the
message and `result` may hold partial stdout. `404` if the `job_id` is unknown. When the
executor raised an unexpected exception, `error` is a generic
`internal error (reference <id>); the detail is in the gateway log` or
`agent invocation failed (reference <id>); the detail is in the gateway log`: the exception
text can hold paths and upstream URLs, so it goes only to the gateway log under that
reference id (the first form is also in the `invoke_error` audit event). An executor that
returns a non-text `output` or `error` (a dict, bytes, a number), a `success` that is not a
bool, a `return_code` that is not `null` or a plain int from -2^63 to 2^63 - 1 (a bool, an int
subclass, a float such as NaN, text, an int outside that range), or
text that cannot be
encoded as UTF-8 (a lone surrogate such as `"\ud800"`), ends the job `failed` with the
second form and an `invoke_failed` event, so every job a poll reports is readable. The
gateway reads each field of the result exactly once and uses only what it read: a field
that answers differently on a second read changes nothing, and a field whose read raises
ends the job as an exception from the executor does. An
executor that raises `asyncio.CancelledError`
ends the job `failed` with `agent invocation was cancelled (reference <id>)` and an
`invoke_error` event whose `error` is `cancelled`. Any other exception that is not an
`Exception` (`KeyboardInterrupt`, `SystemExit`, `GeneratorExit`, or an executor's own
`BaseException` subclass) ends the job `failed` with
`agent invocation was interrupted (reference <id>)` and an `invoke_error` event whose `error`
is `interrupted: <class name>`. After that, `KeyboardInterrupt`, `SystemExit` and
`GeneratorExit`, and their subclasses, are re-raised, so an interrupt, an exit or a
coroutine close is never swallowed; any other `BaseException` is not re-raised (the job
stays `failed`, MCP answers `-32603`). Which of these an exception is depends on its real
type, not on its `__class__` attribute, so a `BaseExceptionGroup` that holds a
`KeyboardInterrupt` is not re-raised: the job ends `failed` with
`interrupted: BaseExceptionGroup`, and MCP answers `-32603`. A class name that cannot be read as text (a metaclass whose `__name__` raises or
is not a str) is given as `exception`; a lone surrogate in a class name becomes U+FFFD. To
end an invocation the gateway reads the exception's text (`__str__`), its class name, and
for the log its `repr` (MCP) or its traceback (REST: `__notes__`, the class's
`__qualname__` and `__module__`, and the same for each chained exception). It sets the job
state first and sends the closing `invoke_error` event before it logs anything. Whatever
one of these reads raises, the job ends the same way as for an exception that can be read,
and MCP answers `-32603`; when what it raises is a `KeyboardInterrupt`, `SystemExit` or
`GeneratorExit`, the job still ends `failed` with its `invoke_error` event, and then that
interrupt is re-raised: the REST background task ends with it, and the MCP request ends
without a JSON-RPC answer. The `error` of an audit event is cut to 4096 characters, with
`… (cut; <n> characters in all)` appended. A value in an audit event that strict JSON
cannot carry is sent as text: a lone surrogate as U+FFFD, a non-finite number as `"nan"`,
`"inf"` or `"-inf"`, an int too long to write as text (over 4300 digits by default) as
`"<int too large for text: N bits>"`, anything else as `"<class name>"`. A command that exits
non-zero does not return its stderr: `error` is
`agent exited with code <n> (reference <id>); the detail is in the gateway log`, and the
stderr is logged server-side under that id. A lone surrogate escape (`"\ud800"`) in
`prompt`, `context` or `caller_id` is refused with `422` (`string_unicode`). A key the
request does not define is ignored, whatever it holds (a lone surrogate included): it never
reaches the executor, the job or the log.

> **Jobs are in-memory.** The job store is a process-local dict; jobs do not survive a restart
> and are not shared across replicas.

### `POST /api/v1/web/read` — read a web page (auth)

Reads one page through bulletproof-authz-broker's web adapter and returns it inside an
`<untrusted-web-content>` envelope. It needs the broker (`AAB_URL`, `AAB_NODE_ID`,
`AAB_PEP_TOKEN`) and a converter (`AAB_WEB_CONVERTER_URL`); without them it answers `503`.

```bash
curl -s -X POST http://localhost:8100/api/v1/web/read \
  -H "X-API-Key: <key>" -H "X-AAB-Principal: <base64url JSON principal>" \
  -H "Content-Type: application/json" \
  -d '{"url": "https://docs.example.com/page", "caller_id": "ci-pipeline-42"}'
```

The answer's fields and every refusal are listed in
[ADMINISTRATOR.md](ADMINISTRATOR.md#page-reads-post-apiv1webread).

### `GET /.well-known/agent.json` — A2A agent card (public)

Standard A2A discovery card. No auth. Advertises the gateway, its protocol version, the
`api_key` auth scheme (header `X-API-Key`), the rate limits per minute (`requests_per_minute` for one
`caller_id`, `requests_per_minute_per_key` for one API key), and one card per agent with its
invoke endpoint.

Each agent card carries `capabilities` — the **task types** the agent serves, which is what a
caller filters on, and the comparison is an exact string match. It does **not** carry
`allowed_tools`; that stays on the authenticated `GET /api/v1/agents`, because this endpoint
needs no key and the tool list would tell any reader which agents can execute or write.

```bash
curl -s http://localhost:8100/.well-known/agent.json
```

---

## MCP Bridge

The bridge exposes the same registered agents as MCP tools over JSON-RPC 2.0 at **`POST /mcp`**.
It uses the **same `X-API-Key`** authentication as REST. Unlike REST, MCP invocation is
**synchronous** — `tools/call` waits for the agent and returns the output inline.

Supported methods: `initialize`, `tools/list`, `tools/call`.

### `initialize`

```bash
curl -s -X POST http://localhost:8100/mcp \
  -H "X-API-Key: <key>" -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize"}'
```

```json
{
  "jsonrpc": "2.0", "id": 1,
  "result": {
    "protocolVersion": "2024-11-05",
    "capabilities": { "tools": { "listChanged": false } },
    "serverInfo": { "name": "a2a-gateway-mcp-bridge", "version": "1.5.1" }
  }
}
```

### `tools/list`

Returns one tool per agent. Each tool's `name` maps the `agent_id` by replacing colons (`:`) with
underscores (`__`). For example, `conductor-kernel:ciso` is published as `conductor-kernel__ciso`.
This is because some LLM tool-name parsers require the `[a-zA-Z0-9_-]` character set, and a colon
is reserved in URL path segments. The `annotations.title` field preserves the canonical `agent_id`.
The MCP bridge accepts both the mapped name and the raw `agent_id` in `tools/call`. Each tool
requires `prompt` (with optional `context` and `caller_id`) in its `inputSchema`, plus `annotations`
carrying `trust_level` and `max_tokens`.

```bash
curl -s -X POST http://localhost:8100/mcp \
  -H "X-API-Key: <key>" -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":2,"method":"tools/list"}'
```

### `tools/call`

```bash
curl -s -X POST http://localhost:8100/mcp \
  -H "X-API-Key: <key>" -H "Content-Type: application/json" \
  -d '{
        "jsonrpc":"2.0","id":3,"method":"tools/call",
        "params":{
          "name":"example-researcher",
          "arguments":{
            "prompt":"Compare httpx vs aiohttp for async clients",
            "caller_id":"mcp-demo"
          }
        }
      }'
```

```json
{
  "jsonrpc": "2.0", "id": 3,
  "result": {
    "content": [ { "type": "text", "text": "…agent output…" } ],
    "isError": false
  }
}
```

When the agent fails, the answer is still a `result`, with `isError: true`. Its text is the
error (for a command that exits non-zero,
`agent exited with code <n> (reference <id>); the detail is in the gateway log`), then a blank
line, then the agent's output if it wrote any; the error alone if it wrote none; the output
alone if there is no error; `(no output)` if there is neither. The same holds when the executor returns
a wrongly typed result (as listed under `GET /api/v1/jobs/{job_id}` above: a non-text `output` or `error`, a
`success` that is not a bool, a `return_code` that is not `null` or a plain int from -2^63
to 2^63 - 1, or text that cannot be encoded as UTF-8): `isError: true`, with the text
`agent invocation failed (reference <id>); the detail is in the gateway log`. A JSON-RPC error `-32603` is for an
invocation that raised, or a failed trust check (table below).

`caller_id` defaults to `"mcp-client"` if omitted, empty or `null` (still rate-limited and
audited, under that name); the schema says so (`"default": "mcp-client"`, no `minLength`). A
named caller is recorded whole in every audit event of the call and has its own rate-limit
bucket, within the limit of its API key. REST requires a `caller_id` of 1-256 characters.
`arguments` is checked against the published `inputSchema`, with the same limits as REST
(`prompt` 1-100000 characters, `context` at most 100000, `caller_id` at most 256, no other
keys); a violation is `-32602`. The one difference from the schema, which types `context` and
`caller_id` as strings: `null` for either is accepted and treated as absent. Any other
non-string `caller_id` (a number, a bool, a list, an object) is `-32602`, except that a JSON
number of more than 4300 digits anywhere in the body is refused earlier as unparseable
(`-32700`; REST answers `400`).

**MCP error codes** (JSON-RPC `error.code`):

| Code | Meaning |
|------|---------|
| `-32700` | Parse error — body is not valid JSON, not a JSON object, or holds a lone surrogate escape (`"\ud800"`), which is not valid Unicode |
| `-32601` | Method not found, or `tool not found: <name>` |
| `-32602` | Invalid params — missing `name`, `arguments` not an object, or an argument that is missing, the wrong type, too long or unknown |
| `-32603` | Trust check failed, the authz broker did not allow the call (`not authorized: <reason>`), or agent invocation raised |
| `-32429` | Rate limit exceeded (non-standard code used by this bridge) |

### Elevated trust over MCP

For `elevated` agents (`example-builder`), the caller **must** present a key listed in
`ELEVATED_API_KEYS`, else:

```json
{ "jsonrpc":"2.0","id":3,
  "error":{ "code":-32603,
    "message":"agent example-builder requires elevated trust; the presented API key is not authorised for elevated-trust agents" } }
```

```bash
curl -s -X POST http://localhost:8100/mcp \
  -H "X-API-Key: <elevated-key>" -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":4,"method":"tools/call",
       "params":{"name":"example-builder",
                 "arguments":{"prompt":"Implement the parser","caller_id":"mcp-demo"}}}'
```

---

## Audit events

Each invocation the gateway starts sends best-effort audit events (start / complete / failed / error)
to an external HTTP sink (default `http://localhost:8085/events`, override with
`A2A_AUDIT_EVENT_ROUTER_URL`). Refused calls and page reads send none. Audit failures are logged but **never** block or fail an
invocation. Each event is a JSON object with top-level `category` (`external`), `type`
(`agent_invoked`, `agent_completed` or `agent_failed`), `source` (`a2a-gateway`),
`timestamp`, `correlation_id` (the job id) and `payload`. The `payload` carries
`gateway_category`, `event` (`invoke_start`, `invoke_complete`, `invoke_failed` or
`invoke_error`), `agent_id`, `caller_id`, `caller_type` and `channel` (`rest` or `mcp`),
`job_id` and `trust_level`, plus `prompt_len` on start, `success`/`return_code` on
completion and `error` (the exception text, cut to 4096 characters) on an unhandled error, plus `error_id` (the
reference id the caller saw) on the `rest` channel. Any HTTP endpoint accepting a JSON body can
be the sink;
[`bulletproof-event-router`](https://github.com/BulletproofSoftwareAI/bulletproof-event-router)
is one optional example.

## License

Apache-2.0 © 2026 bulletproofsoftware-ai. See [LICENSE](../LICENSE) and [NOTICE](../NOTICE).
