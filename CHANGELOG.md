# Changelog

All notable changes to `bulletproof-a2a-gateway` are recorded here. The project follows
[Semantic Versioning](https://semver.org/). The version has one source,
`src/__init__.py` (`__version__`); `/health`, the A2A agent card and the MCP `serverInfo` all
report it.

## 1.5.1 — 2027-01-01 — the Compose setup starts a current image

Patch: the program is the same as 1.5.0 except for its version number. No setting and no dependency changes.

- **`compose.yaml` starts the 1.5.0 image.** In the 1.5.0 tag it still starts 1.4.1, which ignores `RATE_LIMIT_KEY_RPM` without a
  message: there, one key has no limit across its `caller_id`s, and cancelling does not stop a running command. The limit per
  key applies as soon as 1.5.0 or later runs, 300 requests a minute with the defaults; set `RATE_LIMIT_KEY_RPM` in `.env` first if
  one key needs more.
- **Each release attaches a compose file that starts exactly that release**,
  `bulletproof-a2a-gateway-docker-compose.yml`, pinned by digest and listed in the checksum file. The `compose.yaml` inside
  a tag names the release before it.
- **To do for an existing Compose install:** start 1.5.1 with the attached file. The commands are in docs/INSTALL.md under
  "Docker Compose"; they replace `compose.yaml`, so carry over your own changes to that file. `.env` stays.
- **To go back to 1.5.0:** see docs/INSTALL.md, "Go back to the release before". Don't use the `compose.yaml` of the 1.5.0 tag for
  this: it starts 1.4.1, without the limit per key.

## 1.5.0 — 2027-01-01 — a rate limit per API key, and cancelled commands stop

Minor: one new setting, `RATE_LIMIT_KEY_RPM` (#43). No runtime dependency changes. **Before you
upgrade:** if one key sends more than five times `RATE_LIMIT_RPM` a minute under several `caller_id`s
(300 with the defaults), set `RATE_LIMIT_KEY_RPM` higher.

- **The rate limit now also counts per API key.** `caller_id` is self-declared, so changing it
  used to give a fresh limit; one key with changing `caller_id`s is now bounded. The new setting
  `RATE_LIMIT_KEY_RPM` is the limit per key. Its default is five times `RATE_LIMIT_RPM`, so 300
  requests a minute with the defaults. The agent card names both limits
  (`requests_per_minute`, `requests_per_minute_per_key`).
- The rate limiter forgets callers that have been quiet for a minute and remembers at most 10000;
  before, it kept every `caller_id` until restart.
- **Cancelling a `subprocess` invocation stops the agent command.** Before, a cancelled command
  kept running, also when uvicorn's `--timeout-graceful-shutdown` ran out after a `SIGTERM`. As
  with a timeout, only the command itself is killed, not what it started. Unchanged: Ctrl-C and a
  signal to the gateway's process group reach the command; a `SIGTERM` to the gateway alone waits
  for it; a `SIGKILL` to the gateway alone leaves it running. See SECURITY.md.
- A REST body whose text fields hold `NaN`, `Infinity` or a number such as `1e400` is answered with
  `422`, not `500`.
- SECURITY.md says that key rights and expiry come only from bulletproof-authz-broker.
- Tests check the recorded `caller_id` on every audit event of both channels, kept exactly as sent.
- **New overview picture, briefing and slide deck.** They describe 1.4.1 (before: 1.2.15). The video is still the one for 1.2.15.
- New page `docs/POLICY-ENFORCEMENT.md`: how to have every invoke, REST and MCP, decided by
  bulletproof-authz-broker, with an example call and what is not covered. The enforcement itself is
  not new and has not changed.
- Tests: the pinned `aab-principal-v1` vectors now also run on REST and on MCP with the broker's own
  code behind the gateway instead of a stand-in.

## 1.4.1 — 2026-12-21 — page-read security fixes

Patch: two security fixes to `POST /api/v1/web/read` (#33), and its docs (README and
docs/ADMINISTRATOR.md, including observe mode). No dependency or setting changes; other
routes' API behaviour is unchanged (the httpx and httpcore log filters apply to every
outbound request's log lines).

### Security

- **Page reads return nothing from the page outside the envelope.** In 1.4.0,
  `POST /api/v1/web/read` returned the converter's whole answer, whose YAML frontmatter (the
  page's own `<title>` and meta description, text the page chose) sits before the
  `<untrusted-web-content>` envelope, so page text reached the agent unframed. `content` is now
  the envelope and its content only; `flagged` still carries `untrusted: true`.
  `content_sha256` is unchanged (the converter's whole answer, as the broker records it).
- **No URL credentials or query strings in the broker's ledger or the gateway's logs.** In
  1.4.0 the route sent the whole URL, `user:password@` and query string included, to the
  broker's `/v1/decide` as the resource before the adapter refused a URL with credentials, and
  httpx's `HTTP Request:` log line showed the converter request with the page URL in its
  query. The route now refuses a URL with credentials, a scheme other than http(s), no host, a
  port that is not a number from 1 to 65535 or control characters before the broker is asked
  (`403` `address`, no `decision_id`; an `ftp://` URL used to get a decision first). The broker
  is told `scheme://host[:port]/path` with the query as `?[redacted]` and no fragment (the path
  is recorded as sent), so its decision covers the page at that path whatever its query (a
  principal proof that binds the request digest binds that form), and a URL whose recorded form
  would be over 2048 characters is refused (`422` `request`) rather than cut. httpx's request
  log lines show URLs without userinfo, query, fragment or the server's reason phrase, and
  httpcore's DEBUG trace keeps only each event's name and an exception's type, at any level. The
  converter still gets the whole URL and logs it in its own logs.

### Documentation

- **Observe mode, stated plainly.** For an agent class in the broker's `observe` mode (the
  starter policy's and `aab enroll`'s default) the broker allows a read of any host and records
  what it would have decided; host grants refuse reads only in `enforce` mode (README,
  docs/ADMINISTRATOR.md "Page reads"). The page-read docs no longer say a non-empty
  `INJECTION_TRUSTED_HOSTS` refuses every read (the converter never treats a `/md?url=` read
  as from a trusted host), and name `INJECTION_DETECTION=on` beside `INJECTION_ENVELOPE=on`.

## 1.4.0 — 2026-12-21 — page reads through the authz broker's web adapter

Minor: one new route, `POST /api/v1/web/read`, and one new dependency, bulletproof-authz-broker
0.5.0 (#30). Existing routes and settings are unchanged.

### Added

- **`POST /api/v1/web/read`: page reads through the authz broker's web adapter**
  (`src/web_read.py`). The route calls `aab.pep.web.WebAdapter.read` from
  bulletproof-authz-broker: the broker decides `web.read:get` on the URL with reach
  `web:<host>` for the calling agent (`X-AAB-Principal`, and `X-AAB-Delegation` when present),
  the adapter refuses non-public addresses and ports outside `AAB_WEB_ALLOWED_PORTS`, fetches
  through bulletproof-markdown-for-agents (`AAB_WEB_CONVERTER_URL`, `GET /md`) and refuses a
  blocked page or content without an intact `<untrusted-web-content>` envelope. A deny,
  escalation or unverifiable decision answers `403`, an unframed or blocked page `502`, an
  unreachable broker `503`; nothing is fetched without an allow. The route answers `503` unless
  `AAB_URL`, `AAB_NODE_ID`, `AAB_PEP_TOKEN` and `AAB_WEB_CONVERTER_URL` are set, whatever
  `AAB_REQUIRED` says. New settings `AAB_WEB_CONVERTER_URL`, `AAB_WEB_ALLOWED_PORTS`,
  `AAB_WEB_MAX_BYTES`, `AAB_WEB_TIMEOUT_S` (docs/ADMINISTRATOR.md, "Page reads");
  `tests/test_web_read.py`. URLs are limited to 2048 characters (what the adapter sends the
  broker), at most 8 reads run at once (a ninth is refused with `503` `busy`), and one broker
  client serves every read, so an outage
  is journaled across requests, reported to the broker on recovery and shown by `/health`
  (`authz_broker` `degraded`, "page reads denied").
- **Dependency: `bulletproof-authz-broker` 0.5.0**, pinned to its release commit `5ef4282d` as
  a hash-checked GitHub archive in `requirements.txt`. Its dependencies are the gateway's
  own, so no other package changes. The app imports it at start, so the gateway no longer
  starts without it. It is a source dependency: the Dockerfile builds it with `setuptools`
  from the new hash-pinned `requirements-build.txt` and no build isolation, then removes
  `setuptools` with `pip`, so the image carries no build backend; CI installs the same way.

### Fixed

- **The routing test now sees routes of included routers.** With FastAPI 0.16x an included
  router is one entry in `app.routes`, so `test_no_route_invokes_an_agent_without_authorization`
  never listed `POST /mcp`; it now walks into included routers and classifies the page-read
  route as brokered.

## 1.3.0 — 2026-12-20 — `GET /health` speaks health/v1

Minor: `GET /health` gains the health/v1 fields and a new `status` vocabulary (#26); every
older field except the `status` value is kept, and no dependency changes.

### Added

- **`GET /health` speaks health/v1** (bulletproof-marketplace `contracts/health-v1.md`):
  `contract`, `name`, `status` and `checks`: `registry` (required), `api_keys`,
  `authz_broker` and `audit_sink` (optional; `off` when not configured, `degraded` while the
  broker is unreachable or an audit POST failed, never `down`). Built from in-process state.
  `service`, `agent_count` and `timestamp` are kept. `tests/test_health_v1.py` covers the
  contract's conformance list (#26).

### Changed

- **`status` in `GET /health` now follows health/v1.** Up to 1.2.18 it was always
  `"healthy"`. It is now:
  - `ok` (HTTP 200) when the agent registry is readable and no configured optional check is
    failing;
  - `degraded` (HTTP 200) when the registry is readable but a configured optional check fails:
    `authz_broker` with `AAB_URL` set while the broker is unreachable or `AAB_NODE_ID` /
    `AAB_PEP_TOKEN` is missing (invokes are denied), or `audit_sink` with
    `A2A_AUDIT_EVENT_ROUTER_TOKEN` set after the last audit POST failed;
  - `down` (HTTP 503) only when the agent registry cannot be read (in 1.2.18 that raised a
    500).

  An unset `API_KEYS`, `AAB_URL` or `A2A_AUDIT_EVENT_ROUTER_TOKEN` gives that check `off`,
  which never lowers `status`. `service` and `agent_count` (and `timestamp`) are kept. A
  monitor that matches `"healthy"` no longer sees it in any of these states and will alert;
  match `ok` (or `ok`/`degraded`) instead. Adopting health/v1 needs no v2 of the contract
  (bulletproof-marketplace `contracts/health-v1.md` allows new top-level fields beside a
  service's older ones), and the bulletproofsoftware installer's check treats only `ok` as
  healthy.
- `compose.yaml` pulls the 1.2.18 release image by digest (#25). It names the 1.2.18 image
  until the 1.3.0 image is published and repinned.

### CI

- `.github/workflows/release.yml` pins the shared `tool-release` workflow to `6985bb0`, which
  retries each cosign sign and attest call on the same digest after intermittent
  Sigstore/Rekor errors (#24).
- `.github/workflows/ci.yml`: a new `changes` job skips the build and tests for pull requests
  that touch only docs or media (`docs/`, `media/`, `*.md`, `.gitignore`, `LICENSE`); the
  skipped required checks count as passing, and every other pull request, push or API error
  runs as before (#28).

### Documentation

- `docs/media/infographic.png`: the README infographic regenerated from the README with the
  suite's common brief, layout and palette (#27).
- `docs/HOW-TO-USE.md` and `media/system-overview.md` show the health/v1 answer (#26).
- `docs/SBOM.md` and `docs/a2a-gateway.cyclonedx.json` regenerated for 1.3.0; the root
  version is the only difference.

## 1.2.18 — 2026-12-11 — signed release through the shared workflow

No change to the gateway's code or dependencies. The image is rebuilt from the same lock.

### Added

- `.github/workflows/release.yml`: a published release runs gitleaks over the released history,
  builds `linux/amd64` and `linux/arm64`, scans the image with trivy (a fixable HIGH or
  CRITICAL fails the release), pushes it to GHCR, signs it keyless with cosign and attaches an
  SPDX SBOM and checksums, through the organisation's shared `tool-release` workflow (#22).
  A pull request that changes the image's inputs gets a dry run.
- `tests/test_contract_aab_principal_v1.py`: the authz broker's published `aab-principal-v1`
  vectors (28, vendored in `tests/fixtures/aab-principal-v1/` and pinned by the broker's
  sha256) run through the real invoke path. Missing and malformed `X-AAB-Principal` headers
  are refused at the gateway and never reach `/v1/decide`; every other vector is forwarded
  with exactly the principal the broker decodes, and the invoke runs only on the broker's
  valid verdict (#21).

### Changed

- `compose.yaml` pulls the 1.2.17 release image by digest (#20). It names the 1.2.17 image
  until the 1.2.18 image is published and repinned.
- `.gitleaks.toml`: the release secrets scan keeps every default rule and exempts one file,
  `tests/fixtures/aab-principal-v1/vectors.json` (public TEST ONLY seeds and the identities
  and proofs derived from them), for only the `jwt` and `generic-api-key` rules (#22).

### Documentation

- `docs/SBOM.md` and `docs/a2a-gateway.cyclonedx.json` regenerated for 1.2.18; the root
  version is the only difference.

## 1.2.17 — 2026-12-09 — AAB authorization (policy enforcement point)

### Added

- `src/authz.py`: with `AAB_URL` set, every invoke on REST and MCP is authorized by the
  bulletproof-authz-broker control plane before it runs, on a decision signed by the pinned
  node key and bound to the exact call; fail closed when AAB is unreachable, with the outage
  reported on recovery. Callers send `X-AAB-Principal` / `X-AAB-Delegation`. The invoked
  agent receives `AAB_DELEGATION_CHAIN`. `AAB_REQUIRED=1` refuses invokes while AAB is not
  configured. Off by default: without `AAB_URL` behaviour is unchanged.
- Registry entries accept an optional `classification`.
- `tests/test_authz.py`, including a routing test that every invoking route is gated.

### Changed

- `AAB_PEP_TOKEN` is in `GATEWAY_SECRET_ENV` and never reaches an agent process.
- `cryptography` (Ed25519 verification) added to `requirements.in`; `requirements.txt` and
  `requirements-dev.txt` regenerated with the command in each file's header (adds
  `cryptography`, `cffi`, `pycparser`; no other pin changed).
- `compose.yaml` pulls the published release image by digest instead of building it (#13).
  It still names the 1.2.16 image until the 1.2.17 image is published and repinned.
- CI: CodeQL Action v3 -> v4.39.3, pinned by commit (#16).

### Security

- `cryptography` is locked at 50.0.2 (range `>=50.0.2,<51.0`). The release image scan blocked
  the 46.0.7 that PR #17 locked: CVE-2026-69247, CVE-2026-69249 and GHSA-537c-gmf6-5ccf, all
  HIGH and fixed upstream. No release shipped 46.0.7.
- Release image: 47 HIGH accepted in Debian 13.8 base packages with no upstream fix (down from
  53; Debian fixed the two OpenSSL CVEs). See `docs/SECURITY-ACCEPTED-RISK.md`.

### Documentation

- README: the gateway's place in Bulletproof suite v1.0.0 (#15). ADMINISTRATOR.md, SBOM.md,
  deploy/README.md and the CHANGELOG header corrected against the code (#14).
- `docs/SBOM.md` and `docs/a2a-gateway.cyclonedx.json` regenerated for 1.2.17 (26 components).

## 1.2.16 — 2026-11-28 standalone compose install; opentelemetry-api 1.45.2

No change to the gateway's code. A compose file for a standalone install, one dependency
update, and a base image pinned by digest.

### Added

- `compose.yaml`: builds the image, reads `.env`, mounts `./registry` read-only, maps
  `host.docker.internal` for an audit sink on the host, and publishes
  `127.0.0.1:${A2A_GATEWAY_PORT:-8100}` with a healthcheck (#10). The README quick start
  generates `API_KEYS`, selects the echo executor and walks health, discovery, invoke and job
  read; it says plainly that real invocation needs the agent CLI inside the container, and
  links the suite's shared port table. `.env.example` documents `A2A_GATEWAY_PORT`.

### Security

- `opentelemetry-api` 1.45.1 -> 1.45.2 (CVE-2026-126360, GHSA-mf5v-w3w3-f6cg: denial of service
  through quadratic-time `traceparent` parsing), a transitive dependency via `fastapi` (#8).
  `requirements.txt` and `requirements-dev.txt` are regenerated with the command in each
  file's header.

### Build

- The Dockerfile's base image is pinned by digest:
  `python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016`.

### Documentation

- `docs/HOW-TO-USE.md` response examples read 1.2.16. `docs/SBOM.md` and
  `docs/a2a-gateway.cyclonedx.json` list `opentelemetry-api` 1.45.2.
- The NotebookLM media set is regenerated for the suite's v1.0.0 (#11).

## 1.2.15 — 2026-11-14 agent stderr stays in the gateway log; MCP failed runs show the reference id

One fix from the 2026-11-13 triage of the 2026-11-10 org security review (row 22) and its
follow-up. Both change what a caller receives when an agent command exits non-zero; read
the next section before upgrading.

### Changes that break existing setups

- **Callers no longer receive an agent's stderr.** Until now a command that exited non-zero
  returned its stderr as `error` (REST job) or as the result text (MCP). The REST job
  `error` and, when the command wrote nothing to stdout, the MCP result text are now
  `agent exited with code <n> (reference <id>); the detail is in the gateway log`. A client
  that parsed the stderr text out of `error` needs to change; the operator finds the stderr
  in the gateway log by the reference id. When stderr was empty, `error` used to be
  `Process exited with code <n>`; it is now the message above. `return_code` is unchanged.
  This reverses what the 1.2.2 notes say about stderr.
- **The gateway log line for a failed command changes** from
  `Agent <id> failed (rc=<n>): <stderr>` to
  `Agent <id> failed (rc=<n>) (reference <ref>): <stderr>`. A log parser matching the old
  line up to the colon needs to change.
- **The MCP text of a failed run that wrote to stdout starts with the error.** When a run
  failed and has both an error and output, the text of the `tools/call` result
  (`isError: true`) is the error line, a blank line, then the output; before it was the
  output only, so the caller had no reference id to give the operator. A client that reads
  that text as the agent's raw partial output now finds the error line and a blank line in
  front of it; the output itself is complete and follows unchanged. Failed runs with only
  an error or only output, and successful calls, answer as before. `isError` is unchanged,
  and REST is unchanged: a job already returns `error` and `result` separately.

### Security

- Triage row 22 (#4): the `subprocess` executor returned a failed command's stderr verbatim
  as the result's `error`, which reached the REST job `error` and the MCP result text for
  any API-key holder. On a non-zero exit `src/invoker.py` now returns the reference
  message above, as the exception paths already do, and logs the stderr under that id.
- Follow-up to row 22 (#5): `src/adapters/mcp_bridge.py` puts the error, with its reference
  id, before the stdout of a failed run.

### Tests

- `tests/test_error_exposure.py`: a random marker in a fake CLI's stderr is in no REST or
  MCP response body and is in the gateway log on the line carrying the reference id; the
  MCP text of a failed run with stdout is the error, a blank line, the stdout; a successful
  run answers with its stdout only.
- `tests/test_invoker.py`: `test_stderr_is_captured_on_failure` pinned the old contract and
  is rewritten as `test_stderr_stays_in_the_log_on_failure`.
- `tests/test_hostile_results.py`: the expected MCP text for a failed result with both
  output and error is now `bad`, a blank line, `partial`.

### CI

- The `ci` job and the CodeQL `gate` job run on the self-hosted runner named by the
  repository variable `BP_RUNNER_LINUX`, and on `ubuntu-latest` when the variable is not
  set. CodeQL `analyze` is unchanged (#3).

### Documentation

- `docs/HOW-TO-USE.md` describes the new `error` text and the new MCP text of a failed run.
- `docs/HOW-TO-USE.md` response examples and `docs/SBOM.md` read 1.2.15; no dependency
  changed.

## 1.2.14 — 2026-11-10 gateway keys stay out of agent processes; audit events authenticated

Fixes from the 2026-11-10 org security review. Three of them change how a running gateway
behaves; read the next section before upgrading.

### Changes that break existing setups

- **Agents may start in a different directory.** When `A2A_INVOKER_CWD` is unset and the
  gateway's working directory holds its env file (a `.env` there, or the file
  `A2A_GATEWAY_ENV_FILE` names), agent processes now start in `$HOME` instead of the
  gateway's directory. An agent or template that relied on relative paths from the
  gateway's directory needs `A2A_INVOKER_CWD` set to the directory it expects. If
  `A2A_INVOKER_CWD` is set but is not a directory, or the env file is in the gateway's
  directory and `$HOME` is missing or is that same directory, the invocation fails with
  a configuration error.
- **Agents no longer inherit `API_KEYS`, `ELEVATED_API_KEYS`,
  `A2A_AUDIT_EVENT_ROUTER_TOKEN` or `A2A_GATEWAY_ENV_FILE`.** An agent or wrapper script
  that read any of these from its environment no longer finds it. Everything else in the
  environment is passed through as before.
- **Audit events to bulletproof-event-router need `A2A_AUDIT_EVENT_ROUTER_TOKEN`.** The
  router rejects unauthenticated events with 401, so until the token is set no invocation
  is recorded there (as was already the case with the default sink; the gateway logs a
  warning and carries on).

### Known limitations

- **Keeping the keys from agents is a partial fix, not a file-system boundary.** The agent
  runs as the same user as the gateway, so an agent with a shell or a file-read tool can
  still open the gateway's env file by its full path, wherever the file is kept, even at
  mode 600. Starting agents in `$HOME` only stops them finding the file in their working
  directory. To close this, supply the keys from the service manager or a secrets tool
  instead of a file, or run agents as a different user or in a sandbox (SECURITY.md,
  "What the gateway keeps from agents").
- Custom executors registered in `EXECUTORS` build their own processes and must call
  `child_env()` themselves; only the built-in subprocess executor is covered.

### Security

- The subprocess executor no longer passes the gateway's own secrets to agent processes:
  `API_KEYS`, `ELEVATED_API_KEYS`, `A2A_AUDIT_EVENT_ROUTER_TOKEN` and `A2A_GATEWAY_ENV_FILE`
  are removed from the child environment (`GATEWAY_SECRET_ENV`). A standard-key caller could
  previously ask an agent to print its environment and obtain the elevated keys.
- New `A2A_INVOKER_CWD` sets the agent's working directory. When it is unset and the
  gateway's directory holds its env file, agents now start in `$HOME` instead of beside it.
  `deploy/run-gateway.sh` exports `A2A_GATEWAY_ENV_FILE` so the invoker knows where that is.
- New `A2A_AUDIT_EVENT_ROUTER_TOKEN`, sent to the audit sink as `Authorization: Bearer`.
  bulletproof-event-router rejects unauthenticated events, so with the default sink no
  invocation was being recorded.
- The HTTP-shim template in the `src/invoker.py` docstring put `{prompt}` after curl's `-d`,
  which lets a prompt starting with `@` send a local file. It now shows the stdin form.
  This is a documentation change: a deployment that copied the old template still has it.

### Tests

- `tests/test_gateway_secrets_stay_in_gateway.py`: the child environment carries none of
  `GATEWAY_SECRET_ENV`, the working-directory rules above, and the bearer header on audit
  events.

### CI

- The CodeQL workflow first asks whether the repository is private. While it is (and the
  repository variable `CODEQL_ON_PRIVATE` is not `true`) the analysis is skipped instead of
  failing at the upload. The analysis job is named `Analyze`, without an expression.

### Documentation

- Repository links and clone commands point at the `BulletproofSoftwareAI` organization.
- `docs/HOW-TO-USE.md` response examples and `docs/SBOM.md` read 1.2.14; no dependency
  changed.

## 1.2.13 — 2026-11-06 tests that MCP audit events record the caller; null documented

No code changes; the behaviour below is what 1.2.12 already did, now tested and stated.

### Documentation

- HOW-TO-USE, MCP: `null` for `context` or `caller_id` is accepted and treated as absent,
  though the published schema types both as strings (the bridge has always done this; the
  page said only that arguments are checked against the schema). A missing, empty or `null`
  `caller_id` is recorded as `mcp-client`; a named caller is recorded whole in every audit
  event of the call and has its own rate-limit bucket; any other non-string `caller_id` is
  `-32602`.

### Known limitations

- SECURITY.md "Known limitations" now lists three items found in the final release review and
  not fixed in this release: non-finite JSON numbers in a REST invoke body answer 500, a number of
  more than 4300 digits is refused as unparseable, and the caller_id test gaps on some events.
  HOW-TO-USE states the 4300-digit case where it lists the `-32602` cases.

### Tests

- `tests/test_mcp_caller_attribution.py`, checking the audit bodies actually POSTed:
  `caller_id` on `invoke_start` and on the closing event (`invoke_complete`, `invoke_failed`,
  and `invoke_error` for an invocation that raised) is exactly `"mcp-client"` for a missing,
  empty or `null` caller, and the caller itself, whole, for a named one up to 256 characters
  (plain and astral); `caller_id` 0, false, true, [], {}, 1.5, 12345 and ["a"] answer
  `-32602` with no event; two named callers have separate rate-limit buckets; the published
  schema types `caller_id` and `context` as strings and has `additionalProperties: false`;
  the full REST text `internal error (reference <id>); the detail is in the gateway log`.

## 1.2.12 — 2026-11-06 the MCP schema says caller_id is optional; full error texts quoted

### Changed

- The MCP `inputSchema` marked `caller_id` as required with `minLength` 1, but the bridge has
  always accepted it missing or empty and used `mcp-client`. The schema now says what the
  bridge does: `caller_id` is optional, with `"default": "mcp-client"` and no `minLength`
  (`required` is `["prompt"]`). No request is answered differently. REST still requires a
  `caller_id` of 1-256 characters.

### Documentation

- SECURITY "Audit", HOW-TO-USE (the job `error` and the MCP failure text) and this changelog
  quoted the generic errors without their ending. They now quote them as the code writes
  them: `internal error (reference <id>); the detail is in the gateway log` and
  `agent invocation failed (reference <id>); the detail is in the gateway log`.
- HOW-TO-USE, MCP: `caller_id` may be missing or empty, and the schema says so.
- Tests, in `tests/test_hostile_results.py`: a `return_code` that is an int subclass (a plain
  subclass, an `IntEnum`, one whose `__repr__` or `__eq__` raises) is refused on REST and MCP;
  the MCP failure text is the output, else the error, else `(no output)`; the full generic
  error text on both channels. `tests/test_mcp_bridge.py` checks the new `caller_id` schema.

## 1.2.11 — 2026-11-06 the return_code range and the int marker are documented where 1.2.10 said

### Documentation

- 1.2.10 said SECURITY "Audit" states the `return_code` range and the int marker; it did not
  (only "since 1.2.10" changed). It now states both: a `return_code` outside -2^63 to
  2^63 - 1 is refused (REST: `failed`, the generic
  `agent invocation failed (reference <id>); the detail is in the gateway log` error and an `invoke_failed` event with `return_code` -1; MCP: a result with
  `isError: true`), and an int Python cannot write as text is sent as
  `"<int too large for text: N bits>"`.
- HOW-TO-USE, MCP `tools/call`: a failed agent, or a wrongly typed result, answers a
  `result` with `isError: true` (not a JSON-RPC error); `-32603` is for an invocation that
  raised or a failed trust check.
- Tests, in `tests/test_large_return_codes.py`: `success=False` with an out-of-range
  `return_code` gives the generic error and `invoke_failed` on both channels; with
  `sys.set_int_max_str_digits(640)`, `json_safe` gives the marker for `10**640` and keeps
  `10**639` (the limit is restored afterwards). No code changes.

## 1.2.10 — 2026-11-06 a return_code too long to write as text no longer drops the event

### Fixed

- 1.2.9 said every audit event is strict JSON whatever its fields hold. It was not for an int
  of more than 4300 digits: Python's default `sys.get_int_max_str_digits()` makes
  `json.dumps` refuse to write one, and the shipped image does not change the limit. An
  executor whose `return_code` was such an int (`10**4300`, `-(10**4400)`) passed the 1.2.9
  check, and `invoke_complete` / `invoke_failed` was never sent on REST or MCP (only "audit
  emission failed: Exceeds the limit (4300 digits)" was logged). Two layers now hold:
  `invoker.checked_result` accepts a `return_code` only from -2^63 to 2^63 - 1 (a signed
  64-bit integer); anything else is a wrongly typed result, so the REST job ends `failed`
  with an `invoke_failed` event and MCP answers a result with `isError: true`. And
  `audit.json_safe` turns any int it cannot write as text into
  `"<int too large for text: N bits>"`, so an event always encodes.

### Documentation

- 1.2.9 said a wrongly typed `return_code` ends the job "as for a non-text `output`"; the
  outcome is now stated: `failed` with an `invoke_failed` event on REST, and on MCP a
  result with `isError: true` (not a JSON-RPC error).
- HOW-TO-USE and SECURITY "Audit": the `return_code` range and the int marker; SECURITY's
  "since 1.2.9" is now "since 1.2.10".
- The `json_safe` docstring now says what happens to a str subclass, to a key that is not a
  plain str (it becomes `"<class name>"`, so two such keys of one class collide) and to a
  huge int.
- Tests: `tests/test_large_return_codes.py` (the 4300/4301-digit and 64-bit boundaries on
  REST and MCP, checked on the body actually POSTed; an int `success`; the `error` cut at
  4095-16385 characters against a literal 4096; each `json_safe` docstring case: a cycle, a
  str subclass, the correlation id, non-text keys). In `tests/test_hostile_results.py`,
  `2**70` moves from the kept to the refused `return_code` values, and two tests are added: a
  raising field read is described in `invoke_error` by its own error, and an object whose
  `__class__` only claims to be an `InvocationResult` is refused.

## 1.2.9 — 2026-11-06 executor results are read once; every audit event encodes

### Fixed

- 1.2.4 said every job reaches a terminal state, and SECURITY.md that every invocation
  start and completion is POSTed as an event. Neither held for an executor result whose
  fields misbehave. The REST and MCP handlers read `result.success` and
  `result.return_code` again after the guarded `try`, and a result is operator code: an
  `InvocationResult` subclass can make a field a property. One whose `success` read `True`
  once and then raised left the REST job `running` with no closing event, and MCP answered
  HTTP 500; one whose `return_code` raised ended the REST job `completed` with no closing
  event (MCP: 500). `invoker.checked_result` now reads each field of the result exactly
  once, inside the guarded `try` on both channels, and returns a plain copy; the handlers
  read only the copy. A field read that raises ends the invocation as an exception does
  (`failed`, `invoke_error`, MCP `-32603`).
- Nothing checked `return_code`. NaN or an object there made httpx refuse the closing event
  (it encodes with `allow_nan=False`), so `invoke_complete` was never sent and only "audit
  emission failed" was logged. A `return_code` that is not a plain int or None (a bool, an int
  subclass, a float, text, an object) is now a wrongly typed result: the REST job ends
  `failed` with an `invoke_failed` event, and MCP answers a result with `isError: true`, as
  for a non-text `output`. (An int of more than 4300 digits still passed: see 1.2.10.)
- Every audit event is now strict JSON in UTF-8 whatever its fields hold
  (`audit.json_safe`, applied by `build_audit_event` to every event): a lone surrogate
  becomes U+FFFD, a non-finite float its text (`"nan"`, `"inf"`), any other non-JSON value
  `"<class name>"`. A value can no longer make the POST fail and drop the event (except an
  int too long to write as text, fixed in 1.2.10).
- The `error` text of an audit event is cut to 4096 characters
  (`audit.MAX_EVENT_ERROR_CHARS`), with `… (cut; <n> characters in all)` appended; before,
  an exception text of any size went into `invoke_error` whole.
- 1.2.8 said every invoke path passes an `interrupts` list. The paths pass one when they
  describe the exception that ended the invocation; the calls without one (naming a wrongly
  typed result) run inside the guarded `try`, so an interrupt raised there ends the job the
  same way before it propagates.

### Documentation

- HOW-TO-USE: the `return_code` rule, one read of each result field, the cap on the event
  `error`, how event values that cannot be encoded are sent, and that a
  `BaseExceptionGroup` holding a `KeyboardInterrupt` is not re-raised (its own type
  decides; a `KeyboardInterrupt` or `SystemExit` subclass is re-raised).
- SECURITY "Audit": which events are sent, and the one closing event that is not.
- Tests: `tests/test_hostile_results.py`; in `tests/test_hostile_exception_attributes.py`,
  four new tests and two extended ones that pin the log lines a fallback would otherwise hide (the failure is logged
  before an interrupt is re-raised, the interrupted line names the class, a `repr` returned
  as a str subclass, a message whose `__str__` raises, an interrupt in the template fallback),
  and subclass tests for `KeyboardInterrupt` and `SystemExit`.

## 1.2.8 — 2026-11-05 exceptions whose attributes raise still end the work

### Fixed

- 1.2.7 said `text_safety.class_name` never raises and `describe_exception` catches every
  `BaseException` from `__str__`. Both used `isinstance` to tell whether what they caught was
  a `KeyboardInterrupt`, `SystemExit` or `GeneratorExit`, and `isinstance` reads the
  object's `__class__`, which an exception can make raise. An `Exception` whose `__str__`
  raised such an exception made the REST handler raise before the closing event (the job
  ended `failed` with no `invoke_error`) and gave MCP a 500. The same `isinstance` decided
  whether the invoking exception is re-raised (REST, MCP) and whether its closing event is
  awaited (`audit.close_trail`), so a `BaseException` subclass whose `__class__` raises
  gave no closing event and an MCP 500. Every such test now uses the exception's real type
  (`text_safety.is_interrupt`, `issubclass(type(exc), ...)`), which never reads
  `__class__`; an exception whose `__class__` only claims to be an interrupt is no longer
  re-raised.
- The REST handler logged the failure (`logger.exception`) before it sent `invoke_error`.
  Formatting a traceback reads the exception's `__notes__` and its class's `__qualname__`
  and `__module__`, and the standard library catches only `Exception` there, so an
  exception whose `__notes__` (or whose metaclass's `__qualname__` or `__module__`) raised
  any other `BaseException` ended the job with no `invoke_error`, and the `BaseException`
  escaped. The closing event is now sent before anything is logged on every path (REST and
  MCP; cancelled, `Exception` and other `BaseException`), and the REST traceback is rendered by
  `text_safety.describe_traceback`, which falls back to one line naming the class and the
  error.
- A `__repr__` that raised a `BaseException` other than `Exception` crashed the MCP call
  after `invoke_error` (`%r` in the log call; the log filter caught only `Exception`). MCP
  now logs `text_safety.describe_repr`, and the log filter catches every `BaseException`.
- 1.2.6 said a log call never raises. It now holds for everything a record can raise except
  a `KeyboardInterrupt`, `SystemExit` or `GeneratorExit`, which propagates out of the log
  call, as with the standard library's handlers. The helpers follow the same rule: given an
  `interrupts` list they hand such an interrupt back and never raise (the invoke path
  ends the job, closes the trail, then re-raises it; for which calls pass a list, see
  1.2.9); with no list they let it
  propagate instead of swallowing it, as `class_name` did before.
- `class_name` replaces a lone surrogate in a class name with U+FFFD, so the
  `interrupted: <class>` event can be encoded; no test covered this before.

### Documentation

- HOW-TO-USE: which parts of an exception the gateway reads, in what order, and exactly
  what happens when one of them raises an interrupt.
- ADMINISTRATOR: the log call's one exception (an interrupt propagates).
- Tests: `tests/test_hostile_exception_attributes.py`, including the invoker's own failure
  for an executor result whose class name cannot be read (`src/invoker.py`, both
  wrongly typed result checks).

## 1.2.7 — 2026-11-05 unnameable exceptions still end the work; timeout fallback

### Fixed

- 1.2.6 said `describe_exception` never raises, and that an executor's own `BaseException`
  subclass ends the job `failed` with an `invoke_error` event. Neither held when the
  exception's class name could not be read: a metaclass can make `__name__` raise, or return
  an object that cannot be formatted. The REST handler read `type(exc).__name__` before it
  set the job state (the job stayed `running`) or inside the closing event (no
  `invoke_error`); MCP answered HTTP 500; `describe_exception` raised for an `Exception`
  whose `__str__` raised and whose name could not be formatted. Every class name now comes
  from `text_safety.class_name`, which falls back to `exception` (it could still raise:
  see 1.2.8).
- `describe_exception` caught only `Exception` from `__str__`. A `__str__` that raised any
  other `BaseException` escaped it and left the REST job `running` (MCP: the call crashed).
  It now catches every `BaseException`. A `KeyboardInterrupt`, `SystemExit` or
  `GeneratorExit` raised while describing is handed back: the REST job ends `failed` and
  the MCP call closes its audit trail with `invoke_error`, then the interrupt is re-raised.
  The REST handler now sets the job state before it logs or describes anything.
- `A2A_INVOKER_TIMEOUT_S=inf` (or `-inf`, `1e400`) raised an uncaught `OverflowError` on every
  `subprocess` invocation (the job failed with "internal error"). A value that is not a
  finite number now falls back to 300, as docs/ADMINISTRATOR.md says.

### Documentation

- HOW-TO-USE: what an unreadable class name and a raising `__str__` produce.
- SECURITY "Known limitations": cancelling an invocation does not kill the `subprocess`
  child.
- Dated remarks about how earlier defects were found are removed from test docstrings and
  SECURITY.md; the reasons stay, in neutral words.
- Tests: `tests/test_unnameable_exceptions.py`.

## 1.2.6 — 2026-11-05 unrenderable exceptions and log arguments still end the work

### Fixed

- 1.2.5 said every exception ends the job; it did not when the exception's text could not
  be produced. An executor exception whose `__str__` raised, or returned a non-str, raised
  again inside the REST handler (`str(exc)` for the log line and the audit event), so the
  job stayed `running` with only `invoke_start`; MCP answered HTTP 500 with no
  `invoke_error`. Both channels now describe the exception with
  `text_safety.describe_exception`, which names the class when `str()` fails (it could
  still raise: see 1.2.7 and 1.2.8) and replaces a lone surrogate with U+FFFD, so the closing `invoke_error` event can
  also be sent when the exception text holds one.
- The single-line log filter formatted each record itself, inside `Logger.handle`, which
  catches nothing: a `%r` argument whose `repr` raised, or a template that did not match its
  arguments, raised in the code that logged (MCP answered 500 after `invoke_error`). The
  filter now falls back to one line naming the error and the template, and a log call does
  not raise for an `Exception` (for the rest, see 1.2.8).
- An `InvocationResult` whose `success` is not a bool (one whose `__bool__` raises) left the
  REST job `running` and made MCP answer 500. The invoker now turns it into a failure with a
  reference id, as for a non-text `output`.

### Documentation

- HOW-TO-USE said any request body holding a lone surrogate is refused with 422. That holds
  for `prompt`, `context` and `caller_id`; a key the request does not define is ignored,
  whatever it holds. The sentence now says so.
- ADMINISTRATOR: a record that cannot be formatted is logged as one line (the log call's
  one exception is in 1.2.8).
- `A2A_INVOKER_TIMEOUT_S` (README, INSTALL, ADMINISTRATOR, `.env.example`) times the
  `subprocess` executor only; a custom executor is not timed. The rows now say so.
- Tests: `tests/test_unrenderable_exceptions.py` (including the lone-surrogate escape in the
  log filter, which no shipped test covered).

## 1.2.5 — 2026-11-05 every logger one line; every completed job readable; every exception ends the job

### Security

- **Log lines could still be forged through loggers outside the filter.** 1.2.4 put the
  single-line filter on `src.main` and `src.adapters.mcp_bridge` only, and a logger-level
  filter does not apply to other loggers. `src.invoker` logged an agent's stderr raw on the
  default `subprocess` executor (an agent that echoes its task put the caller's prompt there),
  and `src.audit` logged the audit sink's response body and error text raw, so CR, LF, NEL,
  U+2028 or ESC in them started a forged record. Every module in `src/` now takes its logger
  from `log_safety.get_logger`, which installs the filter on that logger.

### Fixed

- An executor `output` or `error` that is a `str` holding a lone surrogate (`"bad\ud800"`)
  passed the type checks: the job ended `completed`, then the REST poll and the MCP call both
  answered HTTP 500. The invoker, and the REST job itself, now require the text to encode as
  UTF-8; otherwise the job ends `failed` with a reference id (`invoke_failed`), and MCP
  returns a text tool error.
- A JSON `"\ud800"` escape in a request body: REST answered 500 instead of 422 (the default
  validation handler echoes the input, which cannot be encoded), and MCP answered 500 or sent
  no audit event (`caller_id`). REST validation errors now replace a lone surrogate with
  U+FFFD and answer 422; MCP refuses such a body with `-32700`.
- An executor that raised a `BaseException` other than `CancelledError` (a custom subclass,
  `GeneratorExit`, `KeyboardInterrupt`, `SystemExit`) left the REST job `running` with only
  `invoke_start`, and MCP sent no closing event. The job now ends `failed`
  (`agent invocation was interrupted (reference <id>)`) with an `invoke_error` event
  (`error: interrupted: <class>`) on both channels. `KeyboardInterrupt`, `SystemExit` and
  `GeneratorExit` are re-raised after that, so they are never swallowed; for `GeneratorExit`
  the event is scheduled rather than awaited, because a closing coroutine must not suspend.
  Any other `BaseException` is not re-raised: the job stays `failed` and MCP answers
  `-32603`.
- Tests: `tests/test_unencodable_loggers_baseexc.py`.

## 1.2.4 — 2026-11-05 one-line log records; every job reaches a terminal state

(Not for an executor result whose fields raise when read again, or whose `return_code` is
not an int: see 1.2.9.)

### Security

- **The REST job log could still be forged.** The catch-all in `src/main.py` escaped its
  message, but `logger.exception` appends a traceback whose last line repeats the raw
  exception text, so a newline in it started a forged line. The MCP warning escaped only CR
  and LF, so a custom `__repr__` could still emit NEL, U+2028, VT, FF, FS or an ANSI escape.
  Both loggers now carry a filter (`src/log_safety.py`) that folds the traceback into the
  message and escapes CR, LF, tab and every other non-printable character, so each record
  renders as exactly one line with the traceback kept, escaped.

### Fixed

- An executor result whose `output` or `error` is not text (a dict, bytes, a number)
  completed the REST job, but every poll of it answered HTTP 500, and MCP put the value into
  a text content item. The invoker now turns it into a failure with a reference id, so the
  job ends `failed` with `invoke_failed` and MCP returns a text tool error; the REST job
  also checks the types itself.
- An executor that raised `asyncio.CancelledError` (a `BaseException`) left the REST job
  `running` with only `invoke_start`, and MCP closed no audit trail. The job now ends
  `failed` (`agent invocation was cancelled (reference <id>)`) with an `invoke_error` event
  whose `error` is `cancelled`; MCP returns `-32603` with the same event. A real
  cancellation of the task (shutdown) still propagates after the event is sent.
- Tests: `tests/test_log_lines_and_job_states.py`.

## 1.2.3 — 2026-11-04 hide flag validated; broken executors end the job

### Config migration — read before upgrading

- **`externally_callable` is validated at startup.** Only a YAML boolean (`true` or `false`,
  unquoted) is accepted; any other value (`"false"`, `"no"`, `"0"`, `""`, `0`, `null`) now
  stops the gateway with a message naming the agent. Before, the field was read by truthiness,
  so a quoted `"false"` loaded the agent as callable: an agent meant to be hidden was
  published on the agent card and answered to any key. Absent still means `true`.

### Fixed

- A custom executor that returns something other than an `InvocationResult` (for example
  `None`) left the REST job `running` forever with no closing audit event, and gave a bare
  HTTP 500 on MCP. The invoker now turns such a return into a failure with a reference id
  (logged server-side), so the REST job ends `failed` with `invoke_failed`, and MCP returns a
  tool error. The REST job also checks the type itself, so it ends `failed` with
  `invoke_error` even if the invoker is replaced.
- The MCP bridge logged the raw exception text of a failed invocation; CR/LF in it could
  forge log entries. It is now logged on one line.
- docs/HOW-TO-USE.md: the MCP `initialize` example showed `serverInfo.version` "1.0.0"; it
  reports the release version. A test now pins every version in the guide's JSON examples.

## 1.2.2 — 2026-11-04 exception text no longer reaches callers

### Security

- A REST job that died on an unexpected executor exception returned `internal error: <exception
  text>` in its `error` field to any API-key holder polling the job, and the shipped
  `subprocess` executor's catch-all returned the bare exception text the same way (REST job
  `error` and MCP result text). Exception text can carry file paths, upstream URLs and other
  internals. Both now return a generic message with a reference id
  (`internal error (reference <id>); the detail is in the gateway log` /
  `agent invocation failed (reference <id>); the detail is in the gateway log`); the detail
  is logged server-side under that id, and the REST `invoke_error` audit event carries it as
  `error` plus the id as `error_id`. Stderr of a command that exits non-zero is still returned
  as before. Tests: `tests/test_error_exposure.py`.

## 1.2.1 — 2026-11-04 release-audit fixes

### Config migration — read before upgrading

- **`trust_level` is validated at startup.** Any value other than exactly `standard` or
  `elevated` (for example `Elevated`, `elevated ` or `admin`) now stops the gateway with a
  message naming the agent. Before, such a value loaded and was treated as `standard`, so an
  agent meant to need an elevated key answered to any key. Fix the spelling in your registry
  before you restart.
- **`/docs`, `/redoc` and `/openapi.json` are no longer served.** FastAPI served them without
  authentication. The schema is still generated in-process by `app.openapi()`.

### Fixed

- `deploy/run-gateway.sh` refused every env file on Linux, mode 600 included, and exited 78.
  It ran BSD `stat -f '%Lp'` first; on GNU coreutils `-f` means `--file-system`, so the
  file-system report printed on stdout was captured as the mode. It now runs GNU
  `stat -c '%a'` first (BSD `stat -c` fails with nothing on stdout). Tested with GNU-like and
  BSD-like `stat` doubles and the host's own `stat` (`tests/deploy/test-run-gateway.sh`).
- A REST job that died on an unhandled exception emitted no closing audit event. It now emits
  `invoke_error` (`external.agent_failed`, channel `rest`), as the MCP path already did.
- The MCP bridge now enforces the `inputSchema` it publishes: `arguments` must be an object
  with only `prompt`, `context` and `caller_id`, with the REST limits (`prompt` 1-100000
  characters, `context` at most 100000, `caller_id` at most 256). A violation is JSON-RPC
  `-32602`. Before, prompt, context and caller_id were unbounded over MCP.
- The MCP bridge returned HTTP 500 for a body that is not valid JSON and for non-object
  `arguments`. They are now `-32700` and `-32602`.
- MCP `serverInfo.version` was hard-coded `1.0.0`; it now reports `src/__init__.py`.
- CI ignored test failures (`pytest -q || echo ::warning::`). The test step is now blocking,
  and CI installs the hash-locked `requirements-dev.txt` instead of an unpinned `pytest`.

### Docs

- Corrected to what the code does: the example registry no longer says elevated trust needs an
  `X-Trust-Level` header (the header is never read; `ELEVATED_API_KEYS` is the control) and
  points at `registry/capabilities.conductor.yaml` instead of an `examples/` registry that
  does not exist; HOW-TO-USE describes the real audit event shape (there is no `actor`
  field) and the MCP argument checks; application logs go to stderr, not stdout; the echo
  executor prefixes `[echo executor] agent=<id>`; entries are reachable unless
  `externally_callable: false`; which settings are read at import and which per call; the
  `examples/README.md` echo smoke test sets `API_KEYS`; INSTALL no longer quotes a stale
  test count.
- SECURITY.md lists the rate limiter's per-`caller_id` memory growth as a known limitation.
- The conductor registry drift test reads the plugin sources from
  `CONDUCTOR_DEV_AGENTS_DIR` / `CONDUCTOR_KERNEL_AGENTS_DIR` instead of a fixed home-directory
  layout, and the retired-deployment-value test holds its denylist as SHA-256 digests.
  Two agent descriptions in the conductor registry no longer name private tooling.

## 1.2.0 — 2026-10-29 dogfood port

This release merges the A2A-join work (previously on the `feat/a2a-join` branch) and is the
version the maintainer's own deployment runs. The code is unchanged from the build that has
been running in production since 2026-09-14; the additions below are packaging and docs.

### Config migration — read before upgrading

- **Every registry entry now needs a non-empty `capabilities` list.** It names the task types
  the agent serves (`code_review`, `threat_modeling`, …) and is what callers filter discovery
  on, by exact string match. A registry with an entry that has no `capabilities`, an empty
  list, a blank item or a duplicate item **fails at startup** with a message naming the
  agent. Add the field to every entry in your own registry before you restart.
  `allowed_tools` is unchanged and stays a separate field.
- **Audit events have a new wire shape.** Events now follow the
  `bulletproof-event-router` contract: top-level `category`, `type`, `payload`, `source`,
  `timestamp`, `correlation_id` (= the job id). Invocations map to `external.agent_invoked`,
  `external.agent_completed` and `external.agent_failed`. The gateway's own category is kept
  as `payload.gateway_category` and the caller as `payload.caller_id`. A custom sink that
  parsed the old `actor` / `extra` fields must be updated.
- **MCP tool names for plugin-qualified agent ids changed.** An id such as
  `conductor-dev:conductor-architect` is published in `tools/list` as
  `conductor-dev__conductor-architect`, because MCP clients reject `:` in tool names.
  `tools/call` accepts either form, so existing callers that use the raw id keep working.

### Added

- `python -m src` starts the gateway: it loads `./.env` when the file exists (variables
  already in the environment win) and listens on `HOST` / `PORT` (defaults `0.0.0.0` /
  `8100`; an invalid `PORT` exits with status 2). The README "Run it" steps use it; before
  this, they copied `.env` but started plain uvicorn, which never read it, so every
  authenticated route returned 500. `uvicorn src.main:app` still works and still does not
  load `.env`.
- `registry/capabilities.conductor.yaml`: an optional 36-agent registry for the Claude Code
  conductor plugin suite (17 `conductor-dev`, 19 `conductor-kernel`, 7 elevated), addressed
  by full plugin-qualified ids. Select it with `A2A_REGISTRY_PATH`. It replaces the stale
  15-agent `examples/capabilities.conductor.yaml`, which is removed.
- `capabilities` field on registry entries, published on the public agent card
  (`/.well-known/agent.json`) and on `GET /api/v1/agents`.
- `deploy/launchd/` and `deploy/systemd/` service examples for running the gateway on a host
  that has your agent runtime installed (the case the Docker image cannot cover), plus a
  health watchdog script that restarts the service when `/health` stops answering 200.
- `CHANGELOG.md` and a single version source (`src/__init__.py`), with a test that keeps
  `/health`, the agent card, OpenAPI and this file in step.
- `.gitignore` now covers orchestration artefacts (`conductor-state*.json`,
  `BRD-tracker*.json`, `completeness-report-*.json`, `conductor-last-status.txt`,
  `claude_progress.txt`, `.conductor/`, `.conductor-cache/`) so they cannot be committed
  from a fresh clone.

### Changed

- `allowed_tools` is no longer published on the unauthenticated agent card; it remains on
  the authenticated `GET /api/v1/agents`. The tool list tells an anonymous reader which
  agents can execute commands or write files.
- Agent descriptions in the shipped registries describe what an agent does, not what it runs.

### Registry example values

- `registry/capabilities.conductor.yaml` no longer carries one deployment's settings:
  `gateway_port` is the default `8100`, and the memory MCP tools in `allowed_tools` use the
  example server name `mcp__memory__*`. MCP server names are deployment-specific; rename them
  to match your MCP configuration (the file's header explains this). `allowed_tools` is
  advisory, so this changes no gateway behaviour. `tests/test_registry_placeholders.py` pins
  these placeholders (port 8100 in every shipped registry and `.env.example`, MCP servers
  limited to the documented examples) so a deployment's own values cannot return unnoticed.

### Security and packaging

- **`requirements.txt` is now a hash-pinned lock.** The ranges moved to `requirements.in`
  (and `requirements-dev.in`); `requirements.txt` / `requirements-dev.txt` are compiled from
  them with hashes. `pip install -r requirements.txt` is unchanged for users but now installs
  exact, verified versions, and `trivy fs` / Code Hardener can scan them (the range-only file
  scanned as "not scanned"). To change a dependency, edit the `.in` file and regenerate (the
  command is in each lock's header).
- **Docker image:** base `python:3.11-slim` → `python:3.12-slim`; pending Debian updates
  applied at build; dependencies installed with `--require-hashes`; `curl` no longer installed
  (the `HEALTHCHECK` uses Python's `urllib.request`); `pip` uninstalled after install.
  `trivy image --severity HIGH,CRITICAL`: 50 HIGH (1.1.0-style image) → 44 HIGH, 0 fixable,
  0 in Python packages. The 44 are Debian base-package CVEs with no upstream fix, listed in
  `docs/SECURITY-ACCEPTED-RISK.md`. `docs/SBOM.md` no longer claims "0 critical / 0 high"
  for the image.

### Fixed

- Audit sink: follows redirects, logs the sink's rejection body, and treats an empty,
  non-numeric, zero or negative `A2A_AUDIT_TIMEOUT_S` as the 1.5 s default instead of failing
  at import or disabling the timeout.
- `deploy/gateway-health.sh` logged `restart exit=0` after every restart, even a failed one,
  because the timestamp's command substitution reset `$?`. It now logs the restart command's
  real exit status and exits with it. `A2A_GATEWAY_RESTART_CMD` replaces the built-in
  launchd/systemd restart with an executable of your own; `tests/deploy/test-gateway-health.sh`
  uses it to test the restart path without touching a service manager.
- Test suite: removed a class-scoped fixture warning and ambiguous parametrize ids.
- README: the registry example now includes `capabilities`, without which it would not load
  under 1.2.0; the stale "15-agent registry in `examples/`" pointer now names
  `registry/capabilities.conductor.yaml`.

### Docs

- `SECURITY.md` states that trust tiers are assigned by an agent's purpose, not by its
  capability, and that elevated trust is derived from the API key, never from a
  caller-supplied header.
- README, `docs/` and `examples/README.md` describe the conductor registry, MCP tool naming,
  key-derived elevated trust and host-run deployment.
- `docs/a2a-gateway.cyclonedx.json` is regenerated for 1.2.0 from the hash-pinned lock
  (root component `bulletproof-a2a-gateway` 1.2.0, 23 components).
- `deploy/README.md` no longer names a release tag that may not exist yet: it lists the
  tags with `git tag -l 'v*'`, pins one, and says to stay on the default branch until the
  first release is tagged.

### Known gaps

- The slide deck (PDF) and explainer video in `media/` describe 1.1.0 and have not been
  regenerated for 1.2.0; `media/system-overview.md` is current.

## 1.1.0 — 2026-07-27

Baseline OSS release: authenticated, rate-limited, audited agent invocation over REST, the A2A
agent card and an MCP bridge; YAML capability registry; `subprocess` and `echo` executors;
non-root Docker image.
