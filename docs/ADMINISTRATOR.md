# Administrator Guide — bulletproof-a2a-gateway

Operational reference for running, configuring, and securing the gateway.

## Configuration (environment variables)

The gateway is env-driven. Started with `python -m src`, it loads `./.env` when that file
exists; variables already in the process environment take precedence. Started with
`uvicorn src.main:app`, `.env` is not loaded by the app — export the vars into the process
environment (see [INSTALL.md](INSTALL.md)). `deploy/run-gateway.sh` does that for you: it
sources `A2A_GATEWAY_ENV_FILE` (default `$A2A_GATEWAY_DIR/.env`, mode 600 or 400) before it
starts uvicorn (see [`deploy/README.md`](../deploy/README.md)).

| Variable | Default | Used by | Purpose |
|----------|---------|---------|---------|
| `API_KEYS` | *(empty)* | `src/auth.py` | **Required.** Comma-separated API keys callers present via `X-API-Key`. With none set, every authenticated route returns `500 No API keys configured on server`. |
| `ELEVATED_API_KEYS` | *(empty)* | `src/auth.py` | Comma-separated list of API keys authorised for `trust_level: elevated` agents; a subset of `API_KEYS`. Empty means **no key** may invoke an elevated agent. |
| `HOST` | `0.0.0.0` | `src/__main__.py` | Bind address for `python -m src` (with plain `uvicorn`, pass `--host`). |
| `PORT` | `8100` | `src/__main__.py` | Listen port for `python -m src` (with plain `uvicorn`, pass `--port`); must be 1-65535. The Dockerfile exposes and serves on 8100. |
| `RATE_LIMIT_RPM` | `60` | `src/rate_limiter.py` | Per-caller requests per minute. Read at import; restart to change. Non-numeric or `< 1` values log a warning and fall back to 60. |
| `RATE_LIMIT_KEY_RPM` | 5 x `RATE_LIMIT_RPM` (300) | `src/rate_limiter.py` | Requests per minute per API key, whatever `caller_id` it names. Read at import; restart to change. Invalid values log a warning and fall back to the default. |
| `A2A_REGISTRY_PATH` | `registry/capabilities.yaml` | `src/agents.py` | Override the agent registry file location. |
| `A2A_INVOKER_EXECUTOR` | `subprocess` | `src/invoker.py` | Which executor runs an agent: `subprocess` or `echo`. |
| `A2A_INVOKER_TEMPLATE` | *(empty)* | `src/invoker.py` | **Required for `subprocess`.** The command line that runs an agent. See [Agent execution model](#agent-execution-model). |
| `A2A_INVOKER_TIMEOUT_S` | `300` | `src/invoker.py` | Seconds before a `subprocess` invocation is killed (custom executors are not timed). Invalid values fall back to 300. |
| `A2A_INVOKER_CWD` | *(unset)* | `src/invoker.py` | Working directory for the agent process. Unset: the gateway's directory, unless that directory holds the gateway's env file, in which case `$HOME`. |
| `A2A_AUDIT_EVENT_ROUTER_URL` | `http://localhost:8085/events` | `src/audit.py` | Where audit events are POSTed. |
| `A2A_AUDIT_EVENT_ROUTER_TOKEN` | *(empty)* | `src/audit.py` | Sent to the sink as `Authorization: Bearer`. Required by bulletproof-event-router, which rejects unauthenticated events (401). Never logged or passed to agents. |
| `A2A_AUDIT_TIMEOUT_S` | `1.5` | `src/audit.py` | Audit HTTP timeout (seconds). Best-effort; failures never block invokes. |
| `AAB_URL` | *(unset)* | `src/authz.py`, `src/web_read.py` | bulletproof-authz-broker base URL. Set, every invoke is authorized by the broker ([Authorization](#authorization-aab)). |
| `AAB_NODE_ID` | *(unset)* | `src/authz.py`, `src/web_read.py` | The broker's node id (`did:key`), whose signature the gateway trusts. Needed with `AAB_URL`. |
| `AAB_PEP_TOKEN` | *(unset)* | `src/authz.py`, `src/web_read.py` | The gateway's token for the broker (role `pep`). Needed with `AAB_URL`. Never passed to agents. |
| `AAB_TIMEOUT_S` | `1.0` for invokes, `0.5` for page reads | `src/authz.py`, `src/web_read.py` | Broker timeout (seconds). Set, it applies to both. |
| `AAB_A2A_CLASSIFICATION` | `internal` | `src/authz.py` | Resource classification for invokes of agents with no `classification` in the registry. |
| `AAB_A2A_REACH` | `internal` | `src/authz.py` | The reach the broker evaluates for invokes. |
| `AAB_REQUIRED` | *(unset)* | `src/authz.py` | `1` refuses every invoke while `AAB_URL` is unset. |
| `AAB_OUTAGE_JOURNAL` | *(unset)* | `src/web_read.py` | File that broker outages seen by page reads are appended to. Unset: in memory only. |
| `AAB_WEB_CONVERTER_URL` | *(unset)* | `src/web_read.py` | bulletproof-markdown-for-agents base URL for [page reads](#page-reads-post-apiv1webread). Unset, the route answers `503`. |
| `AAB_WEB_ALLOWED_PORTS` | `80,443` | `src/web_read.py` | Ports a page URL may use. |
| `AAB_WEB_MAX_BYTES` | `5000000` | `src/web_read.py` | Largest converter answer accepted. |
| `AAB_WEB_TIMEOUT_S` | `30` | `src/web_read.py` | Converter timeout (seconds). |

### Generating API keys

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(32))"
```

Set multiple keys by comma-separating: `API_KEYS=key1,key2,key3`. Keys are trimmed of
whitespace on load. There is no per-key *identity*, and scoping is limited to the trust-level
mechanism below — any valid key can invoke any `standard` agent, and only keys also listed in
`ELEVATED_API_KEYS` can invoke an `elevated` one.

## Managing the agent registry

`registry/capabilities.yaml` is the **source of truth**. To add, remove, or change an agent,
edit the YAML and **restart** the gateway (the registry loads once at import time in
`src/agents.py`). Do not edit `src/agents.py` for registry changes.

Each agent entry supports:

| Key | Type | Default | Meaning |
|-----|------|---------|---------|
| `agent_id` | string | — | The identifier callers use. Substituted into `{agent_id}` in the invoker template. |
| `description` | string | — | Human-readable; surfaced in discovery + MCP `tools/list`. |
| `externally_callable` | bool | `true` | If `false`, the agent is **skipped** at load and is unreachable. This is the outside-world allowlist. Only a YAML boolean (`true`/`false`, unquoted) is accepted; any other value (`"false"`, `0`, `"no"`) fails at startup. |
| `trust_level` | `standard`\|`elevated` | `standard` | `elevated` additionally requires the caller's key to be listed in `ELEVATED_API_KEYS`. Any other value (including `Elevated` or a trailing space) fails at startup. |
| `capabilities` | list | **required** | The task types the agent serves (`code_review`, `threat_modeling`). Published on the **public** agent card and matched by callers with an **exact string comparison**, so treat it as a controlled vocabulary and reuse terms across agents. A missing or empty list **fails at startup** — see below. |
| `allowed_tools` | list | `[]` | Advisory metadata: the tools the agent reaches for. Published on the **authenticated** `GET /api/v1/agents` only, never on the public card. **Not enforced by the gateway** — enforcement belongs to your agent runtime. |
| `max_tokens` | int | `16384` | Advisory budget surfaced in discovery/MCP annotations. |

The shipped `registry/capabilities.yaml` contains **three example entries** to be replaced with
your own agents. For Claude Code deployment, `registry/capabilities.conductor.yaml` is an
auto-generated registry containing **36 plugin-qualified conductor agents** (17 from conductor-dev,
19 from conductor-kernel, with 7 marked elevated for mutation). Load it by setting
`A2A_REGISTRY_PATH=registry/capabilities.conductor.yaml`. It is the only shipped conductor
registry; [`examples/README.md`](../examples/README.md) covers the matching invoker template.

## Trust levels

- **standard** — invocable by any caller with a valid `X-API-Key`.
- **elevated** — additionally requires the caller's key to appear in `ELEVATED_API_KEYS`.

Enforced on **both** paths: REST returns `403`, MCP returns JSON-RPC `-32603`. Put any agent
that writes files or mutates state behind `elevated`. Trust is read from the presented
credential, so it *is* authorization: a caller-supplied `X-Trust-Level` header is never read,
and forging `X-Trust-Level: elevated` does not elevate anything. With `ELEVATED_API_KEYS`
empty, elevated agents are registered and discoverable but invocable by nobody.

## Authorization (AAB)

Setup steps and an example call: [POLICY-ENFORCEMENT.md](POLICY-ENFORCEMENT.md).

The API key says a caller may talk to the gateway; it does not say what an
agent may do, on whose behalf. Set `AAB_URL`, `AAB_NODE_ID` and
`AAB_PEP_TOKEN` and the gateway becomes a policy enforcement point for the
[bulletproof-authz-broker](https://github.com/BulletproofSoftwareAI/bulletproof-authz-broker)
control plane (`src/authz.py`):

- Every invoke, REST and MCP, blocks on `POST /v1/decide` for
  `a2a.invoke:invoke` on `agent:<agent_id>` before a job is created. The
  existing trust-level check still runs first.
- Callers send `X-AAB-Principal` (base64url JSON: `agent_class`,
  `agent_version`, `agent_instance`, `identity` with its proof) and, when
  acting for another agent, `X-AAB-Delegation` (base64url JSON list of
  `{agent_instance, decision_id}` links). No principal: `401`.
- The gateway acts only on a decision whose Ed25519 signature verifies
  against `AAB_NODE_ID` and which echoes this exact call (principal, chain,
  action, resource, surface), unexpired. Anything else is denied. A decision
  that carries obligations (a brokered credential) is denied: the gateway
  will not hand a secret to an agent process.
- `deny` and `escalate` answer `403` with the reason (and `escalation_id` to
  retry with once a human approves). AAB unreachable: `503`, fail closed; the
  outage is reported to AAB once it answers again.
- On allow, the invoked agent receives `AAB_DELEGATION_CHAIN` (JSON): its
  caller's chain plus this hop, so the agent's own calls are bounded by its
  caller's authority. A value of that variable in the gateway's environment is
  never passed on, and `AAB_PEP_TOKEN` is in `GATEWAY_SECRET_ENV`.
- `AAB_REQUIRED=1` refuses every invoke while `AAB_URL` is unset.
- A registry entry's optional `classification` is the resource classification
  evaluated for invokes of that agent.

`tests/test_authz.py` includes a routing test: every route must be classified
as invoking, brokered (the page-read route below) or read-only, and no invoking
route runs an agent on a deny.

## Page reads (`POST /api/v1/web/read`)

An agent reads a web page through the gateway with the broker's web adapter,
`aab.pep.web.WebAdapter` from bulletproof-authz-broker (a pinned dependency,
`src/web_read.py`). The route needs `AAB_URL`, `AAB_NODE_ID`, `AAB_PEP_TOKEN`
and `AAB_WEB_CONVERTER_URL`, the base URL of a
[bulletproof-markdown-for-agents](https://github.com/BulletproofSoftwareAI/bulletproof-markdown-for-agents)
converter. Without any of them it answers `503` and fetches nothing, whatever
`AAB_REQUIRED` says.

Request: `X-API-Key`, the caller's `X-AAB-Principal` (and `X-AAB-Delegation`
when it acts for another agent), and the body `{"url": "...", "caller_id": "..."}`
(rate-limited by API key and `caller_id`, like invokes).

1. The route refuses, before the broker is asked or the URL is logged, a URL
   that carries credentials (`user:password@`), is not http(s), has no host,
   has a port that is not a number from 1 to 65535 or contains control
   characters (`403` `address`, no `decision_id`).
2. The broker decides `web.read:get` on the URL with reach `web:<host>`, so the
   agent class needs that capability and the host in its grant (for example
   reach `web:docs.example.com` or `web:*.example.com`). Anything but a signed,
   verified allow for this exact request is refused; so is an allow that
   carries an obligation. The broker is told the URL as
   `scheme://host[:port]/path`: a query string becomes `?[redacted]` and a
   fragment is dropped, so a token in a query string never reaches the
   broker's decision ledger. The path is recorded as given, so do not put a
   secret in it. The decision therefore covers the page at that path whatever
   its query. A URL whose recorded form would be over 2048 characters (a
   short query grows to `?[redacted]`) is refused (`422` `request`) rather
   than cut. A caller whose principal proof binds the request digest binds
   this recorded form, not the URL it sent.
3. The adapter refuses, before any fetch, a URL that is not http(s), carries
   credentials, uses a port outside `AAB_WEB_ALLOWED_PORTS`, or names or
   resolves to an address that is not public.
4. It fetches the page through the converter's `GET /md?url=` (the converter
   gets the whole URL, query included: it has to fetch it; since its 1.2.1
   its own logs show the URL without the query string, before that in full)
   and refuses a
   page the converter blocked (`403` with `X-Injection-Blocked`), any other
   converter error, and an answer over `AAB_WEB_MAX_BYTES`.
5. It refuses content that is not inside one intact, nonced
   `<untrusted-web-content id="...">` envelope. Run the converter with
   `INJECTION_ENVELOPE=on` (its default), or every read is refused, and with
   `INJECTION_DETECTION=on` (its default), or pages are framed but not
   scanned; the gateway checks the envelope, and cannot tell which settings
   produced it. The converter never treats a `/md?url=` read (path mode) as
   from a trusted host; keep `INJECTION_TRUSTED_HOSTS` empty anyway, as its
   docs advise.
6. The route returns the envelope and what is inside it, nothing else. The
   converter puts the page's own `<title>` and meta description in YAML
   frontmatter before the envelope; that is text the page chose, so the route
   drops the frontmatter. `flagged` carries the one key of it the adapter
   reads (`untrusted: true`).

**Observe mode.** The broker answers `allow` to every read by an agent class
whose policy mode is `observe`, and records what it would have decided
(`would_be`). The broker's starter policy puts every agent in observe mode, and
`aab enroll` enrolls new agents in it. So until an agent class is switched to
`mode: enforce` in the broker's policy, its host grants (`web:<host>` reach)
refuse nothing: the broker allows a read of any host. What still refuses in
observe mode: an identity that does not verify, is not bound to the agent class
or belongs to no enrolled class; a frozen agent; a forged delegation chain; and
this route's and the adapter's own checks (URL form, address, envelope), which
do not depend on the broker's mode.

Answers:

| Status | `detail.refused` | When |
|---|---|---|
| `200` | — | The page, still framed: `content` (the envelope and its content, nothing outside it), `url`, `nonce`, `flagged` (the converter marked it `untrusted: true`), `content_id`, `content_sha256` (of the converter's whole answer, frontmatter included: the value the broker's `web.read` observation records), `decision_id` |
| `403` | `policy` | The broker denied the read, or its decision failed verification |
| `403` | `escalated` | The broker escalated the read to a human (`escalation_id`) |
| `403` | `address` | The URL carries credentials, is not http(s), has no host, has a port that is not a number from 1 to 65535 or contains control characters (refused before the broker is asked, no `decision_id`); or, after an allow, the address or allowed-port check refused it |
| `403` | `obligation` | Allowed, but the decision carries an obligation |
| `502` | `content` | The converter blocked the page, failed, sent too much, or sent content without an intact envelope |
| `503` | `broker_unavailable` / `not_configured` | The broker did not answer (fail closed), or a setting is missing or invalid |
| `503` | `busy` | 8 page reads are already running; retry shortly |
| `400` / `401` | — | The principal or chain does not match the broker's decision contract, or is missing |
| `401` / `403` | — | No `X-API-Key`, or a key that is not configured (checked first) |
| `422` | — / `request` | The body is invalid, including a URL over 2048 characters; or (`refused: request`) a URL whose recorded form, its query as `?[redacted]`, is over 2048 characters. The adapter caps the resource it sends the broker at 2048 characters, so such a URL is refused rather than fetched under a decision about part of it |
| `429` | — | The `caller_id` is over `RATE_LIMIT_RPM`, or the API key over `RATE_LIMIT_KEY_RPM` |

One broker client serves every page read of the process, so a broker outage
is journaled across requests (in memory, and appended to `AAB_OUTAGE_JOURNAL`
when that is set), reported to the broker's `/v1/outages` once it answers
again, and shown by `/health` (`authz_broker` `degraded`, "page reads
denied"). As for invokes, the check stays `degraded` until the next decision the
broker answers. At most 8 page reads run at once; a read over that bound is
refused with `503` `busy`, not queued.

While the broker answers, it records each decision, with the URL in the
recorded form above, and what the adapter saw: a `web.read` observation (the
host, content id, hash, size and `flagged`), or `web.read.blocked` /
`web.read.failed` (the stage, a reason or a status), none of which holds the
URL. The gateway's own log lines name the agent class and the refusal, never
the URL, and httpx's INFO `HTTP Request:` lines show request URLs without
userinfo, query string or fragment, and without the server's reason phrase
(a filter on the `httpx` logger, installed when `src/web_read.py` loads, which
`src/main.py` always does). The same module cuts httpcore's DEBUG trace
records down to their event name (`connect_tcp.started`) and, for a failure,
the exception's type (a filter on each logger httpcore emits on, whatever
their level), because they would otherwise hold whole response headers (a
converter redirect's `Location` can repeat the page URL) and exception text
that can quote what the converter sent. This covers the gateway's records
only: the converter logs the URLs it fetches (since its 1.2.1 with the query as
`?[redacted]`). The page is data: the gateway does not read instructions from it, and the envelope is
there so the agent that receives it can tell the page apart from its own
instructions. `tests/test_web_read.py` has a case for each refusal in the
table, against the real adapter, a mock broker that signs like the broker
and a mock converter.

## Rate limiting

`src/rate_limiter.py` is an in-memory sliding-window limiter. Each request counts
against its `caller_id` (`RATE_LIMIT_RPM` requests per 60 s) and against its API key
(`RATE_LIMIT_KEY_RPM`, by default five times that number). Because state is in-process:

- Limits are **per replica**, not global. Behind a load balancer, effective limits scale with
  replica count.
- State resets on restart.
- Callers that share an API key share its limit; raise `RATE_LIMIT_KEY_RPM` if the default is too low for them together.
- A caller that omits/reuses `caller_id` shares a bucket. Callers should send a stable, unique
  `caller_id`.

## Audit / observability

Audit events are POSTed to `A2A_AUDIT_EVENT_ROUTER_URL`. Any HTTP endpoint that accepts a JSON
body works; [bulletproof-event-router](https://github.com/BulletproofSoftwareAI/bulletproof-event-router)
is one such sink. Emission is best-effort with a 1.5 s timeout; failures are logged at WARNING
and never affect invocations. With no sink reachable, audit events are effectively dropped
(with warnings in the gateway log).

Events carry the caller id, agent id, job id, trust level, and prompt *length* — not prompt
content.

Application logs go to stderr at INFO (`logging.basicConfig` in `src/main.py`). An unexpected
executor exception is logged here with a reference id; the caller sees only that id, never the
exception text, so search the log for the id a caller reports. Every logger in `src/`
(`src.main`, `src.adapters.mcp_bridge`, `src.invoker`, `src.audit`, `src.agents`,
`src.authz`, `src.rate_limiter`, `src.web_read`) renders every record as one line: a traceback is folded into
the message with `\n` between its lines, and CR, LF, tab and every other non-printable
character (NEL, U+2028, VT, FF, ANSI escapes, lone surrogates) is escaped, so exception text,
an agent's stderr or the audit sink's response body cannot forge a log entry
(`src/log_safety.py`). The filter is on each logger, not on a handler, so it holds whatever
handlers the host process installs. A record whose message cannot be formatted (a
template that does not match its arguments, an argument whose `repr` raises) is logged as one
line naming the error and the template, and a record whose traceback cannot be formatted as
one line naming the error. The log call does not raise, as with the standard library, with
the same one exception: a `KeyboardInterrupt`, `SystemExit` or `GeneratorExit` raised while
rendering the record propagates, so it is never swallowed. Records from other libraries
(uvicorn, httpx, httpcore) do not get this single-line filter; httpx's request lines and
httpcore's trace get the filters described under
[page reads](#page-reads-post-apiv1webread).

## Agent execution model

The gateway is agent-runtime agnostic. An **executor** turns a request into an invocation,
selected with `A2A_INVOKER_EXECUTOR`:

- **`subprocess`** (default) — renders `A2A_INVOKER_TEMPLATE` and runs it as an async
  subprocess with an `A2A_INVOKER_TIMEOUT_S` (default 300 s) timeout.
- **`echo`** — returns the rendered prompt without executing anything. Use it to smoke-test
  auth, rate limiting, discovery, and the MCP bridge before an agent runtime exists.

`A2A_INVOKER_TEMPLATE` is a command line containing any of `{agent_id}`, `{prompt}`, and
`{context}`:

```bash
A2A_INVOKER_TEMPLATE='my-agent-cli --name {agent_id} --prompt {prompt}'
```

The template is tokenised with `shlex.split` **before** substitution and executed via
`create_subprocess_exec`, never through a shell — a prompt cannot inject extra arguments.
Omitting `{prompt}` writes the prompt to the command's stdin instead.

See [`examples/README.md`](../examples/README.md) for worked configurations, including the
Claude Code conductor agents and how to register a custom executor in Python.

Operational implications:

- Whatever binary your template names **must be installed and on `PATH`** in the gateway's
  runtime environment. The Docker image contains only the gateway.
- Each invocation spawns a subprocess — concurrency and host resources bound throughput.
- Timeouts return a `failed` job / MCP error.

## Security posture

- **Non-root container.** The image runs as `appuser` (uid 10001).
- **Least-privilege CI.** GitHub Actions workflow uses `permissions: contents: read` and pins
  actions to commit SHAs.
- **No secrets in the tree.** `gitleaks` scan is clean (see [scan/scan-report.md](scan/scan-report.md)).
- **Bring your own transport security.** The gateway speaks plain HTTP; terminate TLS at a
  reverse proxy / ingress in production. API keys are bearer-equivalent — protect them in
  transit and at rest.

## Design limits

These are properties of the current design, not defects awaiting a fix. Plan around them:

1. **Jobs are in-memory and single-process.** No persistence, no cross-replica sharing. A
   restart loses in-flight and completed job records.
2. **Rate-limit state is per-process.** Behind a load balancer the effective limit is
   the configured limit × replicas. Enforce a global limit at the ingress if you need one.
3. **`caller_id` is self-asserted.** It identifies a caller for rate-limiting and audit
   correlation; it is not authenticated. The limit per API key holds whatever it says.
4. **API keys are coarsely scoped.** Scoping is one bit wide: any valid key reaches any
   `standard` agent, and any key listed in `ELEVATED_API_KEYS` reaches *every* `elevated`
   agent. There is no per-agent scoping, no expiry, and no revocation list beyond editing the
   two variables and restarting. For rights per agent and proofs that expire, use the
   authorization broker ([POLICY-ENFORCEMENT.md](POLICY-ENFORCEMENT.md)); the gateway has no other way.
5. **`allowed_tools` is advisory, and it is not public.** The gateway publishes it on the
   authenticated `GET /api/v1/agents` but does not enforce it; your agent runtime must. It is
   kept off `GET /.well-known/agent.json`, which takes no authentication, because the tool list
   is what tells an unauthenticated reader which agents can execute commands or write files.
6. **`capabilities` is required and matched exactly.** Callers filter discovery with a literal
   string comparison against this list. A registry that omits it does not start — an empty list
   would make an agent match *no* filter rather than every filter, which fails silently at the
   caller instead of loudly at the operator.
7. **Job results are readable by any valid key** that knows the job id (UUID4).

The registry, the rate limits and the audit settings are read once at import; the invoker
settings and the API keys are read from the environment on each call. A process's environment
is fixed when it starts, so **restart the gateway** after changing any of them.

## License

Apache-2.0 © 2026 bulletproofsoftware-ai. See [LICENSE](../LICENSE) and [NOTICE](../NOTICE).
