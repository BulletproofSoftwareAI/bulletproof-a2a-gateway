# Security Policy

## Reporting a vulnerability

Report vulnerabilities through
[GitHub Security Advisories](https://github.com/BulletproofSoftwareAI/bulletproof-a2a-gateway/security/advisories/new)
rather than a public issue. Please include a description, reproduction steps,
and the impact you believe it has. We aim to acknowledge within 5 business days.

Do not include live credentials in a report.

## Supported versions

The `main` branch receives security fixes. Older tags do not.

## What this service does

The gateway accepts an HTTP request and, on the strength of that request, runs a
command on the host. That makes it a privileged component. The controls below
are the ones it actually implements — read them before exposing it.

### Authentication

Every route except `/health` and `/.well-known/agent.json` requires a valid
`X-API-Key`. Keys come from the comma-separated `API_KEYS` environment
variable. FastAPI's own `/docs`, `/redoc` and `/openapi.json` routes, which
would be unauthenticated, are switched off.

- With `API_KEYS` unset, authenticated routes return **500, not 200** — the
  service fails closed rather than opening up.
- Keys are compared for exact membership. There is no key hierarchy and no
  expiry; the one scoping dimension is `ELEVATED_API_KEYS`, described below.
- Rotate by changing `API_KEYS` and restarting.

### Trust levels

Each registry entry declares `trust_level`:

- `standard` — any caller with a valid API key may invoke it.
- `elevated` — additionally requires that the presented key appear in the
  comma-separated `ELEVATED_API_KEYS` variable, a subset of `API_KEYS`.

Enforced identically on the REST invoke path and the MCP `tools/call` path.

#### How tiers are assigned

Tiers are assigned by an agent's **purpose**, not by the tools it declares.
`elevated` marks the agents whose job is to mutate a project or its secrets
(`conductor-dev`: builder, database, devops, project-setup, refactor;
`conductor-kernel`: recovery-engine, secrets-lifecycle); everything else,
including agents that review, test, design or document, is `standard`. In the
shipped registry that is 7 elevated entries and 29 standard.

This is a deliberate choice, and it has a consequence worth stating plainly:
every one of the 29 standard entries declares `Bash`, `Write` or `Edit` in
`allowed_tools`, because a reviewer that cannot run the tests or a QA agent
that cannot write a report is useless.
Tiering by declared capability instead would move all 36 entries to
`elevated` and leave a standard key with nothing it could reach, so the
two-key gradient would bound nothing.

So read the tier as an **authorisation gradient**, not a sandbox: a standard
key is a statement about which agents a caller may *ask for*, not a guarantee
about what those agents can *do*. `allowed_tools` is advisory metadata (see
Known limitations); the gateway never enforces it, and the runtime the invoker
points at is the only thing that constrains what an agent actually touches.
Operators who need a hard boundary should put it there (a restricted agent
definition, a sandboxed working directory, a runtime tool allowlist) rather
than expecting the trust tier to supply one.

#### What the gateway keeps from agents

The keys that define the tiers are not handed to the agents they govern. The
subprocess executor removes `API_KEYS`, `ELEVATED_API_KEYS`,
`A2A_AUDIT_EVENT_ROUTER_TOKEN`, `A2A_GATEWAY_ENV_FILE` and `AAB_PEP_TOKEN` from every agent
process's environment (`GATEWAY_SECRET_ENV` in `src/invoker.py`); everything
else is inherited. Without this, a standard-key caller could ask a standard
agent to print its environment and read the elevated keys from the result.

The agent's working directory is `A2A_INVOKER_CWD` when set. When it is unset
and the gateway's directory holds its env file, the agent starts in `$HOME`
instead of beside that file.

This is not a file-system boundary. The agent runs as the same user as the
gateway, so an agent with a shell or file-read tool can still open a mode-600
env file by its full path, wherever it is kept. To close that, supply the keys
from the service manager or a secrets tool rather than a file, or run agents
as a different user or in a sandbox. Custom executors registered in
`EXECUTORS` build their own processes and must apply `child_env()` themselves.

Trust is derived from the credential, never from the request. The gateway does
not read an `X-Trust-Level` header anywhere: a key absent from
`ELEVATED_API_KEYS` is standard trust however the request is decorated, and a
forged `X-Trust-Level: elevated` is still rejected with `403` (covered by
`tests/test_auth.py::TestTrustLevel::test_elevated_agent_rejected_even_with_forged_trust_header`).
With `ELEVATED_API_KEYS` unset, no key reaches an elevated agent — the same
fail-closed default as `API_KEYS`. Because authorization is per key, rotate an
agent's reachability by moving keys in and out of that list rather than by
terminating it in front of the gateway.

### Command injection

`A2A_INVOKER_TEMPLATE` is tokenised with `shlex.split` **before** `{agent_id}`,
`{prompt}`, and `{context}` are substituted, and the result is passed to
`create_subprocess_exec` — never to a shell. A prompt containing spaces,
quotes, `;`, `$(...)`, or backticks is therefore always exactly one argument
and cannot introduce another. `tests/test_invoker.py` covers this directly.

Substitution is single-pass, so a value is never rescanned for further
placeholders: a prompt containing the literal text `{context}` is passed
through unchanged rather than expanded.

Two things remain the operator's responsibility:

- **Don't wrap the template in a shell.** A template like
  `sh -c '... {prompt}'` reintroduces every risk the design removes.
- **Terminate your flags with `--`** when the prompt is positional, so a prompt
  beginning with a dash is treated as data rather than an option by the target
  program:

  ```bash
  A2A_INVOKER_TEMPLATE='my-agent-cli --name {agent_id} -- {prompt}'
  ```

  Without it, a caller can steer the invoked program's own flags. The gateway
  cannot do this for you — only the template author knows where that
  program's options end.

### Rate limiting

`RATE_LIMIT_RPM` (default 60) caps requests per `caller_id` per minute. The
window is in-process, so with multiple workers the effective limit is
per-worker. `caller_id` is caller-supplied and unauthenticated, so treat the
limiter as protection against runaway clients, not against a determined
attacker — for that, rate-limit at the ingress.

### Audit

Every invocation start, and every end of one (`invoke_complete`, `invoke_failed` or
`invoke_error`), POSTs one JSON event to `A2A_AUDIT_EVENT_ROUTER_URL`. The body always
encodes as strict JSON in UTF-8, whatever the executor returned or raised (since 1.2.10;
1.2.9 still dropped the event when `return_code` was an int too long to write as text).
An executor's `return_code` is accepted only from -2^63 to 2^63 - 1 (a signed 64-bit
integer) or `null`; any other value is refused as a wrongly typed result: the REST job
ends `failed` with the generic error
`agent invocation failed (reference <id>); the detail is in the gateway log` and an
`invoke_failed` event (`return_code` -1), and MCP answers a result with `isError: true`.
Any int in an event that Python cannot write as text (more digits than
`sys.get_int_max_str_digits()`, 4300 by default) is sent as
`"<int too large for text: N bits>"`. The one end that is not sent: an invocation closed by `GeneratorExit` when no event loop
is running (the job state is still set). Emission is best-effort and never blocks an
invocation, which means **an attacker who can reach the sink can suppress
audit records without stopping traffic**. Send audit to a sink you control, on
a network path the caller cannot influence.

