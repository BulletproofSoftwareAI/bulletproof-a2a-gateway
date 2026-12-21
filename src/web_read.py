"""Page reads through the authz broker's web adapter (``POST /api/v1/web/read``).

The route is a policy enforcement point for one capability, ``web.read:get``. It does
not fetch anything itself: it hands the URL to ``aab.pep.web.WebAdapter.read`` from
bulletproof-authz-broker (pinned in requirements.in), which

1. asks the broker's ``POST /v1/decide`` for ``web.read:get`` on the URL, with reach
   ``web:<host>``, as the calling agent (its ``X-AAB-Principal``, and its
   ``X-AAB-Delegation`` chain when it acts for another agent); anything but a signed,
   verified allow for this exact request is a refusal, and so is an allow that carries an
   obligation;
2. refuses, before anything leaves the process, a URL that is not http(s), carries
   credentials, uses a port outside the allowed list, or names or resolves to an address
   that is not public;
3. fetches the page through bulletproof-markdown-for-agents (``GET /md?url=``) and refuses
   a page the converter blocked (``403`` with ``X-Injection-Blocked``), any other converter
   status, and content over the size limit;
4. refuses content that is not inside one intact, nonced ``<untrusted-web-content>``
   envelope.

Only then does the caller get the page, still framed. The broker records the decision
and what the adapter saw (its observations); this route keeps no copy.

Settings (environment, read on every request; the names follow the broker policy's
``web`` section):

``AAB_WEB_CONVERTER_URL``  the converter's base URL (``web.converter_url``). Unset: the
                           route answers 503 and fetches nothing.
``AAB_WEB_ALLOWED_PORTS``  comma-separated ports a page URL may use (default ``80,443``).
``AAB_WEB_MAX_BYTES``      largest converter response accepted (default ``5000000``).
``AAB_WEB_TIMEOUT_S``      converter timeout in seconds (default ``30``).

The broker connection is the invoke path's: ``AAB_URL``, ``AAB_NODE_ID``,
``AAB_PEP_TOKEN`` and ``AAB_TIMEOUT_S``. Without ``AAB_URL`` the route refuses every
read whatever ``AAB_REQUIRED`` says: there is no unauthorized mode.
"""

from __future__ import annotations

import os
import re
import socket
from typing import Any, Callable, Optional

import httpx
from aab.crypto import CryptoError
from aab.pep.client import UNAVAILABLE, PepClient
from aab.pep.web import WebAdapter, WebDenied, WebIngestError
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, ValidationError
from starlette.concurrency import run_in_threadpool

from . import authz
from .adapters.mcp_bridge import MAX_CALLER_ID_CHARS
from .auth import require_api_key
from .log_safety import escape_controls, get_logger
from . import rate_limiter as _rate_limiter

logger = get_logger(__name__)

router = APIRouter()

MAX_URL_CHARS = 4096
# The broker's own check of web.converter_url (aab.policy): http(s), no credentials.
_CONVERTER_URL = re.compile(r"^https?://[^\s/@]+(/[^\s]*)?\Z")

#: Test hooks: httpx transports for the broker and the converter, and the resolver the
#: address check uses (None = the network and socket.getaddrinfo).
_pep_transport: Optional[httpx.BaseTransport] = None
_converter_transport: Optional[httpx.BaseTransport] = None
_resolver: Optional[Callable[..., Any]] = None


class WebReadRequest(BaseModel):
    url: str = Field(..., min_length=1, max_length=MAX_URL_CHARS, description="The http(s) page to read")
    caller_id: str = Field(..., min_length=1, max_length=MAX_CALLER_ID_CHARS, description="Identifier for the calling system")


class WebReadResponse(BaseModel):
    content_id: str
    url: str
    content: str = Field(..., description="The converter's markdown, inside its untrusted-web-content envelope")
    nonce: str
    flagged: bool = Field(..., description="The converter marked the page untrusted: true")
    content_sha256: str
    decision_id: Optional[str]


def _refuse(status: int, refused: str, reason: str, decision: Any = None) -> HTTPException:
    body: dict[str, Any] = {"refused": refused, "reason": reason}
    if decision is not None:
        body["decision_id"] = decision.decision_id
        if decision.escalation_id:
            body["escalation_id"] = decision.escalation_id
    return HTTPException(status_code=status, detail=body)


