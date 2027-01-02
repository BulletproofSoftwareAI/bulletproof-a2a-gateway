"""A2A Agent Interoperability Gateway — FastAPI application.

Exposes the agents declared in the capabilities registry to external callers
over REST, the A2A agent card, and an MCP bridge.
"""

import asyncio
import os
import logging
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, Optional

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from src import __version__
from src.agents import get_agent, list_agents
from src.adapters.mcp_bridge import (
    MAX_CALLER_ID_CHARS,
    MAX_CONTEXT_CHARS,
    MAX_PROMPT_CHARS,
    router as mcp_router,
)
from src import audit as audit_module
from src import health_v1
from src.audit import close_trail, emit_audit_event
from src.auth import _load_api_keys, require_api_key, is_elevated_key
from src import authz
from src import web_read
from src.web_read import router as web_read_router
from src.invoker import InvocationResult, checked_result, invoke_agent, kill_running_commands  # noqa: F401 - tests build results from main
from src.log_safety import get_logger
from src.rate_limiter import rate_limiter
from src.text_safety import (
    class_name,
    describe_exception,
    describe_traceback,
    is_interrupt,
    replace_unencodable,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
# Every record from this logger, traceback included, renders as one line.
logger = get_logger(__name__)


def _lg(value: object, limit: int = 200) -> str:
    """Render an untrusted value safe for a single log line.

    agent_id and caller_id come from the request body. CR/LF in either forges
    additional log entries (CodeQL py/log-injection).
    """
    text = str(value)
    text = text.replace("\r", "\\r").replace("\n", "\\n")
    text = "".join(ch if ch.isprintable() else "\\x%02x" % ord(ch) for ch in text)
    return text[:limit] + ("…" if len(text) > limit else "")

SERVICE_VERSION = __version__


# --- Job storage (in-memory) ---

class JobStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class JobRecord(BaseModel):
    job_id: str
    agent_id: str
    caller_id: str
    status: JobStatus = JobStatus.PENDING
    result: Optional[str] = None
    error: Optional[str] = None
    created_at: str = ""
    completed_at: Optional[str] = None


_jobs: Dict[str, JobRecord] = {}


# --- Request/Response models ---

class InvokeRequest(BaseModel):
    # Limits shared with the MCP bridge, so both channels accept the same input.
    prompt: str = Field(..., min_length=1, max_length=MAX_PROMPT_CHARS, description="The prompt to send to the agent")
    context: Optional[str] = Field(None, max_length=MAX_CONTEXT_CHARS, description="Optional additional context")
    caller_id: str = Field(..., min_length=1, max_length=MAX_CALLER_ID_CHARS, description="Identifier for the calling system; self-declared, not verified")


class InvokeResponse(BaseModel):
    job_id: str
    status: str


class JobResponse(BaseModel):
    job_id: str
    agent_id: str
    caller_id: str
    status: str
    result: Optional[str] = None
    error: Optional[str] = None
    created_at: str
    completed_at: Optional[str] = None


# --- Background task for agent invocation ---

async def _run_agent_job(
    job_id: str,
    agent_id: str,
    prompt: str,
    context: Optional[str],
    caller_id: str,
    trust_level: str,
    child_chain: Optional[list] = None,
) -> None:
    """Background task that runs an agent invocation and updates the job record."""
    # The delegation chain the invoked agent acts under (src/authz.py).
    authz.current_child_chain.set(child_chain)
    job = _jobs.get(job_id)
    if not job:
        logger.error("Job %s not found in store", job_id)
        return

    job.status = JobStatus.RUNNING
    try:
        # checked_result reads each field of what invoke_agent returned exactly
        # once, inside this try, and returns a plain copy: a result whose
        # field is a property that raises (or answers True, then raises) left
        # the job RUNNING with no closing event when it was read again below.
        # A wrong type or unencodable text raises here, so the job still ends
        # FAILED with a closing audit event. Only the copy is read after this.
        result = checked_result(await invoke_agent(agent_id, prompt, context))
    except asyncio.CancelledError:
        # A BaseException, so the handler below never saw it: the job stayed
        # RUNNING with only invoke_start. End it and close the audit trail.
        error_id = uuid.uuid4().hex
        job.status = JobStatus.FAILED
        job.error = f"agent invocation was cancelled (reference {error_id})"
        job.completed_at = datetime.now(timezone.utc).isoformat()
        await emit_audit_event(
            category="agent.dispatch",
            event="invoke_error",
            agent_id=agent_id,
            caller_id=caller_id,
            job_id=job_id,
            trust_level=trust_level,
            extra={"channel": "rest", "error": "cancelled", "error_id": error_id},
        )
        logger.warning("Job %s was cancelled (reference %s)", job_id, error_id)
        task = asyncio.current_task()
        if task is not None and task.cancelling():
            # The task itself is being cancelled (shutdown): let that proceed.
            raise
        return
    except Exception as exc:  # noqa: BLE001
        # Without this the job stays RUNNING forever on any unexpected error,
        # and a poller waiting on it never learns the work failed.
        # The exception text can carry paths, upstream URLs and other
        # internals, and any key holder can poll the job: the caller gets a
        # reference id, the detail stays in this log and the audit record
        # (CodeQL py/stack-trace-exposure).
        error_id = uuid.uuid4().hex
        # The job ends first: nothing below can leave it RUNNING.
        job.status = JobStatus.FAILED
        job.error = f"internal error (reference {error_id}); the detail is in the gateway log"
        job.completed_at = datetime.now(timezone.utc).isoformat()
        # describe_exception, not str(): an executor's __str__ can raise (any
        # BaseException) or return a non-str, which raised here and left the
        # job RUNNING. An interrupt raised while describing is re-raised below.
        interrupts: list[BaseException] = []
        detail = describe_exception(exc, interrupts)
        # Close the audit trail the invoke_start event opened, as the MCP
        # path does, before anything else reads the exception: otherwise the
        # sink never learns this job ended.
        await emit_audit_event(
            category="agent.dispatch",
            event="invoke_error",
            agent_id=agent_id,
            caller_id=caller_id,
            job_id=job_id,
            trust_level=trust_level,
            extra={"channel": "rest", "error": detail, "error_id": error_id},
        )
        # The traceback is rendered here, not by logger.exception: formatting
        # it reads the exception's __notes__ and its class's __qualname__ and
        # __module__, any of which can raise a BaseException. The log filter
        # folds it onto the one line.
        logger.error(
            "Job %s failed with an unhandled error (reference %s): %s\n%s",
            job_id,
            error_id,
            _lg(detail, 2000),
            describe_traceback(exc, interrupts),
        )
        if interrupts:
            raise interrupts[0]
        return
    except BaseException as exc:
        # Neither an Exception nor CancelledError: KeyboardInterrupt,
        # SystemExit, GeneratorExit, or an executor's own BaseException
        # subclass. Each left the job RUNNING with only invoke_start. End it
        # and close the audit trail, then re-raise the PROPAGATE ones so an
        # interrupt or exit is never swallowed.
        error_id = uuid.uuid4().hex
        job.status = JobStatus.FAILED
        job.error = f"agent invocation was interrupted (reference {error_id})"
        job.completed_at = datetime.now(timezone.utc).isoformat()
        # class_name, not type(exc).__name__: a metaclass can make the name
        # raise or unformattable, which left the job RUNNING or unclosed.
        interrupts = []
        name = class_name(exc, interrupts)
        await close_trail(
            emit_audit_event(
                category="agent.dispatch",
                event="invoke_error",
                agent_id=agent_id,
                caller_id=caller_id,
                job_id=job_id,
                trust_level=trust_level,
                extra={
                    "channel": "rest",
                    "error": f"interrupted: {name}",
                    "error_id": error_id,
                },
            ),
            exc,
        )
        logger.error("Job %s was interrupted by %s (reference %s)", job_id, name, error_id)
        # is_interrupt, not isinstance(exc, PROPAGATE): isinstance reads
        # exc.__class__, which an executor's exception can make raise.
        if is_interrupt(exc):
            raise
        if interrupts:
            raise interrupts[0]
        return

    if result.success:
        job.status = JobStatus.COMPLETED
        job.result = result.output
    else:
        job.status = JobStatus.FAILED
        job.error = result.error
        if result.output:
            job.result = result.output

    job.completed_at = datetime.now(timezone.utc).isoformat()
    logger.info("Job %s finished with status %s", job_id, job.status)

    await emit_audit_event(
        category="agent.dispatch",
        event="invoke_complete" if result.success else "invoke_failed",
        agent_id=agent_id,
        caller_id=caller_id,
        job_id=job_id,
        trust_level=trust_level,
        extra={
            "channel": "rest",
            "success": result.success,
            "return_code": result.return_code,
        },
    )


# --- App lifecycle ---

@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("A2A Gateway starting — %d agents registered", len(list_agents()))
    yield
    logger.info("A2A Gateway shutting down")
    kill_running_commands()
    web_read.close()


# --- FastAPI application ---

app = FastAPI(
    title="A2A Agent Interoperability Gateway",
    description=(
        "Exposes the agents declared in the capabilities registry to external "
        "callers via REST, the A2A agent card, and an MCP bridge."
    ),
    version=SERVICE_VERSION,
    lifespan=lifespan,
    # FastAPI serves these without authentication by default. Only /health and
    # /.well-known/agent.json are public (SECURITY.md), so they are off; the
    # schema is still available in-process via app.openapi().
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)

# MCP bridge — exposes the agents as MCP tools at /mcp
app.include_router(mcp_router)
# Page reads through the authz broker's web adapter (src/web_read.py)
app.include_router(web_read_router)


@app.exception_handler(RequestValidationError)
async def _validation_error(_request: Request, exc: RequestValidationError) -> JSONResponse:
    """FastAPI's 422 response, with text the response encoder can always encode.

    The default handler echoes the rejected input, and a JSON ``\\ud800`` escape
    decodes to a lone surrogate that cannot be encoded as UTF-8, so a request
    pydantic had correctly refused answered 500 instead of 422.
    """
    return JSONResponse(
        status_code=422,
        content={"detail": replace_unencodable(jsonable_encoder(exc.errors()))},
    )


# --- Endpoints ---

@app.get("/health", tags=["System"])
async def health_check():
    """health/v1 (src/health_v1.py), no authentication required. The agent registry is
    required; API keys, the authorization broker and the audit sink are optional. Built from
    in-process state: no call to the broker or the sink. The older fields are kept."""
    checks = []
    try:
        agent_count = len(list_agents())
        checks.append(health_v1.check("registry", "ok", f"{agent_count} agents"))
    except Exception as exc:  # noqa: BLE001 — a broken registry is the answer, not a 500
        agent_count = 0
        checks.append(health_v1.check("registry", "down", type(exc).__name__))
    checks.append(health_v1.check("api_keys", "ok", f"{len(_load_api_keys())} configured") if _load_api_keys() else
                  health_v1.check("api_keys", "off", "not configured; API routes refuse every request"))
    if not authz.enabled():
        checks.append(health_v1.check("authz_broker", "off", "not configured"))
    elif not (os.environ.get("AAB_NODE_ID", "").strip() and os.environ.get("AAB_PEP_TOKEN", "").strip()):
        checks.append(health_v1.check("authz_broker", "degraded", "node id or PEP token missing; invokes denied"))
    elif authz._outage:
        checks.append(health_v1.check("authz_broker", "degraded",
                                      f"unreachable; {int(authz._outage.get('denied_count', 0))} invokes denied"))
    elif (web_outage := web_read.broker_outage()) is not None:
        checks.append(health_v1.check("authz_broker", "degraded",
                                      f"unreachable; {int(web_outage.get('denied_count', 0))} page reads denied"))
    else:
        checks.append(health_v1.check("authz_broker", "ok", "no outage"))
    last = audit_module.SINK_STATUS["last"]
    if not os.environ.get("A2A_AUDIT_EVENT_ROUTER_TOKEN", "").strip():
        checks.append(health_v1.check("audit_sink", "off", "not configured"))
    elif last is None:
        checks.append(health_v1.check("audit_sink", "ok", "no event yet"))
    elif last == "ok":
        checks.append(health_v1.check("audit_sink", "ok", "last event delivered"))
    else:
        checks.append(health_v1.check("audit_sink", "degraded", f"last event failed ({last})"))
    body, code = health_v1.document("a2a-gateway", SERVICE_VERSION, checks, extra={
        "service": "a2a-gateway",
        "agent_count": agent_count,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    })
    return JSONResponse(body, status_code=code, headers=health_v1.HEADERS)


@app.get("/api/v1/agents", tags=["Agents"])
async def discover_agents(api_key: str = Depends(require_api_key)):
    """Discover all available agents and their capabilities."""
    return {
        "agents": list_agents(),
        "count": len(list_agents()),
    }


@app.post(
    "/api/v1/agents/{agent_id}/invoke",
    response_model=InvokeResponse,
    status_code=status.HTTP_202_ACCEPTED,
    tags=["Agents"],
)
async def invoke_agent_endpoint(
    agent_id: str,
    request: InvokeRequest,
    background_tasks: BackgroundTasks,
    http_request: Request,
    api_key: str = Depends(require_api_key),
):
    """Invoke an agent asynchronously.

    Returns a job_id that can be polled for results.
    """
    # Rate limit by API key and by caller_id
    rate_limiter.check(request.caller_id, api_key)

    # Validate agent exists
    agent = get_agent(agent_id)
    if not agent:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Agent '{agent_id}' not found. Use GET /api/v1/agents to discover available agents.",
        )

    # Trust level check — elevated agents require an API key that is itself
    # authorised for elevated trust.
    #
    # This previously read the X-Trust-Level request header, which the caller
    # supplies: anyone holding any valid API key could send
    # "X-Trust-Level: elevated" and invoke an elevated agent. Trust is now
    # derived from the presented credential (ELEVATED_API_KEYS), which the
    # caller cannot influence. Enforced identically on the MCP path
    # (see adapters/mcp_bridge.py).
    if agent.trust_level == "elevated" and not is_elevated_key(api_key):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                f"Agent '{agent_id}' requires elevated trust; the presented "
                "API key is not authorised for elevated-trust agents."
            ),
        )

    # Authorization: every invoke blocks on the AAB control plane when it is
    # configured (src/authz.py). After the trust check, so a standard key is
    # still refused an elevated agent without a round trip.
    try:
        child_chain = await authz.authorize_invoke(http_request.headers, agent_id, agent.classification)
    except authz.AuthzDenied as exc:
        raise HTTPException(status_code=exc.status, detail=exc.body) from None

    # Create job
    job_id = str(uuid.uuid4())
    job = JobRecord(
        job_id=job_id,
        agent_id=agent_id,
        caller_id=request.caller_id,
        status=JobStatus.PENDING,
        created_at=datetime.now(timezone.utc).isoformat(),
    )
    _jobs[job_id] = job

    # Emit invoke_start audit event (best-effort)
    await emit_audit_event(
        category="agent.dispatch",
        event="invoke_start",
        agent_id=agent_id,
        caller_id=request.caller_id,
        job_id=job_id,
        trust_level=agent.trust_level,
        extra={"channel": "rest", "prompt_len": len(request.prompt)},
    )

    # Dispatch background invocation
    background_tasks.add_task(
        _run_agent_job,
        job_id,
        agent_id,
        request.prompt,
        request.context,
        request.caller_id,
        agent.trust_level,
        child_chain,
    )

    logger.info("Job %s created for agent %s by caller %s", job_id, _lg(agent_id), _lg(request.caller_id))

    return InvokeResponse(job_id=job_id, status=job.status.value)


