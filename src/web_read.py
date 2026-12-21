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
``AAB_PEP_TOKEN`` and ``AAB_TIMEOUT_S``, plus ``AAB_OUTAGE_JOURNAL`` (optional file the
adapter's client appends outage records to). Without ``AAB_URL`` the route refuses every
read whatever ``AAB_REQUIRED`` says: there is no unauthorized mode.

One broker client serves every read of the process (it is thread-safe), so an outage is
journaled across requests, reported to the broker's ``/v1/outages`` once it answers again,
and shown by ``/health``. At most ``MAX_CONCURRENT_READS`` reads run at once; the rest
wait their turn without holding a worker thread.
"""

from __future__ import annotations

import asyncio
import os
import re
import socket
import threading
from typing import Any, Callable, Optional

import httpx
from aab.pep.client import UNAVAILABLE, UNVERIFIED, OutageJournal, PepClient
from aab.pep.web import WebAdapter, WebDenied, WebIngestError
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, ValidationError
from starlette.concurrency import run_in_threadpool

from . import authz
from . import rate_limiter as _rate_limiter
from .adapters.mcp_bridge import MAX_CALLER_ID_CHARS
from .auth import require_api_key
from .log_safety import escape_controls, get_logger

logger = get_logger(__name__)

router = APIRouter()

# The adapter sends the broker at most 2048 characters of the URL as the resource id; a
# longer URL would be fetched in full under a decision about a truncated one.
MAX_URL_CHARS = 2048
MAX_CONCURRENT_READS = 8
# The broker's own check of web.converter_url (aab.policy): http(s), no credentials.
_CONVERTER_URL = re.compile(r"^https?://[^\s/@]+(/[^\s]*)?\Z")

#: Test hooks: httpx transports for the broker and the converter, and the resolver the
#: address check uses (None = the network and socket.getaddrinfo).
_pep_transport: Optional[httpx.BaseTransport] = None
_converter_transport: Optional[httpx.BaseTransport] = None
_resolver: Optional[Callable[..., Any]] = None

_lock = threading.Lock()
# (settings key, PepClient, the transport this module owns or None)
_client: Optional[tuple[tuple, PepClient, Optional[httpx.HTTPTransport]]] = None
_slots: Optional[asyncio.Semaphore] = None
_slots_loop: Optional[asyncio.AbstractEventLoop] = None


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
    # A decision that failed verification carries no id worth repeating.
    if decision is not None and decision.reason != UNVERIFIED:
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


def _close(entry) -> None:
    _, _, transport = entry
    if transport is not None:
        transport.close()


def pep_client() -> PepClient:
    """The process's broker client for the current settings (rebuilt when they change)."""
    global _client
    key = (
        os.environ.get("AAB_URL", "").strip(),
        os.environ.get("AAB_PEP_TOKEN", "").strip(),
        os.environ.get("AAB_NODE_ID", "").strip(),
        os.environ.get("AAB_TIMEOUT_S", "0.5"),
        os.environ.get("AAB_OUTAGE_JOURNAL") or None,
        id(_pep_transport),
    )
    with _lock:
        if _client is not None and _client[0] == key:
            return _client[1]
        owned = None
        try:
            owned = None if _pep_transport is not None else httpx.HTTPTransport()
            pep = PepClient(key[0], key[1], key[2], timeout_s=float(key[3]), journal=OutageJournal(key[4]),
                            transport=_pep_transport or owned)
        except Exception:  # noqa: BLE001 - any bad setting is a refusal, never a 500
            if owned is not None:
                owned.close()
            raise _refuse(503, "not_configured", "AAB_URL, AAB_NODE_ID (the broker's did:key) or AAB_TIMEOUT_S is not usable") from None
        if _client is not None:
            _close(_client)
        _client = (key, pep, owned)
        return pep


def broker_outage() -> Optional[dict]:
    """The open outage the page-read client has journaled, if any (for /health)."""
    entry = _client
    return entry[1].journal.open if entry is not None else None


def close() -> None:
    """Close the broker client (application shutdown)."""
    global _client
    with _lock:
        if _client is not None:
            _close(_client)
            _client = None


def _read(url: str, principal: dict, chain: list, web: dict, pep: PepClient):
    """Run the adapter (blocking: called in the thread pool)."""
    owned = None if _converter_transport is not None else httpx.HTTPTransport()
    try:
        try:
            adapter = WebAdapter.from_policy(
                pep,
                lambda: principal,
                web,
                resolver=_resolver or socket.getaddrinfo,
                transport=_converter_transport or owned,
            )
        except Exception:  # noqa: BLE001
            raise _refuse(503, "not_configured", "AAB_WEB_CONVERTER_URL is not usable") from None
        return adapter.read(url, chain=chain)
    finally:
        # The converter client's connections close with the transport this request made.
        if owned is not None:
            owned.close()


def _slot() -> asyncio.Semaphore:
    global _slots, _slots_loop
    loop = asyncio.get_running_loop()
    if _slots is None or _slots_loop is not loop:
        _slots, _slots_loop = asyncio.Semaphore(MAX_CONCURRENT_READS), loop
    return _slots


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
    pep = pep_client()

    who = escape_controls(str(principal.get("agent_class")))[:128]
    try:
        async with _slot():
            content = await run_in_threadpool(_read, request.url, principal, chain, web, pep)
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
