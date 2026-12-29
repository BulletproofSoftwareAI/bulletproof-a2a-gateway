"""Every pinned aab-principal-v1 vector, through the gateway, decided by the real broker code.

``test_contract_aab_principal_v1.py`` uses a stand-in broker whose verdict is the vector's.
Here the broker is ``aab`` itself (the pinned dependency): its policy, identity check,
``/v1/decide`` route, signature and ledger. Only the network between the two is replaced,
and both clocks stand at the vector's ``now``. REST and MCP must reach the same outcome.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone

import httpx
import pytest
import yaml
from aab.auth import TokenEntry, TokenStore
from aab.broker import CredentialBroker
from aab.crypto import SigningKey
from aab.engine import ControlPlane
from aab.ledger import Ledger
from aab.server import create_app
from fastapi.testclient import TestClient

from tests.conftest import API_KEY
from tests.test_authz import aab  # noqa: F401  (a fixture)
from tests.test_contract_aab_principal_v1 import DOC, RAW, REFUSED_AT_PEP, VECTORS_SHA256

BY_ID = {v["id"]: v for v in DOC["vectors"]}


class RealBroker:
    """The broker's own app, called in process. ``now`` is its clock."""

    def __init__(self, tmp_path, now, capabilities):
        policy = tmp_path / "policy.yaml"
        policy.write_text(yaml.safe_dump({
            "policy_version": "contract.1",
            "agents": {BY_ID["valid"]["principal"]["agent_class"]: {
                "mode": "enforce",
                "identities": [DOC["test_keys"]["agent"]["did"]],
                "grant": {"capabilities": capabilities, "ceiling": "internal", "reach": ["internal"]},
            }},
        }))
        key = SigningKey.generate()
        self.node_id = key.did
        self.plane = ControlPlane(policy, Ledger(tmp_path / "ledger.db", key, synchronous="NORMAL"), key,
                                  CredentialBroker(allow_dev=True),
                                  clock=lambda: datetime.fromtimestamp(now, timezone.utc))
        tokens = TokenStore([TokenEntry("gateway", hashlib.sha256(b"pep-token").digest(), frozenset({"pep"}))])
        self.client = TestClient(create_app(self.plane, tokens))
        self.requests = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests += 1
        r = self.client.request(request.method, request.url.path, content=request.content,
                                headers={"Authorization": request.headers["authorization"],
                                         "Content-Type": "application/json"})
        return httpx.Response(r.status_code, content=r.content)

    def last_decision(self):
        return list(self.plane.ledger.iter_kind("decision"))[-1]


@pytest.fixture
def gateway(aab, tmp_path, monkeypatch):  # noqa: F811
    make, invoked = aab

    def start(vector, capabilities):
        now = vector["now"]
        registry = tmp_path / "registry.yaml"
        registry.write_text(yaml.safe_dump({"version": "1.0.0", "gateway_port": 8100, "agents": [{
            "agent_id": vector["request"]["target_agent_id"], "description": "The vector's target.",
            "externally_callable": True,
            "trust_level": "standard", "capabilities": ["testing"], "allowed_tools": [], "max_tokens": 512}]}))
        broker = RealBroker(tmp_path, now, capabilities)
        c = make(broker, A2A_REGISTRY_PATH=str(registry))
        monkeypatch.setenv("AAB_NODE_ID", broker.node_id)
        from src import authz

        class VectorClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.fromtimestamp(now, tz)

        monkeypatch.setattr(authz, "datetime", VectorClock)
        return c, broker, invoked

    return start


def _send(c, surface, vector):
    """``(ran, reason)`` of the vector's call on ``surface``."""
    target = vector["request"]["target_agent_id"]
    headers = {"X-API-Key": API_KEY}
    if vector["header"] is not None:
        headers["X-AAB-Principal"] = vector["header"]
    if surface == "rest":
        r = c.post(f"/api/v1/agents/{target}/invoke", json={"prompt": "hi", "caller_id": "c1"}, headers=headers)
        assert r.status_code in (202, 400, 401, 403), r.text
        return r.status_code == 202, r.text
    from src.adapters.mcp_bridge import tool_name_for_agent

    r = c.post("/mcp", headers=headers, json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": tool_name_for_agent(target), "arguments": {"prompt": "hi"}}})
    body = r.json()
    if "error" in body:
        assert body["error"]["message"].startswith("not authorized: "), body
        return False, body["error"]["message"]
    return True, ""


@pytest.mark.parametrize("surface", ["rest", "mcp"])
@pytest.mark.parametrize("vector", DOC["vectors"], ids=lambda v: v["id"])
def test_vector_through_gateway_and_real_broker(gateway, vector, surface):
    assert hashlib.sha256(RAW).hexdigest() == VECTORS_SHA256
    c, broker, invoked = gateway(vector, {"a2a.invoke": ["invoke"]})
    ran, reason = _send(c, surface, vector)
    expect = vector["expect"]

    assert ran is expect["valid"], reason
    assert [i["agent_id"] for i in invoked] == ([vector["request"]["target_agent_id"]] if expect["valid"] else [])
    if expect.get("error") in REFUSED_AT_PEP:
        assert "X-AAB-Principal" in reason
        assert broker.requests == 0
        return
    assert broker.requests == 1
    assert broker.last_decision()["decision"] == ("allow" if expect["valid"] else "deny")
    if not expect["valid"]:
        assert "identity not verified" in reason
        assert broker.last_decision()["detail"] == expect["broker_detail"]


@pytest.mark.parametrize("surface", ["rest", "mcp"])
def test_verified_caller_without_the_grant_is_refused(gateway, surface):
    vector = BY_ID["valid"]
    c, broker, invoked = gateway(vector, {"db.read": ["get"]})
    ran, reason = _send(c, surface, vector)
    assert (ran, invoked, broker.requests) == (False, [], 1)
    assert "capability not granted" in reason
    assert broker.last_decision()["reason"] == "capability not granted"
