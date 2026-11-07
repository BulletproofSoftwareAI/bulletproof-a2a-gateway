"""1.2.10: a return_code too long to write as text no longer drops the closing event.

Python refuses to convert an int of more than 4300 digits to text (its default
``sys.get_int_max_str_digits()``), so ``json.dumps`` raised for an exact int
``return_code`` such as ``10**4300`` and httpx never sent ``invoke_complete`` or
``invoke_failed``. Two layers now hold:

1. ``invoker.checked_result`` accepts a ``return_code`` only from -2**63 to
   2**63 - 1; anything else is a wrongly typed result (``failed``,
   ``invoke_failed``, MCP ``isError: true``).
2. ``audit.json_safe`` turns any int it cannot write as text into a text marker,
   so an event always encodes.

These tests check the body that is actually POSTed (an httpx MockTransport).
Also: an int ``success`` is a wrongly typed result, and the ``error`` cut is at
exactly 4096 characters.
"""

from __future__ import annotations

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from tests.test_hostile_exception_attributes import _run_job
from tests.test_unnameable_exceptions import MCP_BODY, H, _with_executor


def _ir():
    import src.invoker as invoker  # app_env reloads the module: take its class at call time

    return invoker.InvocationResult


def _returner(make):
    async def ex(_agent_id, _full_prompt, _context):
        return make()

    return ex


@pytest.fixture
def posted(monkeypatch):
    """Every audit body the real emit_audit_event POSTs, decoded as strict JSON."""
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content, parse_constant=lambda c: pytest.fail(f"non-strict {c}")))
        return httpx.Response(202)

    real = httpx.AsyncClient

    def client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client)
    return bodies


def _events(bodies):
    return [b["payload"]["event"] for b in bodies]


# return_code -> (REST status, closing event, return_code in the event)
CODES = {
    "4300-digits": (10**4299, "failed", "invoke_failed", -1),
    "4301-digits": (10**4300, "failed", "invoke_failed", -1),
    "5001-digits": (10**5000, "failed", "invoke_failed", -1),
    "negative-4401-digits": (-(10**4400), "failed", "invoke_failed", -1),
    "int64-max": (2**63 - 1, "completed", "invoke_complete", 2**63 - 1),
    "int64-min": (-(2**63), "completed", "invoke_complete", -(2**63)),
    "int64-max-plus-1": (2**63, "failed", "invoke_failed", -1),
    "int64-min-minus-1": (-(2**63) - 1, "failed", "invoke_failed", -1),
}


class TestRest:
    @pytest.mark.parametrize("kind", list(CODES))
    def test_closing_event_is_posted(self, app_env, monkeypatch, posted, kind):
        code, status, event, sent_code = CODES[kind]
        main = _with_executor(app_env, monkeypatch, _returner(lambda: _ir()(success=True, output="ok", return_code=code)))
        assert _run_job(main) is None
        assert main._jobs["j-h"].status.value == status
        assert _events(posted) == [event], _events(posted)
        assert posted[0]["payload"]["return_code"] == sent_code


class TestMcp:
    @pytest.mark.parametrize("kind", list(CODES))
    def test_closing_event_is_posted(self, app_env, monkeypatch, posted, kind):
        code, status, event, sent_code = CODES[kind]
        main = _with_executor(app_env, monkeypatch, _returner(lambda: _ir()(success=True, output="ok", return_code=code)))
        r = TestClient(main.app, raise_server_exceptions=False).post("/mcp", json=MCP_BODY, headers=H)
        assert r.status_code == 200 and r.json()["result"]["isError"] is (status == "failed"), r.text[:200]
        assert _events(posted) == ["invoke_start", event], _events(posted)
        assert posted[1]["payload"]["return_code"] == sent_code


class TestJsonSafeInts:
    def test_an_int_that_can_be_written_is_kept(self):
        from src.audit import json_safe

        assert json_safe(10**4299) == 10**4299
        assert json_safe(-(10**4299)) == -(10**4299)

    @pytest.mark.parametrize(
        "value", [10**4300, -(10**4300), 10**5000, -(10**4400)], ids=["4301", "-4301", "5001", "-4401"]
    )
    def test_an_int_too_long_for_text_becomes_a_marker(self, value):
        from src.audit import json_safe

        out = json_safe(value)
        assert out == f"<int too large for text: {value.bit_length()} bits>"

    def test_an_event_with_a_huge_int_is_posted(self, posted):
        import asyncio

        from src import audit

        asyncio.run(audit.emit_audit_event(
            category="agent.dispatch", event="invoke_complete", agent_id="a", caller_id="c",
            job_id="j", trust_level="standard",
            extra={"channel": "rest", "success": True, "return_code": 10**4300, "other": [-(10**5000)]},
        ))
        assert len(posted) == 1
        assert posted[0]["payload"]["return_code"].startswith("<int too large for text: ")


