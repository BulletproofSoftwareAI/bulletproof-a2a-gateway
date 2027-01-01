# bulletproof-a2a-gateway 1.4.1: system overview

This page describes bulletproof-a2a-gateway 1.4.1, released 2026-12-21. The README and `docs/` say more about each part.

## What it does

The gateway lets agents and other programs call your agents over one interface, on port 8100. It checks who is
calling, limits how often, starts the agent and reports each call it starts to an audit log.

It works with any agent you can start from a command line. You list your agents in `registry/capabilities.yaml`. An
agent that is not on the list cannot be called.

## The way of a call

On REST, in this order:

1. The caller sends an API key in `X-API-Key`. A missing or wrong key is refused.
2. The rate limits are checked: 60 requests a minute per `caller_id` (`RATE_LIMIT_RPM`) and 300 per API key
   (`RATE_LIMIT_KEY_RPM`, by default five times the first). The caller chooses its `caller_id`, so only the limit
   per key holds when it changes that name.
3. The registry is checked. An agent marked `elevated` needs a key from `ELEVATED_API_KEYS`.
4. If you use bulletproof-authz-broker, it decides about this exact call. Without a signed answer the call is refused.
   For an agent class in the broker's observe mode it only records what its policy would refuse.
5. The gateway starts the agent with your command. No shell is used, so a prompt cannot add arguments.
6. An audit event is sent. If the receiver is away, the call still runs and the log has a warning.
   A refused call and a page read send no event.

## Two ways to call

| Way | How it answers |
|---|---|
| REST, `POST /api/v1/agents/<agent>/invoke` | At once, with a job number. The caller asks for the result later. |
| MCP, `/mcp` | When the agent is done, in the same answer. Every agent on the list is an MCP tool, unless it is marked `externally_callable: false`. |

Both make the same checks. MCP looks at the agent and its trust level before the rate limit.

## Page reads

`POST /api/v1/web/read` reads a web page for an agent. It is off until the authorization broker and the page converter
(bulletproof-markdown-for-agents) are set up.

- The broker decides first. Without a yes nothing is fetched.
- Private network addresses are refused, and so are ports other than 80 and 443 unless you allow them.
- The agent gets the page only inside a frame that marks it as untrusted. Since 1.4.1 nothing from the page is outside it.
- Passwords and query strings in web addresses do not get into the broker's records or the gateway's logs.

For an agent class in the broker's observe mode, a read of any host is allowed and only recorded. That is
where the broker's starter policy puts every agent. The list of allowed hosts counts only in enforce mode.

## Health

`GET /health` follows health/v1, the suite's common format, since 1.3.0. It says `ok`, or `degraded` when something
optional you set up is failing. With an agent list that it cannot read, the gateway does not start.

## Try it

This needs Docker. The README has the two commands that make a key and choose the `echo` executor. Then:

```bash
docker compose up -d --wait
curl -s http://127.0.0.1:8100/health
```

`echo` returns the prompt and starts no agent. The image holds only the gateway. To run real agents, add their
program to the image, or run the gateway on a machine that has it.

## Known limits

- Jobs and rate limits are kept in memory. After a restart they are gone.
- The list of tools of an agent is information for callers. The gateway does not enforce it.
- The gateway does not encrypt traffic. Put a TLS proxy in front of it if others can reach it.
- An agent has the rights of the account the gateway runs in.
