"""Audit emission: the wire shape must match the sink's contract.

The sink (bulletproof-event-router) answers HTTP 422 to a body that carries
``event`` where it requires ``type``, or a dotted ``category`` where it
requires a dotless taxonomy key. The invoke itself still succeeds, so a wrong
shape loses every audit event without any visible failure. These tests pin
the contract (REQ-ED-006) so it cannot silently regress.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import logging

import httpx
import pytest

from src import audit
from src.audit import (
    AUDIT_SOURCE,
    DEFAULT_AUDIT_TIMEOUT_S,
    _audit_timeout_s,
    build_audit_event,
    emit_audit_event,
)

REQUIRED_TOP_LEVEL = {"category", "type", "source", "timestamp", "correlation_id", "payload"}

SINK_URL = "https://sink.test/events"


def run(coro):
    return asyncio.run(coro)


def _kwargs(event: str = "invoke_start", **overrides):
    kwargs = dict(
        category="agent.dispatch",
        event=event,
        agent_id="conductor-kernel:ciso",
        caller_id="orchestrator-session",
        job_id="52388fec-3a3a-4402-b079-c1d4c518f92e",
        trust_level="standard",
        extra={"channel": "rest", "prompt_len": 42},
    )
    kwargs.update(overrides)
    return kwargs


def _build(event: str = "invoke_start", **overrides):
    return build_audit_event(**_kwargs(event, **overrides))


def _emit(event: str = "invoke_start", **overrides):
    return run(emit_audit_event(**_kwargs(event, **overrides)))


class TestSinkContract:
    def test_top_level_keys_match_req_ed_006(self):
        body = _build()
        assert REQUIRED_TOP_LEVEL <= set(body)

    def test_category_is_a_dotless_taxonomy_key(self):
        """The sink's validator: 'category must be a non-empty taxonomy key without dots'."""
        for event in ("invoke_start", "invoke_complete", "invoke_failed", "invoke_error"):
            body = _build(event)
            assert body["category"] and "." not in body["category"], body

    def test_type_is_a_bare_name_the_sink_qualifies_itself(self):
        """The router matches rules on f"{category}.{type}"; a pre-qualified type
        would become external.external.agent_invoked and match nothing."""
        for event in ("invoke_start", "invoke_complete", "invoke_failed", "invoke_error"):
            body = _build(event)
            assert body["type"] and "." not in body["type"], body

    def test_no_legacy_event_key_at_top_level(self):
        """``event`` was the defect: the sink has no such field and 422s."""
        assert "event" not in _build()

    def test_source_and_correlation(self):
        body = _build()
        assert body["source"] == AUDIT_SOURCE
        assert body["correlation_id"] == "52388fec-3a3a-4402-b079-c1d4c518f92e"


class TestTaxonomyMapping:
    def test_invoke_start_is_the_prd17_external_agent_invoked_event(self):
        body = _build("invoke_start")
        assert (body["category"], body["type"]) == ("external", "agent_invoked")
        assert f"{body['category']}.{body['type']}" == "external.agent_invoked"

    @pytest.mark.parametrize(
        "event,expected",
        [
            ("invoke_complete", "agent_completed"),
            ("invoke_failed", "agent_failed"),
            ("invoke_error", "agent_failed"),
        ],
    )
    def test_terminal_events_stay_in_the_external_category(self, event, expected):
        body = _build(event)
        assert body["category"] == "external"
        assert body["type"] == expected

    def test_unknown_event_falls_back_to_first_category_segment(self):
        body = _build("something_new")
        assert body["category"] == "agent"
        assert body["type"] == "something_new"


