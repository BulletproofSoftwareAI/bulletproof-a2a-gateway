"""1.2.13: which caller the MCP audit events record, and how MCP treats caller_id.

The MCP bridge uses ``"mcp-client"`` when ``caller_id`` is missing, empty or
null. No test read ``caller_id`` from an MCP audit event, so a change that put
the default (or nothing) into ``invoke_start``, the closing event or the
``invoke_error`` event, or that cut the caller short, passed the suite. These
tests check the body actually POSTed (an httpx MockTransport) on every event of
an MCP invocation, for each outcome. They also pin the wrong-type refusals, the
per-caller rate limit, the published schema for ``caller_id``, and the full REST
internal-error text.
"""

from __future__ import annotations

import asyncio
import re

import pytest
from fastapi.testclient import TestClient

from tests.conftest import API_KEY
from tests.test_hostile_exception_attributes import _run_job
from tests.test_large_return_codes import posted  # noqa: F401 - the fixture, used by name
from tests.test_unnameable_exceptions import _raiser, _with_executor

H = {"X-API-Key": API_KEY}
MISSING = object()


def _body(caller_id=MISSING, **extra):
    arguments = {"prompt": "hi", **extra}
    if caller_id is not MISSING:
        arguments["caller_id"] = caller_id
    return {"jsonrpc": "2.0", "id": 12, "method": "tools/call",
            "params": {"name": "test-standard", "arguments": arguments}}


def _ir():
    import src.invoker as invoker  # app_env reloads the module: take its class at call time

    return invoker.InvocationResult


def _returner(make):
    async def ex(_agent_id, _full_prompt, _context):
        return make()

    return ex


class _Halt(BaseException):
    """Neither an Exception nor an interrupt the gateway re-raises."""


# outcome -> (executor factory, closing event)
OUTCOMES = {
    "complete": (lambda: _returner(lambda: _ir()(success=True, output="ok", return_code=0)), "invoke_complete"),
    "failed": (lambda: _returner(lambda: _ir()(success=False, error="bad", return_code=2)), "invoke_failed"),
    "raised": (lambda: _raiser(lambda: RuntimeError("boom")), "invoke_error"),
    "cancelled": (lambda: _raiser(asyncio.CancelledError), "invoke_error"),
    "interrupted": (lambda: _raiser(lambda: _Halt("halt")), "invoke_error"),
}

# caller_id sent -> caller_id recorded (the documented default is the literal "mcp-client")
CALLERS = {
    "missing": (MISSING, "mcp-client"),
    "empty": ("", "mcp-client"),
    "null": (None, "mcp-client"),
    "named": ("svc-a", "svc-a"),
    # Kept exactly: not trimmed, not lower-cased, line breaks not removed.
    "exact": ("  Svc-A\r\nX ", "  Svc-A\r\nX "),
    "256-plain": ("c" * 256, "c" * 256),
    "256-astral": ("\U0001F600" * 256, "\U0001F600" * 256),
}


class TestMcpAuditRecordsTheCaller:
    @pytest.mark.parametrize("outcome", list(OUTCOMES))
    @pytest.mark.parametrize("caller", list(CALLERS))
    def test_every_event_records_the_caller(self, app_env, monkeypatch, posted, caller, outcome):  # noqa: F811
        sent, recorded = CALLERS[caller]
        make_executor, closing = OUTCOMES[outcome]
        main = _with_executor(app_env, monkeypatch, make_executor())
        r = TestClient(main.app, raise_server_exceptions=False).post("/mcp", json=_body(sent), headers=H)
        assert r.status_code == 200, r.status_code
        events = [(b["payload"]["event"], b["payload"]["caller_id"]) for b in posted]
        assert events == [("invoke_start", recorded), (closing, recorded)], [
            (e, c if len(c) < 20 else f"{c[:5]}...({len(c)})") for e, c in events
        ]


class TestRestAuditRecordsTheCaller:
    @pytest.mark.parametrize("outcome", list(OUTCOMES))
    @pytest.mark.parametrize("caller", ["named", "exact", "256-plain", "256-astral"])
    def test_every_event_records_the_caller(self, app_env, monkeypatch, posted, caller, outcome):  # noqa: F811
        sent, recorded = CALLERS[caller]
        make_executor, closing = OUTCOMES[outcome]
        main = _with_executor(app_env, monkeypatch, make_executor())
        r = TestClient(main.app, raise_server_exceptions=False).post(
            "/api/v1/agents/test-standard/invoke", json={"prompt": "hi", "caller_id": sent}, headers=H)
        assert r.status_code == 202, r.status_code
        events = [(b["payload"]["event"], b["payload"]["caller_id"]) for b in posted]
        assert events == [("invoke_start", recorded), (closing, recorded)]


