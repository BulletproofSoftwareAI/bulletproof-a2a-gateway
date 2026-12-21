"""Every invoke is authorized by AAB when it is configured (src/authz.py).

A mock control plane signs decisions with a test Ed25519 key whose did:key is
pinned as AAB_NODE_ID, so these tests exercise the real verification path:
signature, echo of the exact call, expiry, obligations, and fail-closed.
"""

from __future__ import annotations

import base64
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

from tests.conftest import API_KEY, ELEVATED_KEY

_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
NODE_KEY = ed25519.Ed25519PrivateKey.generate()


def _b58(data: bytes) -> str:
    n, out = int.from_bytes(data, "big"), ""
    while n:
        n, r = divmod(n, 58)
        out = _B58[r] + out
    return "1" * (len(data) - len(data.lstrip(b"\0"))) + out


def _did(key: ed25519.Ed25519PrivateKey) -> str:
    raw = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return "did:key:z" + _b58(b"\xed\x01" + raw)


NODE_ID = _did(NODE_KEY)
PRINCIPAL = {
    "agent_class": "conductor",
    "agent_version": "sha256:" + "a" * 64,
    "agent_instance": "nhi_conductor_1",
    "identity": {"scheme": "did", "subject": "did:key:zAgent", "proof": "x.y.z"},
}


def _b64(value) -> str:
    return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()


def _sign(body: dict, key=NODE_KEY) -> dict:
    canon = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    sig = base64.urlsafe_b64encode(key.sign(canon)).rstrip(b"=").decode()
    return dict(body, signature="ed25519:" + sig)


class MockPDP:
    """Answers /v1/decide with a signed decision; records every call."""

    def __init__(self, verdict="allow", **tamper):
        self.verdict = verdict
        self.tamper = tamper
        self.calls: list[dict] = []
        self.outages: list[dict] = []
        self.down = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("refused")
        body = json.loads(request.content)
        if request.url.path == "/v1/outages":
            self.outages.append(body)
            return httpx.Response(200, json={"recorded": "x"})
        assert request.headers["authorization"] == "Bearer pep-token"
        self.calls.append(body)
        now = datetime.now(timezone.utc)
        d = {
            "decision": self.verdict,
            "decision_id": f"dcn_{len(self.calls)}",
            "obligations": [],
            "reason": {"allow": "within grant", "deny": "capability not granted", "escalate": "escalated for human approval"}[self.verdict],
            "principal": {"agent_class": body["principal"]["agent_class"], "agent_instance": body["principal"]["agent_instance"]},
            "delegation_chain": [link["decision_id"] for link in body["delegation_chain"]],
            "action": body["action"],
            "resource": body["resource"],
            "surface": body["surface"],
            "escalation_id": "esc_1" if self.verdict == "escalate" else None,
            "issued_at": now.isoformat(),
            "expires_at": (now + timedelta(seconds=60)).isoformat(),
            "node_id": NODE_ID,
        }
        key = NODE_KEY
        for k, v in self.tamper.items():
            if k == "key":
                key = v
            else:
                d[k] = v
        return httpx.Response(200, json=_sign(d, key))


@pytest.fixture
def aab(client, monkeypatch):
    """A client with AAB enabled against a MockPDP; returns (make_client, pdp, invoked)."""
    invoked: list[dict] = []

    def make(pdp: MockPDP, **env):
        c = client(AAB_URL="http://aab.test", AAB_NODE_ID=NODE_ID, AAB_PEP_TOKEN="pep-token", **env)
        from src import authz, invoker

        monkeypatch.setattr(authz, "_transport", httpx.MockTransport(pdp))
        authz._outage.clear()

        async def spy(agent_id, full_prompt, context, bare=None):
            invoked.append({"agent_id": agent_id, "env": invoker.child_env()})
            return invoker.InvocationResult(success=True, output="ok", return_code=0)

        monkeypatch.setitem(invoker.EXECUTORS, "echo", spy)
        return c

    return make, invoked


def _invoke(c, agent="test-standard", key=API_KEY, principal=PRINCIPAL, chain=None):
    headers = {"X-API-Key": key}
    if principal is not None:
        headers["X-AAB-Principal"] = _b64(principal)
    if chain is not None:
        headers["X-AAB-Delegation"] = _b64(chain)
    return c.post(f"/api/v1/agents/{agent}/invoke", json={"prompt": "hi", "caller_id": "c1"}, headers=headers)


def _mcp(c, agent="test-standard", principal=PRINCIPAL):
    headers = {"X-API-Key": API_KEY}
    if principal is not None:
        headers["X-AAB-Principal"] = _b64(principal)
    from src.adapters.mcp_bridge import tool_name_for_agent

    return c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                "params": {"name": tool_name_for_agent(agent), "arguments": {"prompt": "hi"}}}, headers=headers)


def test_allow_runs_and_passes_the_chain_to_the_agent(aab):
    make, invoked = aab
    pdp = MockPDP("allow")
    c = make(pdp)
    upstream = [{"agent_instance": "nhi_root", "decision_id": "dcn_root"}]
    r = _invoke(c, chain=upstream)
    assert r.status_code == 202
    sent = pdp.calls[0]
    assert sent["action"] == {"capability": "a2a.invoke", "verb": "invoke"}
    assert sent["resource"] == {"id": "agent:test-standard", "classification": "internal"}
    assert sent["surface"] == "a2a" and sent["delegation_chain"] == upstream
    chain = json.loads(invoked[0]["env"]["AAB_DELEGATION_CHAIN"])
    assert chain == upstream + [{"agent_instance": "nhi_conductor_1", "decision_id": "dcn_1"}]
    assert "AAB_PEP_TOKEN" not in invoked[0]["env"]  # the gateway's credential stays in the gateway