class TestPayload:
    def test_payload_carries_taxonomy_required_fields(self):
        """external.agent_invoked payload_schema requires agent_id and caller_type."""
        p = _build()["payload"]
        assert p["agent_id"] == "conductor-kernel:ciso"
        assert p["caller_type"] == "rest"

    def test_caller_type_derives_from_channel_with_safe_default(self):
        assert _build(extra={"channel": "mcp"})["payload"]["caller_type"] == "mcp"
        assert _build(extra={})["payload"]["caller_type"] == "unknown"
        assert _build(extra=None)["payload"]["caller_type"] == "unknown"

    def test_gateway_vocabulary_is_preserved_in_payload(self):
        p = _build("invoke_complete")["payload"]
        assert p["gateway_category"] == "agent.dispatch"
        assert p["event"] == "invoke_complete"
        assert p["job_id"] == "52388fec-3a3a-4402-b079-c1d4c518f92e"
        assert p["caller_id"] == "orchestrator-session"
        assert p["trust_level"] == "standard"

    def test_extra_is_merged_without_overriding_identity_fields(self):
        p = _build(extra={"channel": "rest", "agent_id": "spoofed", "success": True})["payload"]
        assert p["agent_id"] == "conductor-kernel:ciso"
        assert p["success"] is True

    def test_build_does_not_mutate_caller_extra(self):
        extra = {"channel": "rest"}
        _build(extra=extra)
        assert extra == {"channel": "rest"}