class TestRestNonFiniteNumbers:
    @pytest.mark.parametrize("number", ["NaN", "Infinity", "-Infinity", "1e400"])
    @pytest.mark.parametrize("field", ["prompt", "context", "caller_id"])
    def test_is_422_with_no_event(self, app_env, posted, field, number):  # noqa: F811
        fields = {"prompt": '"hi"', "caller_id": '"svc"', field: number}
        body = "{" + ", ".join(f'"{k}": {v}' for k, v in fields.items()) + "}"
        r = TestClient(app_env().app, raise_server_exceptions=False).post(
            "/api/v1/agents/test-standard/invoke", content=body,
            headers={**H, "Content-Type": "application/json"})
        assert r.status_code == 422, r.status_code
        assert r.json()["detail"][0]["input"] in ("nan", "inf", "-inf")
        assert posted == []


class TestMcpCallerIdTypes:
    @pytest.mark.parametrize("value", [0, False, True, [], {}, 1.5, 12345, ["a"]],
                             ids=["zero", "false", "true", "list", "dict", "float", "int", "list-of-str"])
    def test_wrong_type_is_32602_with_no_event(self, app_env, monkeypatch, posted, value):  # noqa: F811
        main = app_env()
        r = TestClient(main.app, raise_server_exceptions=False).post("/mcp", json=_body(value), headers=H)
        assert r.json()["error"]["code"] == -32602, r.text[:200]
        assert posted == []

    def test_null_context_is_accepted_as_absent(self, app_env, monkeypatch, posted):  # noqa: F811
        main = app_env()
        r = TestClient(main.app, raise_server_exceptions=False).post("/mcp", json=_body("svc", context=None), headers=H)
        assert r.json()["result"]["isError"] is False, r.text[:200]


class TestMcpRateLimitPerCaller:
    def test_two_named_callers_have_separate_buckets(self, app_env, monkeypatch, posted):  # noqa: F811
        main = app_env(RATE_LIMIT_RPM="1")
        c = TestClient(main.app, raise_server_exceptions=False)
        assert "result" in c.post("/mcp", json=_body("caller-a"), headers=H).json()
        assert "result" in c.post("/mcp", json=_body("caller-b"), headers=H).json()
        assert c.post("/mcp", json=_body("caller-a"), headers=H).json()["error"]["code"] == -32429
        assert c.post("/mcp", json=_body(), headers=H).json().get("result") is not None  # the default has its own

    def test_changing_caller_id_does_not_evade_the_limit(self, app_env, monkeypatch, posted):  # noqa: F811
        main = app_env(RATE_LIMIT_RPM="1")
        c = TestClient(main.app, raise_server_exceptions=False)
        for i in range(5):  # the default limit per key: five times the limit per caller
            assert "result" in c.post("/mcp", json=_body(f"caller-{i}"), headers=H).json()
        assert c.post("/mcp", json=_body("caller-5"), headers=H).json()["error"]["code"] == -32429


class TestPublishedSchema:
    def test_caller_id_is_a_string_and_no_other_keys_are_allowed(self, app_env):
        app_env()
        import src.adapters.mcp_bridge as bridge

        schema = bridge._tool_for_agent("test-standard")["inputSchema"]
        assert schema["properties"]["caller_id"]["type"] == "string"
        assert schema["properties"]["context"]["type"] == "string"
        assert schema["additionalProperties"] is False


# The reference is uuid4().hex: 32 lowercase hex digits.
INTERNAL = re.compile(r"internal error \(reference [0-9a-f]{32}\); the detail is in the gateway log")


class TestRestInternalErrorText:
    def test_full_text(self, app_env, monkeypatch):
        main = _with_executor(app_env, monkeypatch, _raiser(lambda: RuntimeError("boom")))

        async def fake_emit(**_kw):
            return None

        monkeypatch.setattr(main, "emit_audit_event", fake_emit)
        assert _run_job(main) is None
        assert INTERNAL.fullmatch(main._jobs["j-h"].error), main._jobs["j-h"].error
