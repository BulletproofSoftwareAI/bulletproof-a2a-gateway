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
   that is not public (this route refuses a URL with credentials, one that is not http(s),
   one without a host and one with a port that is not 1-65535 before step 1, so such a URL
   never reaches the broker);
3. fetches the page through bulletproof-markdown-for-agents (``GET /md?url=``) and refuses
   a page the converter blocked (``403`` with ``X-Injection-Blocked``), any other converter
   status, and content over the size limit;
4. refuses content that is not inside one intact, nonced ``<untrusted-web-content>``
   envelope.

Only then does the caller get the page: the envelope and what is inside it. The converter
puts page-claimed ``title``/``description`` in YAML frontmatter OUTSIDE the envelope; that
frontmatter is attacker-controlled text, so the route drops it and returns the envelope
only (``flagged`` carries the one frontmatter key the adapter reads, ``untrusted: true``).

The broker records the decision and what the adapter saw (its observations); this route
keeps no copy. What it records of the URL is ``scheme://host[:port]/path``: the query
string is replaced by ``?[redacted]`` and the fragment dropped (``recorded_url``), so a
token in a query string does not reach the broker's ledger. The decision therefore covers
the page at that path whatever its query. The converter still gets the whole URL (it has
to fetch it, and its own logs record it), and httpx's ``HTTP Request:`` log lines in this
process show request URLs without their query strings (``_RedactRequestUrls``).