def _settings() -> dict:
    """The adapter's ``web`` settings, or a 503 naming what is wrong."""
    url = os.environ.get("AAB_WEB_CONVERTER_URL", "").strip()
    if not url:
        raise _refuse(503, "not_configured", "page reads are not configured: AAB_WEB_CONVERTER_URL is not set")
    if not _CONVERTER_URL.match(url):
        raise _refuse(503, "not_configured", "AAB_WEB_CONVERTER_URL must be an http(s) URL without credentials")
    try:
        ports = [int(p) for p in os.environ.get("AAB_WEB_ALLOWED_PORTS", "80,443").split(",") if p.strip()]
        max_bytes = int(os.environ.get("AAB_WEB_MAX_BYTES", "5000000"))
        timeout_s = float(os.environ.get("AAB_WEB_TIMEOUT_S", "30"))
    except ValueError:
        raise _refuse(503, "not_configured", "AAB_WEB_ALLOWED_PORTS, AAB_WEB_MAX_BYTES and AAB_WEB_TIMEOUT_S must be numbers") from None
    # The broker policy's bounds for the same keys (aab.policy).
    if not ports or not all(1 <= p <= 65535 for p in ports) or not 1024 <= max_bytes <= 100_000_000 or not 0 < timeout_s <= 300:
        raise _refuse(503, "not_configured", "AAB_WEB_ALLOWED_PORTS, AAB_WEB_MAX_BYTES or AAB_WEB_TIMEOUT_S is out of range")
    return {"converter_url": url, "allowed_ports": ports, "max_bytes": max_bytes, "timeout_s": timeout_s}


def _caller(headers) -> tuple[dict, list]:
    principal = authz._decode(headers.get(authz.PRINCIPAL_HEADER), "X-AAB-Principal")
    if not isinstance(principal, dict):
        raise authz.AuthzDenied(401, {"decision": "deny", "reason": "X-AAB-Principal header is required"})
    chain = authz._decode(headers.get(authz.DELEGATION_HEADER), "X-AAB-Delegation") or []
    if not isinstance(chain, list) or not all(isinstance(x, dict) for x in chain):
        raise authz.AuthzDenied(400, {"decision": "deny", "reason": "X-AAB-Delegation must be a list of links"})
    return principal, chain


def _read(url: str, principal: dict, chain: list, web: dict):
    """Run the adapter (blocking: called in the thread pool)."""
    try:
        timeout = float(os.environ.get("AAB_TIMEOUT_S", "0.5"))
        pep = PepClient(
            os.environ["AAB_URL"].strip(),
            os.environ["AAB_PEP_TOKEN"].strip(),
            os.environ["AAB_NODE_ID"].strip(),
            timeout_s=timeout,
            transport=_pep_transport,
        )
    except (CryptoError, ValueError):
        raise _refuse(503, "not_configured", "AAB_NODE_ID must be the broker's did:key and AAB_TIMEOUT_S a number") from None
    adapter = None
    try:
        adapter = WebAdapter.from_policy(
            pep,
            lambda: principal,
            web,
            resolver=_resolver or socket.getaddrinfo,
            transport=_converter_transport,
        )
        return adapter.read(url, chain=chain)
    finally:
        # Neither class has a close(); their httpx clients are closed here so a request
        # leaves no connection behind.
        if adapter is not None:
            adapter._http.close()
        pep._http.close()


@router.post("/api/v1/web/read", response_model=WebReadResponse, tags=["Web"])
async def web_read(request: WebReadRequest, http_request: Request, api_key: str = Depends(require_api_key)):
    """Read one page for the calling agent, authorized by the broker, framed by the converter."""
    _rate_limiter.rate_limiter.check(request.caller_id)  # the module attribute: tests reload it
    if not authz.enabled():
        raise _refuse(503, "not_configured", "page reads need the authorization broker: AAB_URL is not configured")
    if not (os.environ.get("AAB_NODE_ID", "").strip() and os.environ.get("AAB_PEP_TOKEN", "").strip()):
        raise _refuse(503, "not_configured", "AAB_NODE_ID and AAB_PEP_TOKEN must be set with AAB_URL")
    web = _settings()
    try:
        principal, chain = _caller(http_request.headers)
    except authz.AuthzDenied as exc:
        raise HTTPException(status_code=exc.status, detail=exc.body) from None

    who = escape_controls(str(principal.get("agent_class")))[:128]
    try:
        content = await run_in_threadpool(_read, request.url, principal, chain, web)
    except ValidationError:
        # aab's DecideRequest refused the principal or the chain before any call.
        raise _refuse(400, "request", "X-AAB-Principal or X-AAB-Delegation does not match the broker's decision contract") from None
    except WebDenied as exc:
        d = exc.decision
        if d is None:
            refused, status = "policy", 403
        elif d.fail_closed and d.reason == UNAVAILABLE:
            refused, status = "broker_unavailable", 503
        elif d.allowed:
            # Allowed by policy, refused by the adapter: an unfulfillable obligation, or
            # the address check.
            refused = "obligation" if d.obligations else "address"
            status = 403
        else:
            refused, status = ("escalated" if d.decision == "escalate" else "policy"), 403
        logger.info("web read refused (%s) for agent class %s: %s", refused, who, escape_controls(exc.reason)[:200])
        raise _refuse(status, refused, exc.reason, d) from None
    except WebIngestError as exc:
        logger.info("web read refused (content) for agent class %s: %s", who, escape_controls(str(exc))[:200])
        raise _refuse(502, "content", str(exc)) from None

    logger.info("web read allowed for agent class %s: %s (%s)", who, content.content_id, content.read_decision_id)
    return WebReadResponse(
        content_id=content.content_id,
        url=content.url,
        content=content.data,
        nonce=content.nonce,
        flagged=content.flagged,
        content_sha256=content.content_sha256,
        decision_id=content.read_decision_id,
    )
