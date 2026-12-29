# Policy enforcement: who may invoke which agent

With a [bulletproof-authz-broker](https://github.com/BulletproofSoftwareAI/bulletproof-authz-broker)
(AAB) configured, the gateway asks it before each invoke, on REST (`/api/v1/agents/<id>/invoke`) and
on MCP (`tools/call` on `/mcp`). An invoke that is not allowed is refused with a reason and no job is
created. Without `AAB_URL` no broker is asked: invokes run as before, or are all refused with
`AAB_REQUIRED=1`. The status codes on this page are for REST; on MCP a refusal is a JSON-RPC error in
an HTTP `200`.

The gateway decodes the caller's `X-AAB-Principal` header and sends the object, unchanged, in its
request to the broker. The broker verifies it by its `aab-principal-v1` contract and signs its
decision, and the gateway checks that signature. Details:
[ADMINISTRATOR.md](ADMINISTRATOR.md#authorization-aab).

## Configure

1. Create a broker node and a key for the calling agent, and enroll that agent. `aab init` prints the
   node id and the tokens once.

   ```sh
   aab init ./node
   aab keygen researcher.pem                      # prints the agent's did:key
   aab enroll researcher --identity <did:key of researcher.pem> --policy ./node/policy.yaml
   ```

2. A new agent class starts in `observe` mode: the broker records what it would refuse, and lets it
   through. An identity that does not verify is refused in every mode. To enforce, set this in
   `node/policy.yaml`:

   ```yaml
   agents:
     researcher:
       mode: enforce
       identities: [<did:key of researcher.pem>]
       grant:
         capabilities: {a2a.invoke: [invoke]}
         ceiling: internal
         reach: [internal]
   ```

3. Start the broker with the `export` line that `aab init` printed, then `aab serve`.

4. Set these for the gateway and start it again so that it reads them.
   **`docker compose restart` keeps the old environment; use `up -d`.**

   | Variable | Value |
   |---|---|
   | `AAB_URL` | the broker's address |
   | `AAB_NODE_ID` | `node_id` from `aab init` |
   | `AAB_PEP_TOKEN` | the `pep` token from `aab init` |
   | `AAB_REQUIRED` | `1`, so that a missing `AAB_URL` refuses invokes |
   | `AAB_TIMEOUT_S` | optional, how long to wait for the broker (default 1 second) |

5. Check it: a REST invoke without an `X-AAB-Principal` header must now answer `401`.

## Example

[`examples/signed_invoke.py`](../examples/signed_invoke.py) signs a proof and invokes an agent. It
reads the gateway key from the file named in `API_KEY_FILE`, or from `API_KEY` if that is already in
the environment. `example-reviewer` is in the example registry and takes any gateway key; an agent with
`trust_level: elevated` needs a key from `ELEVATED_API_KEYS`.

```sh
API_KEY_FILE=./gateway.key python examples/signed_invoke.py researcher.pem researcher example-reviewer "hello"
```

| Case | Answer on REST |
|---|---|
| enrolled key, call within the grant | `202` with a `job_id` |
| the agent's `classification` is above the class's `ceiling` | `403` `classification exceeds ceiling` |
| another key, or a class that is not enrolled | `403` `identity not bound to agent class` |
| expired, altered or wrongly signed proof | `403` `identity not verified` |
| no `X-AAB-Principal` header | `401` `X-AAB-Principal header is required` |
| the broker does not answer | `503` `authorization unavailable` |

On MCP the error text is `not authorized: <reason>`.

## What it does not cover

- **What the agent is asked to do.** The broker decides on the caller, the target agent and its
  classification. It does not see the prompt.
- **Tools the agent uses itself.** The gateway's MCP tools are its registered agents. It does not
  forward calls to other MCP servers. To put policies in front of one, use the MCP proxy of
  bulletproof-core.
- **MCP clients with fixed headers.** A proof lives at most 300 seconds by default, so a client that can
  only send a fixed header, as in a static MCP settings file, needs something that signs each call.
- **Calls that do not go through the gateway.**

## Tests

`tests/test_contract_real_broker.py` sends every vector of the pinned `aab-principal-v1` contract
to the gateway, on REST and on MCP, with the broker's own code behind it. The gateway refuses the
three with a missing or malformed header itself; the broker decides the others.