@app.get(
    "/api/v1/jobs/{job_id}",
    response_model=JobResponse,
    tags=["Jobs"],
)
async def get_job_status(
    job_id: str,
    api_key: str = Depends(require_api_key),
):
    """Poll for the status and result of an agent invocation job."""
    job = _jobs.get(job_id)
    if not job:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Job '{job_id}' not found",
        )

    return JobResponse(
        job_id=job.job_id,
        agent_id=job.agent_id,
        caller_id=job.caller_id,
        status=job.status.value,
        result=job.result,
        error=job.error,
        created_at=job.created_at,
        completed_at=job.completed_at,
    )


# --- A2A Agent Card Discovery (public, no auth) ---

@app.get("/.well-known/agent.json", tags=["Discovery"])
async def agent_card():
    """A2A Agent Card discovery endpoint.

    Returns the gateway's capability card per the A2A protocol standard.
    No authentication required — this is a public discovery endpoint.

    Each agent card publishes ``capabilities`` (the task types the agent
    serves) and NOT its tool list. Two reasons, and both matter:

    1. Correctness. A caller filters discovery by capability with an exact
       string comparison, so publishing ``allowed_tools`` here meant a filter
       for a task type matched nothing while a filter for "Read" matched
       almost everything.
    2. Disclosure. This endpoint takes no authentication. The tool list says
       which agents can run Bash or write files, and it stays behind the API
       key on ``GET /api/v1/agents``.
    """
    agents = list_agents()
    limits = {
        "requests_per_minute": rate_limiter.max_requests,  # per caller_id
        "requests_per_minute_per_key": rate_limiter.max_requests_per_key,
    }
    agent_cards = [
        {
            "id": a["agent_id"],
            "name": a["agent_id"],
            "description": a["description"],
            "capabilities": a["capabilities"],
            "endpoint": f"/api/v1/agents/{a['agent_id']}/invoke",
            "trust_level": a["trust_level"],
            "rate_limit": dict(limits),
        }
        for a in agents
    ]

    return {
        "name": "A2A Agent Interoperability Gateway",
        "version": SERVICE_VERSION,
        "description": (
            f"A2A Agent Interoperability Gateway exposing {len(agents)} agent(s)"
        ),
        "protocol_version": "0.2.0",
        "capabilities": [
            "task_execution",
            "capability_discovery",
            "async_polling",
        ],
        "authentication": {
            "type": "api_key",
            "header": "X-API-Key",
        },
        "rate_limits": dict(limits),
        "agents": agent_cards,
    }
