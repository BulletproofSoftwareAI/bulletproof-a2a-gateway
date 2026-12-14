"""Audit event emission.

Every agent invoke and completion POSTs a JSON event to the configured sink so
an external system can see what was dispatched and by whom. The wire shape is
the bulletproof-event-router contract (REQ-ED-006): ``category`` (a dotless
taxonomy key), ``type`` (the event name WITHIN that category -- the router
composes ``category.type`` itself when matching routing rules), ``payload``,
``source``, ``timestamp`` and ``correlation_id``. Any sink that accepts that
JSON body works.

Callers speak the gateway's own vocabulary (``category="agent.dispatch"``,
``event="invoke_start"``); :func:`build_audit_event` translates it to the
sink's taxonomy in exactly one place. ``correlation_id`` is the job id, so a
sink that indexes on it can answer "show me everything about job X".

Failure to emit NEVER blocks the invocation — audit is best-effort, with a
warning logged on failure. Set A2A_AUDIT_EVENT_ROUTER_URL to your own sink and,
when the sink needs a credential, A2A_AUDIT_EVENT_ROUTER_TOKEN (sent as
``Authorization: Bearer``).
"""

from __future__ import annotations

import asyncio
import math
import os
from datetime import datetime, timezone
from typing import Any, Coroutine

import httpx

from .log_safety import get_logger
from .text_safety import class_name, replace_unencodable

# One-line records: see src/log_safety.py.
logger = get_logger(__name__)

EVENT_ROUTER_URL = os.environ.get(
    "A2A_AUDIT_EVENT_ROUTER_URL", "http://localhost:8085/events"
)

DEFAULT_AUDIT_TIMEOUT_S = 1.5

#: The outcome of the last audit POST, for GET /health: None (none yet), "ok", or a short
#: reason ("HTTP 401", an exception class name). Never a URL or a response body.
SINK_STATUS: dict[str, str | None] = {"last": None}


def _auth_headers() -> dict[str, str]:
    """``Authorization: Bearer`` for the sink when A2A_AUDIT_EVENT_ROUTER_TOKEN is set.

    Read per event and never logged. bulletproof-event-router answers an
    unauthenticated POST with 401, so without it no event is recorded there.
    """
    token = os.environ.get("A2A_AUDIT_EVENT_ROUTER_TOKEN", "").strip()
    return {"Authorization": f"Bearer {token}"} if token else {}


def _audit_timeout_s() -> float:
    """Read A2A_AUDIT_TIMEOUT_S defensively.

    This runs at import time, so an empty or non-numeric value must not stop
    the gateway from starting; zero or negative must not disable the timeout
    and hang an invoke behind a best-effort audit POST.
    """
    raw = os.environ.get("A2A_AUDIT_TIMEOUT_S")
    if raw is None:
        return DEFAULT_AUDIT_TIMEOUT_S
    try:
        value = float(raw)
    except (TypeError, ValueError):
        logger.warning(
            "A2A_AUDIT_TIMEOUT_S=%r is not a number; using %ss",
            raw,
            DEFAULT_AUDIT_TIMEOUT_S,
        )
        return DEFAULT_AUDIT_TIMEOUT_S
    if value <= 0:
        logger.warning(
            "A2A_AUDIT_TIMEOUT_S=%r must be positive; using %ss",
            raw,
            DEFAULT_AUDIT_TIMEOUT_S,
        )
        return DEFAULT_AUDIT_TIMEOUT_S
    return value


AUDIT_TIMEOUT_S = _audit_timeout_s()

AUDIT_SOURCE = "a2a-gateway"

# Gateway event name -> (sink category, sink event type within that category).
#
# ``external`` + ``agent_invoked`` is the taxonomy entry the event-router
# already defines for "External caller invoked an agent via gateway" (emitter:
# Agent gateway, PRD 17); its routing rule ``external.agent_invoked`` feeds the
# agent_gateway invocation counter. The completion and failure types live in
# the same category; the router accepts additional types within a known
# category. Types are bare names: the router composes ``category.type``.
_SINK_EVENT_TYPES: dict[str, tuple[str, str]] = {
    "invoke_start": ("external", "agent_invoked"),
    "invoke_complete": ("external", "agent_completed"),
    "invoke_failed": ("external", "agent_failed"),
    "invoke_error": ("external", "agent_failed"),
}


#: The ``error`` text of an audit event is cut to this many characters. An
#: executor's exception text has no limit of its own (30 MB went into one
#: event whole); the gateway log line is cut shorter still (src/main.py ``_lg``).
MAX_EVENT_ERROR_CHARS = 4096

#: Containers nested deeper than this are replaced by a placeholder.
_MAX_JSON_DEPTH = 20