class TestSuccessMustBeABool:
    @pytest.mark.parametrize("value", [1, 0])
    def test_int_success_ends_the_job_failed(self, app_env, monkeypatch, posted, value):
        main = _with_executor(app_env, monkeypatch, _returner(lambda: _ir()(success=value, output="ok")))
        assert _run_job(main) is None
        job = main._jobs["j-h"]
        assert job.status.value == "failed" and job.error.startswith("agent invocation failed (reference ")
        assert _events(posted) == ["invoke_failed"]

    def test_int_success_is_an_mcp_error_result(self, app_env, monkeypatch, posted):
        main = _with_executor(app_env, monkeypatch, _returner(lambda: _ir()(success=1, output="ok")))
        r = TestClient(main.app, raise_server_exceptions=False).post("/mcp", json=MCP_BODY, headers=H)
        assert r.status_code == 200 and r.json()["result"]["isError"] is True, r.text[:200]
        assert _events(posted) == ["invoke_start", "invoke_failed"]


class TestErrorCutAt4096:
    @pytest.mark.parametrize("length", [4095, 4096])
    def test_up_to_4096_characters_are_kept(self, length):
        from src.audit import build_audit_event

        body = build_audit_event(category="agent.dispatch", event="invoke_error", agent_id="a",
                                 caller_id="c", job_id="j", trust_level="standard", extra={"error": "x" * length})
        assert body["payload"]["error"] == "x" * length

    @pytest.mark.parametrize("length", [4097, 5000, 8192, 16383, 16384, 16385])
    def test_longer_texts_are_cut_to_4096(self, length):
        from src.audit import build_audit_event

        body = build_audit_event(category="agent.dispatch", event="invoke_error", agent_id="a",
                                 caller_id="c", job_id="j", trust_level="standard", extra={"error": "x" * length})
        assert body["payload"]["error"] == "x" * 4096 + f"… (cut; {length} characters in all)"


class TestJsonSafeContract:
    """What the json_safe docstring promises, case by case."""

    def test_a_cycle_becomes_a_placeholder(self):
        from src.audit import build_audit_event

        loop: list = []
        loop.append(loop)
        body = build_audit_event(category="agent.dispatch", event="invoke_error", agent_id="a",
                                 caller_id="c", job_id="j", trust_level="standard", extra={"loop": loop})
        json.dumps(body, allow_nan=False)
        assert "<nested too deep>" in json.dumps(body)

    def test_a_str_subclass_becomes_its_plain_characters(self):
        from src.audit import json_safe

        class Text(str):
            pass

        out = json_safe(Text("a\ud800b"))
        assert type(out) is str and out == "a\ufffdb"

    def test_the_correlation_id_is_made_safe(self):
        from src.audit import build_audit_event

        body = build_audit_event(category="agent.dispatch", event="invoke_start", agent_id="a",
                                 caller_id="c", job_id="j\ud800", trust_level="standard")
        assert body["correlation_id"] == "j\ufffd"

    def test_a_key_that_is_not_plain_text_becomes_its_class_name(self):
        from src.audit import json_safe

        assert json_safe({1: "a", 2: "b", "k": "v"}) == {"<int>": "b", "k": "v"}


class TestFailedResultWithOutOfRangeCode:
    """success=False does not let an out-of-range return_code through: the generic error is used."""

    def _make(self):
        return _ir()(success=False, output=None, error="the executor's own text", return_code=10**4300)

    def test_rest(self, app_env, monkeypatch, posted):
        main = _with_executor(app_env, monkeypatch, _returner(self._make))
        assert _run_job(main) is None
        job = main._jobs["j-h"]
        assert job.status.value == "failed"
        assert job.error.startswith("agent invocation failed (reference "), job.error
        assert _events(posted) == ["invoke_failed"] and posted[0]["payload"]["return_code"] == -1

    def test_mcp(self, app_env, monkeypatch, posted):
        main = _with_executor(app_env, monkeypatch, _returner(self._make))
        r = TestClient(main.app, raise_server_exceptions=False).post("/mcp", json=MCP_BODY, headers=H)
        result = r.json()["result"]
        assert result["isError"] is True
        assert result["content"][0]["text"].startswith("agent invocation failed (reference "), result
        assert _events(posted) == ["invoke_start", "invoke_failed"]


@pytest.fixture
def digit_limit_640():
    import sys

    old = sys.get_int_max_str_digits()
    sys.set_int_max_str_digits(640)  # the lowest limit Python allows
    try:
        yield
    finally:
        sys.set_int_max_str_digits(old)


class TestHostDigitLimitIsHonoured:
    def test_marker_past_a_lowered_limit(self, digit_limit_640):
        from src.audit import json_safe

        assert json_safe(10**640) == f"<int too large for text: {(10**640).bit_length()} bits>"

    def test_kept_up_to_a_lowered_limit(self, digit_limit_640):
        from src.audit import json_safe

        assert json_safe(10**639) == 10**639

    def test_event_encodes_under_a_lowered_limit(self, digit_limit_640):
        from src.audit import build_audit_event

        body = build_audit_event(category="agent.dispatch", event="invoke_complete", agent_id="a",
                                 caller_id="c", job_id="j", trust_level="standard", extra={"n": 10**640})
        json.dumps(body, allow_nan=False)
