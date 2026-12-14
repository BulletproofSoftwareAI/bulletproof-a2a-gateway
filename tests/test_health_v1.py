"""health/v1 conformance (bulletproof-marketplace contracts/health-v1.md).

The contract's conformance list: the shape; 503 only when a required check is down; every
optional dependency `off` when unconfigured and `degraded` (never `down`) when it fails; no
URL or secret in any `detail`; public and uncached. Built from in-process state: no call to
the broker or the audit sink.
"""
from __future__ import annotations

import re
import sys

import pytest

from src import authz

SEMVER = re.compile(r"^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$")
SNAKE = re.compile(r"^[a-z][a-z0-9_]*$")
# A detail carries counts, versions and error class names only.
LEAKS = re.compile(r"://|(?:^|\s)/[A-Za-z]|\\|@|token|secret|password|EXAMPLE-", re.I)


def assert_health_v1(body: dict, code: int, name: str) -> None:
    assert body["contract"] == "health/v1"
    assert body["name"] == name
    assert SEMVER.match(body["version"]), body["version"]
    assert body["status"] in ("ok", "degraded", "down")
    assert isinstance(body["checks"], list) and body["checks"]
    seen = set()
    for c in body["checks"]:
        assert set(c) == {"name", "status", "detail"}, c
        assert SNAKE.match(c["name"]) and c["name"] not in seen, c
        seen.add(c["name"])
        assert c["status"] in ("ok", "degraded", "down", "off"), c
        assert isinstance(c["detail"], str) and c["detail"] and not LEAKS.search(c["detail"]), c
    ranks = {"ok": 0, "degraded": 1, "down": 2}
    worst = max((ranks[c["status"]] for c in body["checks"] if c["status"] != "off"), default=0)
    assert ranks[body["status"]] == worst
    assert code == (503 if body["status"] == "down" else 200)



def by_name(body):
    return {c["name"]: c for c in body["checks"]}


@pytest.fixture(autouse=True)
def _no_outage():
    authz._outage.clear()
    yield
    authz._outage.clear()


def test_installed_alone_is_ok(client, monkeypatch):
    monkeypatch.delenv("AAB_URL", raising=False)
    monkeypatch.delenv("A2A_AUDIT_EVENT_ROUTER_TOKEN", raising=False)
    r = client().get("/health")
    body = r.json()
    assert_health_v1(body, r.status_code, "a2a-gateway")
    assert body["status"] == "ok"
    checks = by_name(body)
    assert checks["registry"]["status"] == "ok" and checks["registry"]["detail"].endswith(" agents")
    assert checks["api_keys"] == {"name": "api_keys", "status": "ok", "detail": "3 configured"}
    assert checks["authz_broker"]["status"] == "off"
    assert checks["audit_sink"]["status"] == "off"
    assert r.headers["cache-control"] == "no-store"
    assert r.headers["content-type"].startswith("application/json")


def test_no_api_keys_is_off_not_down(client):
    r = client(API_KEYS="").get("/health")
    assert r.status_code == 200 and by_name(r.json())["api_keys"]["status"] == "off"


def test_broker_outage_is_degraded_never_down(client, monkeypatch):
    monkeypatch.setenv("AAB_URL", "http://broker.invalid:8440")
    monkeypatch.setenv("AAB_NODE_ID", "node-1")
    monkeypatch.setenv("AAB_PEP_TOKEN", "EXAMPLE-pep-token")
    c = client()
    assert by_name(c.get("/health").json())["authz_broker"] == {
        "name": "authz_broker", "status": "ok", "detail": "no outage"}
    authz._record_failure("ConnectError")
    authz._record_failure("ConnectError")
    r = c.get("/health")
    body = r.json()
    assert_health_v1(body, r.status_code, "a2a-gateway")
    assert r.status_code == 200 and body["status"] == "degraded"
    assert by_name(body)["authz_broker"]["detail"] == "unreachable; 2 invokes denied"


def test_broker_without_node_id_or_token_is_degraded(client, monkeypatch):
    monkeypatch.setenv("AAB_URL", "http://broker.invalid:8440")
    monkeypatch.delenv("AAB_NODE_ID", raising=False)
    monkeypatch.delenv("AAB_PEP_TOKEN", raising=False)
    body = client().get("/health").json()
    assert by_name(body)["authz_broker"]["status"] == "degraded"


def test_audit_sink_states(client, monkeypatch):
    monkeypatch.setenv("A2A_AUDIT_EVENT_ROUTER_TOKEN", "EXAMPLE-router-token")
    c = client()
    audit = sys.modules["src.audit"]
    assert by_name(c.get("/health").json())["audit_sink"]["detail"] == "no event yet"
    audit.SINK_STATUS["last"] = "ok"
    assert by_name(c.get("/health").json())["audit_sink"]["detail"] == "last event delivered"
    audit.SINK_STATUS["last"] = "HTTP 401"
    r = c.get("/health")
    body = r.json()
    assert_health_v1(body, r.status_code, "a2a-gateway")
    assert by_name(body)["audit_sink"] == {"name": "audit_sink", "status": "degraded",
                                           "detail": "last event failed (HTTP 401)"}
    assert r.status_code == 200


def test_a_failed_audit_post_is_recorded_without_the_url(app_env):
    import asyncio

    app_env()
    audit = sys.modules["src.audit"]
    asyncio.run(audit.emit_audit_event(category="a2a", event="invoke", agent_id="a", caller_id="c",
                                 job_id="j", trust_level="standard"))
    assert audit.SINK_STATUS["last"] and "127.0.0.1" not in audit.SINK_STATUS["last"]


def test_broken_registry_is_down_and_503(client, monkeypatch):
    c = client()
    main = sys.modules["src.main"]

    def broken():
        raise RuntimeError("registry file unreadable at /etc/registry.yaml")

    monkeypatch.setattr(main, "list_agents", broken)
    r = c.get("/health")
    body = r.json()
    assert_health_v1(body, r.status_code, "a2a-gateway")
    assert r.status_code == 503 and by_name(body)["registry"]["detail"] == "RuntimeError"


def test_older_fields_are_kept(default_client):
    body = default_client.get("/health").json()
    assert body["service"] == "a2a-gateway" and "agent_count" in body and "timestamp" in body


def test_conformance_helper_rejects_a_leaky_detail():
    body = {"contract": "health/v1", "name": "a2a-gateway", "version": "1.0.0", "status": "ok",
            "checks": [{"name": "authz_broker", "status": "ok", "detail": "http://broker:8440"}]}
    with pytest.raises(AssertionError):
        assert_health_v1(body, 200, "a2a-gateway")