Observe mode: the broker answers ``allow`` to every read by an agent class whose policy
mode is ``observe`` (the broker's starter policy puts every agent there) and records what
it would have decided; only identity, binding, freeze and forged-chain failures deny in
that mode. Host grants (``web:<host>`` reach) refuse a read only for an agent class in
``enforce`` mode. The address and envelope checks apply in both modes.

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
and shown by ``/health``. At most ``MAX_CONCURRENT_READS`` reads run at once; a read over
that bound is refused with 503 ``busy`` rather than queued on a worker thread.
"""

from __future__ import annotations

import logging
import os
import re
import socket
import threading
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlsplit

import httpx
from aab.pep.client import UNAVAILABLE, UNVERIFIED, OutageJournal, PepClient
from aab.pep.web import ENVELOPE_TAG, WebAdapter, WebDenied, WebIngestError
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, ValidationError
from starlette.concurrency import run_in_threadpool

from . import authz
from . import rate_limiter as _rate_limiter
from .adapters.mcp_bridge import MAX_CALLER_ID_CHARS
from .auth import require_api_key
from .log_safety import escape_controls, get_logger
from .text_safety import class_name

logger = get_logger(__name__)

router = APIRouter()

# The broker takes a resource id of at most 2048 characters, and the adapter cuts it there;
# 1.4.0 kept URLs within that so a URL was never fetched under a decision about part of it.
# The route still does, and refuses a URL whose recorded form (recorded_url) is longer.
MAX_URL_CHARS = 2048
_REDACTED = "?[redacted]"
MAX_CONCURRENT_READS = 8
# The broker's own check of web.converter_url (aab.policy): http(s), no credentials.
_CONVERTER_URL = re.compile(r"^https?://[^\s/@]+(/[^\s]*)?\Z")

#: Test hooks: httpx transports for the broker and the converter, and the resolver the
#: address check uses (None = the network and socket.getaddrinfo).
_pep_transport: Optional[httpx.BaseTransport] = None
_converter_transport: Optional[httpx.BaseTransport] = None
_resolver: Optional[Callable[..., Any]] = None

_lock = threading.Lock()
# (settings key, PepClient, the broker transport this module made or None)
_client: Optional[tuple[tuple, PepClient, Optional[httpx.HTTPTransport]]] = None
_conv_owned: Optional[httpx.HTTPTransport] = None
# Taken by the route before the read is handed to a worker thread, released by that thread.
_slots = threading.BoundedSemaphore(MAX_CONCURRENT_READS)


def recorded_url(url: str) -> str:
    """What the broker is told about a page URL: ``scheme://host[:port]/path``.

    The query string becomes ``?[redacted]`` and the fragment is dropped, so a token or
    password in either never reaches the broker's decision ledger. ``precheck_url`` has
    already refused a URL with credentials, one that is not http(s) and one without a host.
    """
    parts = urlsplit(url)
    netloc = parts.netloc.rsplit("@", 1)[-1]  # precheck refused userinfo; never record it
    marker = _REDACTED if parts.query else ""
    # A query shorter than the marker makes this longer than the URL; precheck_url refuses
    # a URL whose recorded form is over MAX_URL_CHARS, so the adapter never cuts it.
    return f"{parts.scheme}://{netloc}{parts.path}" + marker


def precheck_url(url: str) -> None:
    """Refuse, before the broker is asked or anything is logged, a URL the adapter's own
    check would refuse for its form: credentials, a scheme other than http(s), no host, a
    port that is not a number from 1 to 65535, or control characters. The adapter repeats
    these checks (and the allowed-port and address checks) after the decision. Also refuse
    (``ValueError``) a URL whose recorded form is longer than the broker takes."""
    if any(ord(c) < 0x21 or ord(c) == 0x7F for c in url):
        raise WebDenied("malformed URL")
    try:
        parts = urlsplit(url)
        username, password, hostname = parts.username, parts.password, parts.hostname
        # A non-numeric port is refused here too: "https://user:secret/p" (no "@") would
        # otherwise reach the broker with the password recorded as the port.
        port = parts.port  # raises ValueError for a malformed or out-of-range port
    except ValueError:
        raise WebDenied("malformed URL") from None
    if port == 0:
        # The adapter reads port 0 as the scheme's default (``parts.port or 443``).
        raise WebDenied("invalid port")
    if parts.scheme not in ("http", "https"):
        raise WebDenied("only http and https URLs may be fetched")
    if username is not None or password is not None or "@" in parts.netloc:
        raise WebDenied("URLs with credentials are refused")
    if not (hostname or "").rstrip("."):
        raise WebDenied("URL has no host")
    if len(recorded_url(url)) > MAX_URL_CHARS:
        # Cutting it would let two paths share one decision.
        raise ValueError(f"the URL's recorded form (query as {_REDACTED}) is over {MAX_URL_CHARS} characters")


class _Adapter(WebAdapter):
    """The broker's web adapter, telling the broker ``recorded_url(url)`` instead of the URL."""

    def _request(self, capability: str, verb: str, resource: str, *args: Any, **kwargs: Any) -> dict:
        if capability == "web.read":
            resource = recorded_url(resource)
        return super()._request(capability, verb, resource, *args, **kwargs)


def envelope_only(text: str, nonce: str) -> str:
    """The converter's answer without its frontmatter: the envelope and its content.

    Splits exactly where ``aab.pep.web.parse_envelope`` (which has already accepted
    ``text``) does, and refuses anything that does not then start with the envelope.
    """
    rest = text
    if rest.startswith("---\n"):
        end = rest.find("\n---\n", 4)
        if end < 0:
            raise WebIngestError("unterminated frontmatter")
        rest = rest[end + 5:].lstrip("\n")
    if not rest.startswith(f'<{ENVELOPE_TAG} id="{nonce}">\n'):
        raise WebIngestError("content is not inside the untrusted-web-content envelope")
    return rest


class _RedactRequestUrls(logging.Filter):
    """httpx logs every request as ``HTTP Request: <method> <url> ...`` at INFO, and the
    converter request's URL carries the page URL in its query string. This filter, on the
    ``httpx`` logger, replaces each logged URL with its scheme, host, port and path (no
    userinfo, no query string, no fragment), and drops the response's reason phrase (text the
    server chose, which could repeat the request target)."""

    marker = "a2a-gateway-redact-request-urls"

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 2 and str(record.msg).startswith("HTTP Request:"):
            try:
                u = urlsplit(str(args[1]))
                shown = f"{u.scheme}://{u.netloc.rsplit('@', 1)[-1]}{u.path}"
                if u.query:
                    shown += _REDACTED
            except ValueError:
                shown = "[unparsable URL]"
            # httpx's arguments: method, URL, HTTP version, status code, reason phrase.
            if len(args) == 5:
                record.msg, record.args = 'HTTP Request: %s %s "%s %s"', (args[0], shown, args[2], args[3])
            else:
                record.args = (args[0], shown) + tuple(args[2:4]) + ("",) * len(args[4:])
        return True


_httpx_logger = logging.getLogger("httpx")
if not any(getattr(f, "marker", None) == _RedactRequestUrls.marker for f in _httpx_logger.filters):
    _httpx_logger.addFilter(_RedactRequestUrls())


_TRACE_EVENT = re.compile(r"[a-z0-9_]+\.(started|complete|failed)\Z")
_TRACE_EXCEPTION = re.compile(r"exception=([A-Za-z_][A-Za-z0-9_.]*)")


class _TraceEventOnly(logging.Filter):
    """httpcore's DEBUG trace logs ``<event> <name>=<repr>``: whole response headers
    (``receive_response_headers.complete return_value=(..., [(b'Location', ...)])``, and a
    converter redirect's Location can repeat the page URL), and on failure the exception,
    whose text can quote the bytes received. This filter, on each logger httpcore emits on,
    whatever level the operator sets, keeps only the event name (``connect_tcp.started``)
    and, for a failure, the exception's type; anything else is dropped."""

    marker = "a2a-gateway-trace-event-only"

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            text = str(record.getMessage())
        except Exception:  # noqa: BLE001 - an unformattable trace record is dropped, never raised
            return False
        event = text.split(" ", 1)[0]
        if not _TRACE_EVENT.match(event):
            return False
        if event.endswith(".failed"):
            m = _TRACE_EXCEPTION.search(text)
            event += f" exception={m.group(1) if m else 'unknown'}"
        record.msg, record.args = event, None
        return True


#: Every logger httpcore 1.x emits its trace on (httpcore/_sync, httpcore/_async).
HTTPCORE_LOGGERS = ("httpcore.connection", "httpcore.http11", "httpcore.http2", "httpcore.proxy",
                    "httpcore.socks")
for _name in HTTPCORE_LOGGERS:
    _lg = logging.getLogger(_name)
    if not any(getattr(f, "marker", None) == _TraceEventOnly.marker for f in _lg.filters):
        _lg.addFilter(_TraceEventOnly())


class WebReadRequest(BaseModel):
    url: str = Field(..., min_length=1, max_length=MAX_URL_CHARS, description="The http(s) page to read")
    caller_id: str = Field(..., min_length=1, max_length=MAX_CALLER_ID_CHARS, description="Identifier for the calling system")


class WebReadResponse(BaseModel):
    content_id: str
    url: str
    content: str = Field(..., description="The converter's untrusted-web-content envelope and the markdown inside it; nothing outside the envelope")
    nonce: str
    flagged: bool = Field(..., description="The converter marked the page untrusted: true")
    content_sha256: str = Field(..., description="SHA-256 of the converter's whole answer (frontmatter included), as the broker's web.read observation records it")
    decision_id: Optional[str]


def _refuse(status: int, refused: str, reason: str, decision: Any = None) -> HTTPException:
    body: dict[str, Any] = {"refused": refused, "reason": reason}
    # A decision that failed verification carries no id worth repeating, and an outage none.
    if decision is not None and decision.reason != UNVERIFIED:
        if decision.decision_id:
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


def pep_client() -> PepClient:
    """The process's broker client for the current settings.

    The launcher sets them once, so in a deployment this is built once. If they change
    (tests do), a new client is built that keeps the old one's outage journal, and the old
    client is left to in-flight reads rather than closed under them.
    """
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
        old = _client[1].journal if _client is not None else None
        journal = old if old is not None and old.path == (Path(key[4]) if key[4] else None) else OutageJournal(key[4])
        owned = None
        try:
            owned = None if _pep_transport is not None else httpx.HTTPTransport()
            pep = PepClient(key[0], key[1], key[2], timeout_s=float(key[3]), journal=journal,
                            transport=_pep_transport or owned)
        except Exception:  # noqa: BLE001 - any bad setting is a refusal, never a 500
            if owned is not None:
                owned.close()
            raise _refuse(503, "not_configured", "AAB_URL, AAB_NODE_ID (the broker's did:key) or AAB_TIMEOUT_S is not usable") from None
        _client = (key, pep, owned)
        return pep


def _converter() -> httpx.BaseTransport:
    """One transport for every converter request (connection reuse, one TLS context)."""
    global _conv_owned
    if _converter_transport is not None:
        return _converter_transport
    with _lock:
        if _conv_owned is None:
            _conv_owned = httpx.HTTPTransport()
        return _conv_owned


def broker_outage() -> Optional[dict]:
    """A copy of the open outage the page-read client has journaled, if any (for /health)."""
    entry = _client
    if entry is None:
        return None
    current = entry[1].journal.open  # one read: recovered() may set it to None meanwhile
    return dict(current) if current else None


def close() -> None:
    """Close the transports this module made and forget the client (application shutdown)."""
    global _client, _conv_owned
    with _lock:
        if _client is not None and _client[2] is not None:
            _client[2].close()
        if _conv_owned is not None:
            _conv_owned.close()
        _client, _conv_owned = None, None


def _read(url: str, principal: dict, chain: list, web: dict):
    """Run the adapter in a worker thread; the slot taken by the route is released here, so
    the bound holds even when the caller goes away before the fetch ends."""
    try:
        pep = pep_client()
        try:
            adapter = _Adapter.from_policy(
                pep,
                lambda: principal,
                web,
                resolver=_resolver or socket.getaddrinfo,
                transport=_converter(),
            )
        except Exception:  # noqa: BLE001
            raise _refuse(503, "not_configured", "AAB_WEB_CONVERTER_URL is not usable") from None
        return adapter.read(url, chain=chain)
    finally:
        _slots.release()


@router.post("/api/v1/web/read", response_model=WebReadResponse, tags=["Web"])
async def web_read(request: WebReadRequest, http_request: Request, api_key: str = Depends(require_api_key)):
    """Read one page for the calling agent, authorized by the broker, framed by the converter."""
    _rate_limiter.rate_limiter.check(request.caller_id, api_key)  # the module attribute: tests reload it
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
        precheck_url(request.url)
    except WebDenied as exc:
        logger.info("web read refused (address) for agent class %s: %s", who, exc.reason)
        raise _refuse(403, "address", exc.reason) from None
    except ValueError as exc:
        raise _refuse(422, "request", str(exc)) from None
    if not _slots.acquire(blocking=False):
        raise _refuse(503, "busy", f"{MAX_CONCURRENT_READS} page reads are already running; retry shortly")
    ran: list[bool] = []

    def job():
        ran.append(True)
        return _read(request.url, principal, chain, web)

    try:
        try:
            content = await run_in_threadpool(job)
        finally:
            if not ran:  # cancelled before a worker thread took it: _read never released
                _slots.release()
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
    except OSError as exc:
        # The outage journal file (AAB_OUTAGE_JOURNAL) could not be written: the broker
        # call is in doubt, so the read is refused as an outage.
        logger.warning("web read refused (broker_unavailable) for agent class %s: outage journal: %s", who, class_name(exc, []))
        raise _refuse(503, "broker_unavailable", "the outage journal could not be written") from None

    try:
        framed = envelope_only(content.data, content.nonce)
    except WebIngestError as exc:
        logger.info("web read refused (content) for agent class %s: %s", who, escape_controls(str(exc))[:200])
        raise _refuse(502, "content", str(exc)) from None
    logger.info("web read allowed for agent class %s: %s (%s)", who, content.content_id, content.read_decision_id)
    return WebReadResponse(
        content_id=content.content_id,
        url=content.url,
        content=framed,
        nonce=content.nonce,
        flagged=content.flagged,
        content_sha256=content.content_sha256,
        decision_id=content.read_decision_id,
    )