def json_safe(value: Any, _depth: int = 0) -> Any:
    """A copy of ``value`` that ``json.dumps(..., allow_nan=False)`` encodes as UTF-8.

    httpx encodes the body with ``allow_nan=False``, and a lone surrogate
    cannot be encoded as UTF-8, so one such value anywhere in an event made the
    POST raise and the event was dropped. Decided by exact type, so a subclass
    cannot change the result: bool and None are kept; an int is kept unless it
    cannot be written as text (more digits than ``sys.get_int_max_str_digits()``,
    4300 by default, which ``json.dumps`` refuses), when it becomes
    ``"<int too large for text: N bits>"``; a finite float is kept, a
    non-finite one becomes its text (``"nan"``, ``"inf"``, ``"-inf"``); a str,
    or a str subclass, becomes its plain characters with a lone surrogate
    replaced by U+FFFD; a dict key that is a plain str is made safe the same
    way, and any other key becomes ``"<class name>"`` (two such keys of one
    class collide, and the later value wins); a list or tuple becomes a list;
    anything else, and a container nested deeper than 20 levels, becomes a
    placeholder (``"<class name>"``, ``"<nested too deep>"``).
    """
    kind = type(value)
    if value is None or kind is bool:
        return value
    if kind is int:
        try:
            int.__repr__(value)  # what json.dumps does; raises past the digit limit
        except ValueError:
            return f"<int too large for text: {value.bit_length()} bits>"
        return value
    if kind is float:
        return value if math.isfinite(value) else repr(value)
    if issubclass(kind, str):
        return replace_unencodable(str.__str__(value))
    if _depth >= _MAX_JSON_DEPTH:
        return "<nested too deep>"
    if kind is dict:
        return {
            (json_safe(k, _depth + 1) if type(k) is str else f"<{class_name(k)}>"): json_safe(v, _depth + 1)
            for k, v in value.items()
        }
    if kind is list or kind is tuple:
        return [json_safe(v, _depth + 1) for v in value]
    return f"<{class_name(value)}>"


def cap_error(text: str) -> str:
    """``text`` cut to :data:`MAX_EVENT_ERROR_CHARS`, saying how long it was."""
    if len(text) <= MAX_EVENT_ERROR_CHARS:
        return text
    return f"{text[:MAX_EVENT_ERROR_CHARS]}… (cut; {len(text)} characters in all)"


def build_audit_event(
    *,
    category: str,
    event: str,
    agent_id: str,
    caller_id: str,
    job_id: str,
    trust_level: str,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Translate a gateway audit event into the sink's wire shape. Pure.

    The result always encodes as strict JSON in UTF-8 (:func:`json_safe`), and
    an ``error`` text is cut to :data:`MAX_EVENT_ERROR_CHARS`.
    """
    extra = dict(extra or {})
    sink_category, sink_type = _SINK_EVENT_TYPES.get(
        event, (category.split(".", 1)[0], event)
    )
    payload: dict[str, Any] = {
        # The gateway's own vocabulary, preserved for any non-taxonomy sink.
        "gateway_category": category,
        "event": event,
        # Taxonomy payload_schema for external.agent_invoked: agent_id + caller_type.
        "agent_id": agent_id,
        "caller_type": str(extra.get("channel", "unknown")),
        "caller_id": caller_id,
        "job_id": job_id,
        "trust_level": trust_level,
    }
    for key, value in extra.items():
        payload.setdefault(key, value)
    payload = json_safe(payload)
    if type(payload.get("error")) is str:
        payload["error"] = cap_error(payload["error"])
    return {
        "category": sink_category,
        "type": sink_type,
        "source": AUDIT_SOURCE,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "correlation_id": json_safe(job_id),
        "payload": payload,
    }


async def emit_audit_event(
    *,
    category: str,
    event: str,
    agent_id: str,
    caller_id: str,
    job_id: str,
    trust_level: str,
    extra: dict[str, Any] | None = None,
) -> None:
    """POST a single audit event to event-router. Best-effort, never raises."""
    try:
        body = build_audit_event(
            category=category,
            event=event,
            agent_id=agent_id,
            caller_id=caller_id,
            job_id=job_id,
            trust_level=trust_level,
            extra=extra,
        )
        # follow_redirects: httpx defaults to False, so a sink that answers 3xx
        # (a moved endpoint, a proxy adding a trailing slash) would drop the
        # event with no warning that read as a delivery.
        async with httpx.AsyncClient(
            timeout=AUDIT_TIMEOUT_S, follow_redirects=True
        ) as client:
            r = await client.post(EVENT_ROUTER_URL, json=body, headers=_auth_headers())
            SINK_STATUS["last"] = "ok" if r.is_success else f"HTTP {r.status_code}"
            if not r.is_success:
                # The response body carries the sink's reason for rejecting the
                # event; without it a sink that rejects every event (a 422 on a
                # schema mismatch) gives the operator no reason at all.
                logger.warning(
                    "audit emission HTTP %d for %s/%s (sink type %s): %s",
                    r.status_code,
                    category,
                    event,
                    body["type"],
                    r.text[:200],
                )
    except Exception as exc:  # noqa: BLE001 — never break invoke flow on audit failure
        SINK_STATUS["last"] = class_name(exc)
        logger.warning("audit emission failed: %s", exc)


#: Exceptions (and their subclasses) an invoke path records and then
#: re-raises, never swallows: the process is being interrupted or asked to
#: exit, or the coroutine is being closed. Every other BaseException an executor
#: raises, a BaseExceptionGroup that holds one of these included, is not
#: re-raised: the job ends failed.
PROPAGATE = (KeyboardInterrupt, SystemExit, GeneratorExit)

_detached: set[asyncio.Task] = set()


async def close_trail(event: Coroutine[Any, Any, None], exc: BaseException) -> None:
    """Send the closing audit event ``event`` for an invoke that ``exc`` ended.

    A coroutine that catches GeneratorExit must not suspend (``close()`` would
    raise RuntimeError), so in that case the event is scheduled on the running
    loop instead of awaited. With no running loop it is dropped; the job state
    has already been set.

    ``issubclass(type(exc), ...)``, not ``isinstance``: ``isinstance`` reads
    ``exc.__class__``, which an executor's exception can make raise.
    """
    if not issubclass(type(exc), GeneratorExit):
        await event
        return
    try:
        task = asyncio.get_running_loop().create_task(event)
    except RuntimeError:
        event.close()
        return
    _detached.add(task)  # keep a reference until it finishes
    task.add_done_callback(_detached.discard)