@pytest.mark.parametrize("verdict, extra", [("deny", {}), ("escalate", {"escalation_id": "esc_1"})])
def test_deny_and_escalate_do_not_run(aab, verdict, extra):
    make, invoked = aab
    c = make(MockPDP(verdict))
    r = _invoke(c)
    assert r.status_code == 403
    assert r.json()["detail"]["decision"] == verdict
    for k, v in extra.items():
        assert r.json()["detail"][k] == v
    assert invoked == []


@pytest.mark.parametrize(
    "tamper",
    [
        {"key": ed25519.Ed25519PrivateKey.generate()},                     # signed by someone else
        {"resource": {"id": "agent:test-elevated", "classification": "internal"}},  # for another call
        {"principal": {"agent_class": "conductor", "agent_instance": "nhi_other"}},
        {"delegation_chain": ["dcn_forged"]},
        {"expires_at": (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()},
        {"node_id": _did(ed25519.Ed25519PrivateKey.generate())},
        {"obligations": [{"type": "inject_credential", "ref": "vault://x", "ttl_s": 60, "credential_id": "c"}]},
    ],
)
def test_unverifiable_decisions_are_denied(aab, tamper):
    make, invoked = aab
    c = make(MockPDP("allow", **tamper))
    r = _invoke(c)
    assert r.status_code == 403 and r.json()["detail"]["reason"] == "decision failed verification"
    assert invoked == []


def test_principal_header_required(aab):
    make, invoked = aab
    pdp = MockPDP("allow")
    c = make(pdp)
    assert _invoke(c, principal=None).status_code == 401
    r = c.post("/api/v1/agents/test-standard/invoke", json={"prompt": "hi", "caller_id": "c"},
               headers={"X-API-Key": API_KEY, "X-AAB-Principal": "%%%not-base64%%%"})
    assert r.status_code == 400
    assert pdp.calls == [] and invoked == []


def test_fail_closed_and_outage_reported_on_recovery(aab):
    make, invoked = aab
    pdp = MockPDP("allow")
    c = make(pdp)
    pdp.down = True
    r = _invoke(c)
    assert r.status_code == 503 and r.json()["detail"]["reason"] == "authorization unavailable"
    assert _invoke(c).status_code == 503
    assert invoked == []
    pdp.down = False
    assert _invoke(c).status_code == 202
    assert len(pdp.outages) == 1 and pdp.outages[0]["denied_count"] == 2


def test_elevated_trust_check_still_applies(aab):
    make, invoked = aab
    pdp = MockPDP("allow")
    c = make(pdp)
    assert _invoke(c, agent="test-elevated", key=API_KEY).status_code == 403
    assert pdp.calls == []  # refused before any round trip
    assert _invoke(c, agent="test-elevated", key=ELEVATED_KEY).status_code == 202


def test_mcp_path_is_authorized_too(aab):
    make, invoked = aab
    c = make(MockPDP("deny"))
    r = _mcp(c).json()
    assert r["error"]["code"] == -32603 and "not authorized" in r["error"]["message"]
    assert invoked == []
    c = make(MockPDP("allow"))
    r = _mcp(c).json()
    assert "result" in r and invoked[-1]["agent_id"] == "test-standard"
    assert "AAB_DELEGATION_CHAIN" in invoked[-1]["env"]


def test_required_without_url_refuses_everything(client, monkeypatch):
    c = client(AAB_REQUIRED="1")
    monkeypatch.delenv("AAB_URL", raising=False)
    r = _invoke(c)
    assert r.status_code == 503
    assert "not authorized" in _mcp(c).json()["error"]["message"]


def test_no_route_invokes_an_agent_without_authorization(aab):
    """F0.8 routing test: every route is classified; every invoking route is gated.

    A new route fails this test until it is listed here, so an ungoverned path
    to an agent cannot be added by accident.
    """
    make, invoked = aab
    c = make(MockPDP("deny"))
    from src.main import app

    def flat(routes):
        # FastAPI 0.16x keeps an included router as one entry (original_router holds its
        # routes); without this the MCP bridge and the page-read route were never seen.
        for r in routes:
            inner = getattr(r, "original_router", None)
            yield from flat(inner.routes) if inner is not None else (r,)

    routes = {(m, r.path) for r in flat(app.routes) for m in getattr(r, "methods", set()) or set()}
    assert ("POST", "/mcp") in routes and ("POST", "/api/v1/web/read") in routes, routes
    invoking = {("POST", "/api/v1/agents/{agent_id}/invoke"), ("POST", "/mcp")}
    # Gated by its own broker decision (web.read:get, tests/test_web_read.py); invokes no agent.
    brokered = {("POST", "/api/v1/web/read")}
    read_only = {
        ("GET", "/health"),
        ("GET", "/api/v1/agents"),
        ("GET", "/api/v1/jobs/{job_id}"),
        ("GET", "/.well-known/agent.json"),
    }
    unclassified = routes - invoking - brokered - read_only - {("HEAD", p) for _, p in read_only}
    assert unclassified == set(), f"classify these routes: {unclassified}"
    for agent in ("test-standard", "test-elevated"):
        for key in (API_KEY, ELEVATED_KEY):
            assert _invoke(c, agent=agent, key=key).status_code in (403,)
            _mcp(c, agent=agent)
    assert invoked == []


def test_child_chain_not_inherited_from_gateway_env(client, monkeypatch):
    client()
    monkeypatch.setenv("AAB_DELEGATION_CHAIN", '[{"forged": true}]')
    from src import invoker

    assert "AAB_DELEGATION_CHAIN" not in invoker.child_env()
