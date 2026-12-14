"""API key authentication and trust-level enforcement."""

from __future__ import annotations

import pytest

from tests.conftest import ELEVATED_KEY, API_KEY

AUTHENTICATED_GETS = ["/api/v1/agents", "/api/v1/jobs/does-not-exist"]


def _invoke(client, agent_id, key=API_KEY, trust=None, caller="test-caller"):
    headers = {}
    if key is not None:
        headers["X-API-Key"] = key
    if trust is not None:
        headers["X-Trust-Level"] = trust
    return client.post(
        f"/api/v1/agents/{agent_id}/invoke",
        json={"prompt": "hello", "caller_id": caller},
        headers=headers,
    )


class TestApiKey:
    def test_health_is_public(self, default_client):
        r = default_client.get("/health")
        assert r.status_code == 200
        # health/v1: the status vocabulary is ok/degraded/down ("healthy" before it).
        assert r.json()["status"] == "ok" and r.json()["contract"] == "health/v1"

    def test_agent_card_is_public(self, default_client):
        assert default_client.get("/.well-known/agent.json").status_code == 200

    @pytest.mark.parametrize("path", AUTHENTICATED_GETS)
    def test_missing_key_is_401(self, default_client, path):
        r = default_client.get(path)
        assert r.status_code == 401

    @pytest.mark.parametrize("path", AUTHENTICATED_GETS)
    def test_wrong_key_is_403(self, default_client, path):
        r = default_client.get(path, headers={"X-API-Key": "not-a-real-key"})
        assert r.status_code == 403

    def test_valid_key_is_accepted(self, default_client):
        r = default_client.get("/api/v1/agents", headers={"X-API-Key": API_KEY})
        assert r.status_code == 200

    def test_second_configured_key_is_accepted(self, default_client):
        from tests.conftest import OTHER_KEY

        r = default_client.get("/api/v1/agents", headers={"X-API-Key": OTHER_KEY})
        assert r.status_code == 200

    def test_no_keys_configured_is_500_not_open(self, client):
        """An unconfigured server must fail closed, never allow through."""
        c = client(API_KEYS="")
        r = c.get("/api/v1/agents", headers={"X-API-Key": "anything"})
        assert r.status_code == 500

    def test_invoke_requires_key(self, default_client):
        assert _invoke(default_client, "test-standard", key=None).status_code == 401


PUBLIC_PATHS = {"/health", "/.well-known/agent.json"}


class TestNoOtherPublicRoutes:
    """SECURITY.md: every route except the two public ones needs X-API-Key.

    FastAPI serves /docs, /redoc and /openapi.json without authentication by
    default; they are switched off, and every registered route is probed so a
    route added later cannot be public by accident.
    """

    @pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"])
    def test_framework_doc_routes_are_not_served(self, default_client, path):
        assert default_client.get(path).status_code == 404

    def test_every_registered_route_but_the_public_two_needs_a_key(self, app_env):
        from fastapi.testclient import TestClient

        main = app_env()
        c = TestClient(main.app)
        # Union of the flat route table (catches framework routes such as
        # /openapi.json) and the in-process schema (catches routes on included
        # routers, e.g. /mcp, which newer FastAPI keeps out of the flat table).
        routes = set()
        for route in main.app.routes:
            path = getattr(route, "path", None)
            for method in getattr(route, "methods", None) or ():
                if path is not None:
                    routes.add((method.upper(), path))
        for path, ops in main.app.openapi()["paths"].items():
            routes.update((method.upper(), path) for method in ops)
        probed = 0
        for method, path in sorted(routes):
            if path in PUBLIC_PATHS or method in {"HEAD", "OPTIONS"}:
                continue
            concrete = path.replace("{agent_id}", "test-standard").replace("{job_id}", "x")
            r = c.request(method, concrete)
            assert r.status_code == 401, f"{method} {path} answered {r.status_code} without a key"
            probed += 1
        assert ("POST", "/mcp") in routes
        assert probed >= 4, "the route walk found too few routes to mean anything"


class TestTrustLevel:
    def test_standard_agent_needs_no_trust_header(self, default_client):
        assert _invoke(default_client, "test-standard").status_code == 202

    def test_elevated_agent_rejected_without_header(self, default_client):
        """Regression: this path was previously a no-op stub that let callers through."""
        r = _invoke(default_client, "test-elevated")
        assert r.status_code == 403
        assert "elevated" in r.json()["detail"].lower()

    def test_elevated_agent_rejected_for_standard_key(self, default_client):
        # A standard key cannot reach an elevated agent...
        assert _invoke(default_client, "test-elevated").status_code == 403

    def test_elevated_agent_rejected_even_with_forged_trust_header(self, default_client):
        # ...and cannot self-promote by asserting the header, which is the
        # bypass this check previously had.
        assert _invoke(default_client, "test-elevated", trust="elevated").status_code == 403

    def test_elevated_agent_allowed_for_elevated_key(self, default_client):
        assert _invoke(default_client, "test-elevated", key=ELEVATED_KEY).status_code == 202

    def test_unknown_agent_is_404(self, default_client):
        assert _invoke(default_client, "no-such-agent").status_code == 404

    def test_hidden_agent_is_not_invocable(self, default_client):
        assert _invoke(default_client, "test-hidden").status_code == 404