@pytest.fixture
def sink(monkeypatch):
    """Point emit_audit_event at a MockTransport and record what it POSTs.

    ``emit_audit_event`` constructs its own AsyncClient, so the transport is
    injected by wrapping the class the module resolves at call time.
    """

    def _install(handler):
        seen: list[httpx.Request] = []

        def _record(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return handler(request)

        real_client_cls = httpx.AsyncClient

        def _client(*args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(_record)
            return real_client_cls(*args, **kwargs)

        monkeypatch.setattr(audit, "EVENT_ROUTER_URL", SINK_URL)
        monkeypatch.setattr(audit.httpx, "AsyncClient", _client)
        return seen

    return _install


def _without_timestamp(body: dict) -> dict:
    return {k: v for k, v in body.items() if k != "timestamp"}


class TestEmission:
    """build_audit_event is only half the contract: the body has to reach the
    configured sink, and a rejection has to be visible in the log."""

    def test_posts_the_built_body_to_the_configured_sink(self, sink):
        seen = sink(lambda request: httpx.Response(202, json={"accepted": True}))
        assert _emit() is None
        assert len(seen) == 1
        assert seen[0].method == "POST"
        assert str(seen[0].url) == SINK_URL
        received = json.loads(seen[0].content)
        assert _without_timestamp(received) == _without_timestamp(_build())
        assert received["timestamp"]

    def test_content_type_is_json(self, sink):
        seen = sink(lambda request: httpx.Response(202))
        _emit()
        assert seen[0].headers["content-type"] == "application/json"

    def test_rejection_is_warned_with_the_sink_response_body(self, sink, caplog):
        detail = "category must be a non-empty taxonomy key without dots"
        sink(lambda request: httpx.Response(422, text=detail))
        with caplog.at_level(logging.WARNING, logger="src.audit"):
            assert _emit() is None
        assert "422" in caplog.text
        assert detail in caplog.text

    def test_warned_response_body_is_truncated(self, sink, caplog):
        sink(lambda request: httpx.Response(500, text="x" * 5000))
        with caplog.at_level(logging.WARNING, logger="src.audit"):
            _emit()
        assert "x" * 200 in caplog.text
        assert "x" * 201 not in caplog.text

    def test_connect_error_is_swallowed(self, sink, caplog):
        def _refuse(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection refused", request=request)

        sink(_refuse)
        with caplog.at_level(logging.WARNING, logger="src.audit"):
            assert _emit() is None
        assert "audit emission failed" in caplog.text

    def test_redirecting_sink_is_followed(self, sink, caplog):
        """httpx does not follow redirects by default; a 3xx from the sink used
        to be dropped silently and read as a successful delivery."""
        moved = "https://sink.test/v2/events"

        def _redirect(request: httpx.Request) -> httpx.Response:
            if str(request.url) == SINK_URL:
                return httpx.Response(307, headers={"location": moved})
            return httpx.Response(204)

        seen = sink(_redirect)
        with caplog.at_level(logging.WARNING, logger="src.audit"):
            assert _emit() is None
        assert [str(r.url) for r in seen] == [SINK_URL, moved]
        assert json.loads(seen[1].content)["type"] == "agent_invoked"
        assert caplog.text == ""


class TestTimeoutConfig:
    """A2A_AUDIT_TIMEOUT_S is read at import time, so a bad value must degrade
    to the default rather than stop the gateway from starting."""

    def test_unset_uses_the_default(self, monkeypatch):
        monkeypatch.delenv("A2A_AUDIT_TIMEOUT_S", raising=False)
        assert _audit_timeout_s() == DEFAULT_AUDIT_TIMEOUT_S

    def test_valid_value_is_used(self, monkeypatch):
        monkeypatch.setenv("A2A_AUDIT_TIMEOUT_S", "0.25")
        assert _audit_timeout_s() == 0.25

    @pytest.mark.parametrize("raw", ["", "   ", "abc", "1.5s", "0", "-0.5"])
    def test_unusable_values_fall_back_and_warn(self, monkeypatch, caplog, raw):
        monkeypatch.setenv("A2A_AUDIT_TIMEOUT_S", raw)
        with caplog.at_level(logging.WARNING, logger="src.audit"):
            assert _audit_timeout_s() == DEFAULT_AUDIT_TIMEOUT_S
        assert "A2A_AUDIT_TIMEOUT_S" in caplog.text

    def test_import_survives_an_unusable_value(self, monkeypatch):
        monkeypatch.setenv("A2A_AUDIT_TIMEOUT_S", "not-a-number")
        try:
            assert importlib.reload(audit).AUDIT_TIMEOUT_S == DEFAULT_AUDIT_TIMEOUT_S
        finally:
            # Leave the module as the rest of the suite found it.
            monkeypatch.delenv("A2A_AUDIT_TIMEOUT_S", raising=False)
            importlib.reload(audit)


class TestUnhandledInvokerErrorIsAudited:
    """A job that dies on an unexpected exception still emits a closing event.

    The MCP path always emitted ``invoke_error``; the REST background job used
    to mark the job failed and return before its only completion emit, so the
    sink saw an ``agent_invoked`` with no matching end.
    """

    @staticmethod
    def _wire(monkeypatch, module):
        events = []

        async def capture(**kwargs):
            events.append(kwargs)

        async def boom(*_args, **_kwargs):
            raise RuntimeError("adapter exploded")

        monkeypatch.setattr(module, "emit_audit_event", capture)
        monkeypatch.setattr(module, "invoke_agent", boom)
        return events

    def test_rest_job_emits_invoke_error(self, app_env, monkeypatch):
        from fastapi.testclient import TestClient

        from tests.conftest import API_KEY

        main = app_env()
        events = self._wire(monkeypatch, main)
        client = TestClient(main.app)
        r = client.post(
            "/api/v1/agents/test-standard/invoke",
            json={"prompt": "hi", "caller_id": "c-err"},
            headers={"X-API-Key": API_KEY},
        )
        assert r.status_code == 202
        job_id = r.json()["job_id"]
        assert [e["event"] for e in events] == ["invoke_start", "invoke_error"]
        closing = events[-1]
        assert closing["job_id"] == job_id
        assert closing["caller_id"] == "c-err"
        assert closing["agent_id"] == "test-standard"
        assert closing["extra"]["channel"] == "rest"
        # The closing event maps to the sink's failure type.
        assert build_audit_event(**closing)["type"] == "agent_failed"
        job = client.get(f"/api/v1/jobs/{job_id}", headers={"X-API-Key": API_KEY}).json()
        assert job["status"] == "failed"

    def test_mcp_call_emits_invoke_error(self, app_env, monkeypatch):
        from fastapi.testclient import TestClient

        from tests.conftest import API_KEY

        main = app_env()
        import src.adapters.mcp_bridge as bridge

        events = self._wire(monkeypatch, bridge)
        r = TestClient(main.app).post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "test-standard",
                    "arguments": {"prompt": "hi", "caller_id": "c-err"},
                },
            },
            headers={"X-API-Key": API_KEY},
        )
        assert r.json()["error"]["code"] == -32603
        assert [e["event"] for e in events] == ["invoke_start", "invoke_error"]
        assert events[-1]["extra"]["channel"] == "mcp"


