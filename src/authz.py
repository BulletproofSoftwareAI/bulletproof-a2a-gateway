"""Authorization of every invoke through bulletproof-authz-broker (AAB).

The API key proves a caller may talk to the gateway. It does not say what an
agent may do, on whose behalf. With ``AAB_URL`` set, the gateway is a policy
enforcement point (PEP) for the AAB control plane: every invoke, on REST and
MCP alike, blocks on ``POST /v1/decide`` before it runs, and the gateway acts
only on a decision whose Ed25519 signature verifies against the pinned node
key (``AAB_NODE_ID``) and which echoes exactly the call being made.

Caller contract (two request headers):

``X-AAB-Principal``   base64url(JSON) of the calling agent's principal:
                      agent_class, agent_version, agent_instance and its
                      identity (scheme, subject, proof) — see the AAB spec.
``X-AAB-Delegation``  optional base64url(JSON) list of delegation links,
                      when the caller acts on behalf of another agent.

The request decided is ``a2a.invoke:invoke`` on ``agent:<agent_id>``, with
the agent's registry ``classification`` (default ``AAB_A2A_CLASSIFICATION``,
``internal``) and reach ``AAB_A2A_REACH`` (``internal``).

Outcomes: allow -> the invoke runs, and the invoked agent receives the
extended delegation chain in ``AAB_DELEGATION_CHAIN`` so ITS calls are
bounded by its caller's authority; deny -> 403; escalate -> 403 carrying the
escalation id (retry with the approval once a human approves); AAB
unreachable or a decision that fails verification -> 503/403, fail closed.
An outage is reported to AAB once it is reachable again.

``AAB_REQUIRED=1`` refuses every invoke while ``AAB_URL`` is unset, so a
deployment cannot silently run without the control plane.
"""

from __future__ import annotations

import base64
import contextvars
import json
import os
from datetime import datetime, timezone
from typing import Any, Mapping, Optional

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric import ed25519

from .log_safety import get_logger

logger = get_logger(__name__)

PRINCIPAL_HEADER = "x-aab-principal"
DELEGATION_HEADER = "x-aab-delegation"
CHAIN_ENV = "AAB_DELEGATION_CHAIN"
_MAX_HEADER = 48_000
_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"

#: Chain handed to the agent process this invoke starts (read by invoker.child_env).
current_child_chain: contextvars.ContextVar[Optional[list]] = contextvars.ContextVar("aab_child_chain", default=None)


class AuthzDenied(Exception):
    """The invoke must not run. ``status`` and ``body`` go back to the caller."""

    def __init__(self, status: int, body: dict) -> None:
        super().__init__(body.get("reason", "denied"))
        self.status = status
        self.body = body


def enabled() -> bool:
    return bool(os.environ.get("AAB_URL", "").strip())


def required() -> bool:
    return os.environ.get("AAB_REQUIRED", "").strip() == "1"


# --- verification -------------------------------------------------------------

def _b58decode(text: str) -> bytes:
    n = 0
    for ch in text:
        i = _B58.find(ch)
        if i < 0:
            raise ValueError("invalid base58")
        n = n * 58 + i
    body = n.to_bytes((n.bit_length() + 7) // 8, "big") if n else b""
    return b"\0" * (len(text) - len(text.lstrip("1"))) + body


def node_public_key(node_id: str) -> ed25519.Ed25519PublicKey:
    """The Ed25519 key a ``did:key`` node id names."""
    if not node_id.startswith("did:key:z"):
        raise ValueError("AAB_NODE_ID must be a did:key")
    raw = _b58decode(node_id[len("did:key:z"):])
    if len(raw) != 34 or raw[:2] != b"\xed\x01":
        raise ValueError("AAB_NODE_ID is not an Ed25519 did:key")
    return ed25519.Ed25519PublicKey.from_public_bytes(raw[2:])


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


def _signature_ok(decision: dict, node_id: str) -> bool:
    sig = decision.get("signature")
    if not isinstance(sig, str) or not sig.startswith("ed25519:"):
        return False
    try:
        raw = base64.urlsafe_b64decode(sig[8:] + "=" * (-len(sig[8:]) % 4))
        body = {k: v for k, v in decision.items() if k != "signature"}
        node_public_key(node_id).verify(raw, _canonical(body))
        return True
    except (InvalidSignature, ValueError, TypeError):
        return False


def verify_decision(decision: Any, sent: dict, node_id: str) -> Optional[str]:
    """None if the decision may be acted on, else why not."""
    if not isinstance(decision, dict):
        return "decision is not an object"
    if decision.get("node_id") != node_id or not _signature_ok(decision, node_id):
        return "decision signature does not verify against AAB_NODE_ID"
    p = sent["principal"]
    echo = {
        "principal": {"agent_class": p.get("agent_class"), "agent_instance": p.get("agent_instance")},
        "delegation_chain": [link.get("decision_id") for link in sent["delegation_chain"]],
        "action": sent["action"],
        "resource": sent["resource"],
        "surface": sent["surface"],
    }
    for key, want in echo.items():
        if decision.get(key) != want:
            return f"decision is for a different {key}"
    try:
        exp = datetime.fromisoformat(str(decision.get("expires_at")))
    except ValueError:
        return "decision has no valid expires_at"
    if exp.tzinfo is None or datetime.now(timezone.utc) >= exp:
        return "decision expired"
    if decision.get("decision") == "allow" and decision.get("obligations"):
        # The gateway cannot inject brokered credentials into an agent
        # process without handing the agent the secret; it refuses instead.
        return "decision carries obligations the gateway cannot fulfil"
    return None


# --- the call -----------------------------------------------------------------

def _decode(value: Optional[str], what: str) -> Any:
    if value is None:
        return None
    if len(value) > _MAX_HEADER:
        raise AuthzDenied(400, {"decision": "deny", "reason": f"{what} header too large"})
    try:
        return json.loads(base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)))
    except (ValueError, TypeError):
        raise AuthzDenied(400, {"decision": "deny", "reason": f"{what} header is not base64url JSON"}) from None