Events contain the caller id, agent id, job id, trust level, and prompt
*length* — not prompt content.

### Deployment expectations

- Terminate TLS in front of the gateway; it speaks plain HTTP.
- Do not expose it directly to the internet. It is designed to sit on a trusted
  network behind an authenticating proxy.
- Run it as a non-root user. The bundled `Dockerfile` runs as uid 10001.
- Jobs and rate-limit state are in-memory: they are lost on restart and are not
  shared across replicas.
- Job results are retained in memory for the process lifetime and are readable
  by any valid API key that knows the job id. Job ids are UUID4.

## Known limitations

These are design limits, not planned work:

- No per-key scoping, expiry, or revocation list.
- No persistence for jobs or rate-limit state.
- `caller_id` is self-asserted.
- Rate-limiter state keeps one entry per distinct `caller_id` for the process
  lifetime; an authenticated caller that keeps changing `caller_id` grows
  memory.
- The `allowed_tools` field in the registry is advisory metadata published in
  discovery responses; the gateway does not enforce it. Enforcement belongs to
  the agent runtime you point the invoker at. Trust tiers are assigned by
  purpose, not by these tool lists (see "How tiers are assigned" above), so a
  `standard` agent may still hold mutating tools.
- Cancelling an invocation (for example a gateway shutdown) ends the job
  `failed` but does not kill the `subprocess` executor's child process: the
  agent command keeps running, and the `A2A_INVOKER_TIMEOUT_S` kill no longer
  applies to it.

Also found in the final release review and not fixed in this release:

- A REST invoke body whose `prompt`, `context` or `caller_id` is a non-finite
  JSON number (`NaN`, `Infinity`, or a value such as `1e400`) is answered with
  HTTP 500 instead of 422; no job or audit event is created.
- A JSON number of more than 4300 digits anywhere in a request body is refused
  as unparseable: MCP answers `-32700` and REST `400`, with no job or audit event.
- The test suite checks the `caller_id` recorded on MCP `invoke_start` and on its
  complete, failed and raised closing events, and on the REST raised
  `invoke_error`. It does not check the `caller_id` on the cancelled or
  interrupted `invoke_error` of either channel, on REST `invoke_start`,
  `invoke_complete` or `invoke_failed`, or that a caller's letter case,
  surrounding whitespace and CR/LF are kept, so a regression there would pass CI.
  The released code records the caller exactly on every event of both channels.