class TestExecutorReturningANonResult:
    """A custom executor that returns something other than an InvocationResult.

    Custom executors are the documented extension point (src/invoker.py
    EXECUTORS). One that returns ``None`` used to make the REST job raise on
    ``result.success`` outside the job's ``try``: the job stayed ``running``
    forever and no closing audit event was emitted. On MCP the same case gave
    a bare HTTP 500. Every path must end the job in a terminal state and close
    the audit trail.
    """

    @staticmethod
    def _wire(monkeypatch, app_env, returned):
        main = app_env(A2A_INVOKER_EXECUTOR="broken")
        import src.adapters.mcp_bridge as bridge
        import src.invoker as invoker

        events = []

        async def capture(**kwargs):
            events.append(kwargs)

        async def broken(_agent_id, _prompt, _context):
            return returned

        monkeypatch.setitem(invoker.EXECUTORS, "broken", broken)
        monkeypatch.setattr(main, "emit_audit_event", capture)
        monkeypatch.setattr(bridge, "emit_audit_event", capture)
        return main, events

    @pytest.mark.parametrize("returned", [None, "plain text", {"success": True}])
    def test_rest_job_ends_failed_with_a_closing_event(self, app_env, monkeypatch, returned):
        from fastapi.testclient import TestClient

        from tests.conftest import API_KEY

        main, events = self._wire(monkeypatch, app_env, returned)
        client = TestClient(main.app, raise_server_exceptions=False)
        r = client.post(
            "/api/v1/agents/test-standard/invoke",
            json={"prompt": "hi", "caller_id": "c-none"},
            headers={"X-API-Key": API_KEY},
        )
        assert r.status_code == 202
        job_id = r.json()["job_id"]
        job = client.get(f"/api/v1/jobs/{job_id}", headers={"X-API-Key": API_KEY}).json()
        assert job["status"] == "failed", job
        assert job["completed_at"]
        assert "reference" in job["error"]
        assert len(events) == 2, events
        assert events[0]["event"] == "invoke_start"
        closing = events[-1]
        assert closing["job_id"] == job_id
        assert closing["extra"]["channel"] == "rest"
        assert build_audit_event(**closing)["type"] == "agent_failed"

    def test_mcp_call_returns_a_tool_error_with_a_closing_event(self, app_env, monkeypatch):
        from fastapi.testclient import TestClient

        from tests.conftest import API_KEY

        main, events = self._wire(monkeypatch, app_env, None)
        r = TestClient(main.app, raise_server_exceptions=False).post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "test-standard",
                    "arguments": {"prompt": "hi", "caller_id": "c-none"},
                },
            },
            headers={"X-API-Key": API_KEY},
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["result"]["isError"] is True, body
        assert "reference" in body["result"]["content"][0]["text"]
        assert [e["event"] for e in events] == ["invoke_start", "invoke_failed"]
        assert events[-1]["extra"]["channel"] == "mcp"

    def test_rest_job_ends_failed_when_invoke_agent_itself_returns_none(self, app_env, monkeypatch):
        """The job's own guard, independent of the invoker's normalisation."""
        from fastapi.testclient import TestClient

        from tests.conftest import API_KEY

        main = app_env()
        events = []

        async def capture(**kwargs):
            events.append(kwargs)

        async def returns_none(*_args, **_kwargs):
            return None

        monkeypatch.setattr(main, "emit_audit_event", capture)
        monkeypatch.setattr(main, "invoke_agent", returns_none)
        client = TestClient(main.app, raise_server_exceptions=False)
        r = client.post(
            "/api/v1/agents/test-standard/invoke",
            json={"prompt": "hi", "caller_id": "c-none"},
            headers={"X-API-Key": API_KEY},
        )
        job_id = r.json()["job_id"]
        job = client.get(f"/api/v1/jobs/{job_id}", headers={"X-API-Key": API_KEY}).json()
        assert job["status"] == "failed", job
        assert "NoneType" not in job["error"]
        assert [e["event"] for e in events] == ["invoke_start", "invoke_error"]