_outage: dict[str, Any] = {}

#: Test hook: an httpx transport to reach AAB through (None = the network).
_transport: Optional[httpx.AsyncBaseTransport] = None


async def _report_recovery(client: httpx.AsyncClient) -> None:
    if not _outage:
        return
    report = dict(_outage, ended_at=datetime.now(timezone.utc).isoformat())
    _outage.clear()
    try:
        await client.post("/v1/outages", json=report)
    except httpx.HTTPError:
        pass


def _record_failure(error: str) -> None:
    if not _outage:
        _outage.update(started_at=datetime.now(timezone.utc).isoformat(), denied_count=0, consequential_denied=0, error=error[:200])
    _outage["denied_count"] += 1
    _outage["consequential_denied"] += 1


async def authorize_invoke(headers: Mapping[str, str], agent_id: str, classification: Optional[str] = None) -> Optional[list]:
    """Decide one invoke. Returns the chain for the invoked agent, or None when AAB is off."""
    if not enabled():
        if required():
            raise AuthzDenied(503, {"decision": "deny", "reason": "authorization is required but AAB_URL is not configured"})
        return None
    node_id = os.environ.get("AAB_NODE_ID", "").strip()
    token = os.environ.get("AAB_PEP_TOKEN", "").strip()
    if not node_id or not token:
        raise AuthzDenied(503, {"decision": "deny", "reason": "AAB_NODE_ID and AAB_PEP_TOKEN must be set with AAB_URL"})

    principal = _decode(headers.get(PRINCIPAL_HEADER), "X-AAB-Principal")
    if not isinstance(principal, dict):
        raise AuthzDenied(401, {"decision": "deny", "reason": "X-AAB-Principal header is required"})
    chain = _decode(headers.get(DELEGATION_HEADER), "X-AAB-Delegation") or []
    if not isinstance(chain, list) or not all(isinstance(x, dict) for x in chain):
        raise AuthzDenied(400, {"decision": "deny", "reason": "X-AAB-Delegation must be a list of links"})

    sent = {
        "principal": principal,
        "delegation_chain": chain,
        "action": {"capability": "a2a.invoke", "verb": "invoke"},
        "resource": {"id": f"agent:{agent_id}", "classification": classification or os.environ.get("AAB_A2A_CLASSIFICATION", "internal")},
        "context": {"reach": os.environ.get("AAB_A2A_REACH", "internal")},
        "surface": "a2a",
    }
    try:
        timeout = float(os.environ.get("AAB_TIMEOUT_S", "1.0"))
    except ValueError:
        timeout = 1.0
    async with httpx.AsyncClient(base_url=os.environ["AAB_URL"].rstrip("/"), headers={"Authorization": f"Bearer {token}"}, timeout=timeout, transport=_transport) as client:
        try:
            r = await client.post("/v1/decide", json=sent)
        except httpx.HTTPError as exc:
            _record_failure(type(exc).__name__)
            logger.warning("AAB unreachable (%s); invoke of %s denied (fail closed)", type(exc).__name__, agent_id)
            raise AuthzDenied(503, {"decision": "deny", "reason": "authorization unavailable"}) from None
        if r.status_code >= 500 or r.status_code in (401, 403):
            _record_failure(f"HTTP {r.status_code}")
            logger.warning("AAB answered HTTP %d; invoke of %s denied (fail closed)", r.status_code, agent_id)
            raise AuthzDenied(503, {"decision": "deny", "reason": "authorization unavailable"})
        if r.status_code != 200:
            # 422: the caller's principal or chain is malformed.
            raise AuthzDenied(400, {"decision": "deny", "reason": "authorization request rejected", "detail": _safe_json(r)})
        await _report_recovery(client)
    try:
        decision = r.json()
    except ValueError:
        raise AuthzDenied(403, {"decision": "deny", "reason": "decision failed verification"}) from None
    problem = verify_decision(decision, sent, node_id)
    if problem:
        logger.warning("AAB decision for %s rejected: %s", agent_id, problem)
        raise AuthzDenied(403, {"decision": "deny", "reason": "decision failed verification"})
    verdict = decision.get("decision")
    if verdict == "allow":
        return chain + [{"agent_instance": principal.get("agent_instance"), "decision_id": decision.get("decision_id")}]
    body = {"decision": verdict, "reason": decision.get("reason"), "decision_id": decision.get("decision_id")}
    if verdict == "escalate":
        body["escalation_id"] = decision.get("escalation_id")
    raise AuthzDenied(403, body)


def _safe_json(r: httpx.Response) -> Any:
    try:
        return r.json().get("detail")
    except (ValueError, AttributeError):
        return None


def child_chain_env() -> dict[str, str]:
    chain = current_child_chain.get()
    return {CHAIN_ENV: json.dumps(chain, separators=(",", ":"))} if chain is not None else {}
