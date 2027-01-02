"""MCP bridge adapter.

Exposes every agent in the capabilities registry as an MCP tool so any
MCP-aware client (Claude Code, Claude Desktop, the MCP Inspector) can
invoke them.

The MCP protocol over HTTP wraps JSON-RPC 2.0 messages. We implement the
minimum surface needed for tool discovery + invocation:

    POST /mcp        — JSON-RPC entrypoint
        method=initialize      → server info + capabilities
        method=tools/list      → list of tools (one per agent)
        method=tools/call      → invoke agent (synchronous wrapper around job dispatch)

Authentication piggybacks on the same X-API-Key header used by REST endpoints.

Tool names are NOT agent ids: plugin-qualified ids carry a colon
(``conductor-dev:conductor-architect``) and tool names may not, so the bridge
publishes a tool-safe alias and translates it back on tools/call.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status

from .. import __version__
from ..agents import AgentSpec, get_agent, list_agents
from ..audit import close_trail, emit_audit_event
from ..auth import require_api_key, is_elevated_key
from .. import authz
from ..invoker import checked_result, invoke_agent
from ..log_safety import get_logger
from ..rate_limiter import rate_limiter
from ..text_safety import (
    class_name,
    describe_exception,
    describe_repr,
    holds_unencodable_text,
    is_interrupt,
)

# Every record from this logger renders as one line, whatever an exception's
# __repr__ returns (CR, LF, NEL, U+2028, VT, FF, ANSI escapes are all escaped).
logger = get_logger(__name__)

router = APIRouter(prefix="/mcp", tags=["MCP Bridge"])

#: Argument limits, shared with the REST ``InvokeRequest`` model in src/main.py
#: so both channels accept exactly the same input. Published in inputSchema and
#: enforced in tools/call.
MAX_PROMPT_CHARS = 100000
MAX_CONTEXT_CHARS = 100000
MAX_CALLER_ID_CHARS = 256
DEFAULT_MCP_CALLER_ID = "mcp-client"
_TOOL_ARGUMENTS = frozenset({"prompt", "context", "caller_id"})


def _jsonrpc_error(req_id: Any, code: int, message: str, data: Any = None) -> dict:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def _jsonrpc_result(req_id: Any, result: Any) -> dict:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


#: Tool names accepted by MCP clients (Anthropic/OpenAI tool-name rule). An
#: agent id that does not match cannot be published verbatim: a client that
#: forwards tools/list unchanged to the model API gets a 400 back.
TOOL_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")

#: The colon in a plugin-qualified agent id is the only illegal character the
#: registries produce, so the mapping is a single reversible substitution. No
#: truncation: the longest shipped id is 42 characters (43 after substitution),
#: well inside the 64-character ceiling, and truncating would risk collapsing
#: two ids onto one tool name.
_ID_SEPARATOR = ":"
_TOOL_SEPARATOR = "__"


def tool_name_for_agent(agent_id: str) -> str:
    """Map an agent id to the tool name published in tools/list."""
    return agent_id.replace(_ID_SEPARATOR, _TOOL_SEPARATOR)


def agent_id_for_tool(tool_name: str) -> str:
    """Reverse of :func:`tool_name_for_agent`."""
    return tool_name.replace(_TOOL_SEPARATOR, _ID_SEPARATOR)


def _agent_for_tool_name(tool_name: str) -> AgentSpec | None:
    """Resolve a tool name from tools/call back to its registry entry.

    The raw agent id is accepted too, so a client that addresses the agent by
    its real id (or a registry whose ids need no mapping) keeps working.
    """
    return get_agent(tool_name) or get_agent(agent_id_for_tool(tool_name))


def _tool_for_agent(agent_id: str) -> dict:
    a = get_agent(agent_id)
    if not a:
        return {}
    return {
        "name": tool_name_for_agent(agent_id),
        "description": a.description,
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {
                    "type": "string",
                    "description": "The prompt/task to send to the agent",
                    "minLength": 1,
                    "maxLength": MAX_PROMPT_CHARS,
                },
                "context": {
                    "type": "string",
                    "description": "Optional additional context prepended to the prompt",
                    "maxLength": MAX_CONTEXT_CHARS,
                },
                "caller_id": {
                    "type": "string",
                    # Optional: the bridge uses DEFAULT_MCP_CALLER_ID when it is
                    # missing or empty, so the schema says so instead of
                    # requiring a value the bridge never demanded.
                    "description": (
                        "Identifier for the calling system (for audit/rate-limit); "
                        f"missing or empty means {DEFAULT_MCP_CALLER_ID!r}"
                    ),
                    "default": DEFAULT_MCP_CALLER_ID,
                    "maxLength": MAX_CALLER_ID_CHARS,
                },
            },
            "required": ["prompt"],
            "additionalProperties": False,
        },
        "annotations": {
            "title": agent_id,
            "trust_level": a.trust_level,
            "max_tokens": a.max_tokens,
        },
    }


def _validate_arguments(arguments: Any) -> tuple[dict, str | None]:
    """Check tools/call ``arguments`` against the published inputSchema.

    Returns ``(arguments, None)`` when valid, else ``({}, reason)``. Without
    this the bridge accepted unbounded prompt, context and caller_id values
    (REST bounds them through pydantic) and raised a 500 on a non-object.
    """
    if not isinstance(arguments, dict):
        return {}, "'arguments' must be an object"
    unknown = sorted(str(k) for k in arguments if k not in _TOOL_ARGUMENTS)
    if unknown:
        return {}, f"unknown argument(s): {', '.join(unknown)}"
    prompt = arguments.get("prompt")
    if not prompt or not isinstance(prompt, str):
        return {}, "'arguments.prompt' is required"
    if len(prompt) > MAX_PROMPT_CHARS:
        return {}, f"'arguments.prompt' exceeds {MAX_PROMPT_CHARS} characters"
    context = arguments.get("context")
    if context is not None:
        if not isinstance(context, str):
            return {}, "'arguments.context' must be a string"
        if len(context) > MAX_CONTEXT_CHARS:
            return {}, f"'arguments.context' exceeds {MAX_CONTEXT_CHARS} characters"
    caller_id = arguments.get("caller_id")
    if caller_id is not None and caller_id != "":
        if not isinstance(caller_id, str):
            return {}, "'arguments.caller_id' must be a string"
        if len(caller_id) > MAX_CALLER_ID_CHARS:
            return {}, f"'arguments.caller_id' exceeds {MAX_CALLER_ID_CHARS} characters"
    return arguments, None


@router.post("")
async def mcp_endpoint(
    request: Request,
    api_key: str = Depends(require_api_key),
) -> dict:
    """JSON-RPC 2.0 entrypoint for MCP method dispatch."""
    try:
        body = await request.json()
    except ValueError:
        # JSONDecodeError and UnicodeDecodeError are both ValueErrors.
        return _jsonrpc_error(None, -32700, "parse error: body is not valid JSON")
    if not isinstance(body, dict):
        return _jsonrpc_error(None, -32700, "parse error: body must be an object")
    if holds_unencodable_text(body):
        # A JSON "\ud800" escape decodes to a lone surrogate. Echoed in a
        # response (the id, a tool name, the agent's output) it cannot be
        # encoded and the call answered 500; in caller_id it made the audit
        # event unsendable. Refuse the body, like a body that is not UTF-8.
        return _jsonrpc_error(
            None, -32700, "parse error: body holds a lone surrogate escape, which is not valid Unicode"
        )
    req_id = body.get("id")
    method = body.get("method")
    params = body.get("params") or {}

    if method == "initialize":
        return _jsonrpc_result(
            req_id,
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {
                    "tools": {"listChanged": False},
                },
                "serverInfo": {
                    "name": "a2a-gateway-mcp-bridge",
                    "version": __version__,
                },
            },
        )

    if method == "tools/list":
        return _jsonrpc_result(
            req_id,
            {
                "tools": [_tool_for_agent(a["agent_id"]) for a in list_agents()],
            },
        )

    if method == "tools/call":
        # JSON-RPC allows params to be a list; .get() on one raises
        # AttributeError and 500s instead of returning an invalid-params error.
        if not isinstance(params, dict):
            return _jsonrpc_error(req_id, -32602, "invalid params: expected an object")
        tool_name = params.get("name")
        arguments = params.get("arguments") or {}
        if not tool_name or not isinstance(tool_name, str):
            return _jsonrpc_error(req_id, -32602, "invalid params: missing 'name'")
        agent = _agent_for_tool_name(tool_name)
        if not agent:
            return _jsonrpc_error(req_id, -32601, f"tool not found: {tool_name}")
        # Everything downstream (invoke, audit) addresses the agent by its
        # registry id, never by the published tool name.
        agent_id = agent.agent_id
        arguments, problem = _validate_arguments(arguments)
        if problem:
            return _jsonrpc_error(req_id, -32602, f"invalid params: {problem}")
        prompt = arguments["prompt"]
        caller_id = arguments.get("caller_id") or DEFAULT_MCP_CALLER_ID
        # Trust level check — derived from the presented API key, not from a
        # caller-supplied header. Reading X-Trust-Level let any holder of a
        # valid key self-assert elevated trust (same bypass as the REST path).
        if agent.trust_level == "elevated" and not is_elevated_key(api_key):
            return _jsonrpc_error(
                req_id,
                -32603,
                f"agent {tool_name} requires elevated trust; the presented "
                "API key is not authorised for elevated-trust agents",
            )
        # Rate limit
        try:
            rate_limiter.check(caller_id, api_key)
        except HTTPException as exc:
            return _jsonrpc_error(req_id, -32429, exc.detail)

        # Authorization through AAB, exactly as on the REST path (src/authz.py).
        try:
            child_chain = await authz.authorize_invoke(request.headers, agent_id, agent.classification)
        except authz.AuthzDenied as exc:
            return _jsonrpc_error(req_id, -32603, f"not authorized: {exc.body.get('reason')}", exc.body)
        authz.current_child_chain.set(child_chain)

        # Audit + invoke (synchronous over MCP)
        job_id = uuid.uuid4().hex
        await emit_audit_event(
            category="agent.dispatch",
            event="invoke_start",
            agent_id=agent_id,
            caller_id=caller_id,
            job_id=job_id,
            trust_level=agent.trust_level,
            extra={"channel": "mcp", "prompt_len": len(prompt)},
        )

        try:
            # One read of each field, inside this try (see src/main.py).
            result = checked_result(await invoke_agent(agent_id, prompt, arguments.get("context")))
        except asyncio.CancelledError:
            # A BaseException, so the handler below never saw it: the call
            # failed with no closing audit event. Close the trail first.
            await emit_audit_event(
                category="agent.dispatch",
                event="invoke_error",
                agent_id=agent_id,
                caller_id=caller_id,
                job_id=job_id,
                trust_level=agent.trust_level,
                extra={"channel": "mcp", "error": "cancelled"},
            )
            logger.warning("agent invocation was cancelled for job %s", job_id)
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                raise
            return _jsonrpc_error(req_id, -32603, "agent invocation failed")
        except Exception as exc:  # noqa: BLE001
            # An interrupt raised while describing exc is re-raised once the
            # trail is closed (src/main.py does the same).
            interrupts: list[BaseException] = []
            await emit_audit_event(
                category="agent.dispatch",
                event="invoke_error",
                agent_id=agent_id,
                caller_id=caller_id,
                job_id=job_id,
                trust_level=agent.trust_level,
                extra={"channel": "mcp", "error": describe_exception(exc, interrupts)},
            )
            # The exception text can carry adapter internals and upstream
            # errors; keep it in the audit record above, not in the JSON-RPC
            # response (CodeQL py/stack-trace-exposure).
            # describe_repr, not %r: a custom __repr__ can raise any
            # BaseException. The logger's single-line filter (src/log_safety.py)
            # escapes what it returns, so the exception cannot forge log lines.
            logger.warning(
                "agent invocation failed for job %s: %s", job_id, describe_repr(exc, interrupts)
            )
            if interrupts:
                raise interrupts[0]
            return _jsonrpc_error(req_id, -32603, "agent invocation failed")
        except BaseException as exc:
            # Neither an Exception nor CancelledError (see src/main.py): close
            # the trail, then re-raise the PROPAGATE ones.
            # class_name, not type(exc).__name__: a metaclass can make the
            # name raise or unformattable, which gave a 500 with no closing event.
            interrupts = []
            name = class_name(exc, interrupts)
            await close_trail(
                emit_audit_event(
                    category="agent.dispatch",
                    event="invoke_error",
                    agent_id=agent_id,
                    caller_id=caller_id,
                    job_id=job_id,
                    trust_level=agent.trust_level,
                    extra={"channel": "mcp", "error": f"interrupted: {name}"},
                ),
                exc,
            )
            logger.error("agent invocation for job %s was interrupted by %s", job_id, name)
            # is_interrupt, not isinstance: see src/main.py.
            if is_interrupt(exc):
                raise
            if interrupts:
                raise interrupts[0]
            return _jsonrpc_error(req_id, -32603, "agent invocation failed")

        await emit_audit_event(
            category="agent.dispatch",
            event="invoke_complete" if result.success else "invoke_failed",
            agent_id=agent_id,
            caller_id=caller_id,
            job_id=job_id,
            trust_level=agent.trust_level,
            extra={
                "channel": "mcp",
                "success": result.success,
                "return_code": result.return_code,
            },
        )

        # A failed run that wrote output: the error comes first (it carries the
        # reference id the operator matches to the gateway log), then the output.
        if not result.success and result.output and result.error:
            text = f"{result.error}\n\n{result.output}"
        else:
            text = result.output if result.output else (result.error or "(no output)")

        return _jsonrpc_result(
            req_id,
            {
                "content": [
                    {
                        "type": "text",
                        "text": text,
                    }
                ],
                "isError": not result.success,
            },
        )

    return _jsonrpc_error(req_id, -32601, f"method not found: {method}")
