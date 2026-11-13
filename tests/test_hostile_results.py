"""1.2.9: an executor result whose fields misbehave still ends the work, and every
audit event can be encoded.

1. The REST and MCP handlers read ``result.success`` and ``result.return_code``
   again after the guarded ``try``. A result is operator code: an
   ``InvocationResult`` subclass can make a field a property that answers
   ``True`` once and then raises. Such a result left the REST job ``running``
   with no closing event (MCP: HTTP 500); a ``return_code`` property that raised
   ended the job ``completed`` with no closing event. ``invoker.checked_result``
   now reads each field exactly once, inside the ``try``, and the handlers use
   only its plain copy.
2. Nothing checked ``return_code``. NaN or an object there made httpx refuse
   the closing event (``allow_nan=False``), so it was never sent. A
   ``return_code`` that is not an int (or None) is now a wrongly typed result,
   and ``audit.build_audit_event`` makes every event strict JSON in UTF-8.
3. A ``KeyboardInterrupt`` or ``SystemExit`` subclass is re-raised like the
   class itself; a ``BaseExceptionGroup`` that holds one is not (its own type
   decides).
4. An ``invoke_error`` text is cut to ``audit.MAX_EVENT_ERROR_CHARS``.
"""

from __future__ import annotations

import asyncio
import json
import re

import httpx
import pytest
from fastapi.testclient import TestClient

from tests.test_hostile_exception_attributes import _run_job
from tests.test_unnameable_exceptions import MCP_BODY, H, _events, _raiser, _with_executor


def _strict(value) -> bool:
    try:
        json.dumps(value, allow_nan=False, ensure_ascii=False).encode("utf-8")
    except (ValueError, TypeError, UnicodeEncodeError):
        return False
    return True


def _ir():
    import src.invoker as invoker  # app_env reloads the module: take its class at call time

    return invoker.InvocationResult


def _with_fields(**overrides):
    """A result of an InvocationResult subclass whose fields are the given properties."""

    def make():
        cls = type("HostileResult", (_ir(),), {k: property(v, lambda self, _v: None) for k, v in overrides.items()})
        return cls(success=True, output="ok")

    return make


def _then_raises(first, reads_ok=1):
    count = {"n": 0}

    def get(_self):
        count["n"] += 1
        if count["n"] > reads_ok:
            raise ValueError("second read")
        return first

    return get


def _raises(_self):
    raise ValueError("read")


# kind -> (factory, REST status, closing event, MCP answers -32603)
RESULTS = {
    "success-true-then-raises": (lambda: _with_fields(success=_then_raises(True))(), "completed", "invoke_complete", False),
    "success-false-then-raises": (lambda: _with_fields(success=_then_raises(False))(), "failed", "invoke_failed", False),
    "output-then-raises": (lambda: _with_fields(output=_then_raises("ok"))(), "completed", "invoke_complete", False),
    "return-code-raises": (lambda: _with_fields(return_code=_raises)(), "failed", "invoke_error", True),
    "success-raises": (lambda: _with_fields(success=_raises)(), "failed", "invoke_error", True),
    "return-code-nan": (lambda: _ir()(success=True, output="ok", return_code=float("nan")), "failed", "invoke_failed", False),
    "return-code-inf": (lambda: _ir()(success=True, output="ok", return_code=float("inf")), "failed", "invoke_failed", False),
    "return-code-object": (lambda: _ir()(success=True, output="ok", return_code=object()), "failed", "invoke_failed", False),
    "return-code-bool": (lambda: _ir()(success=True, output="ok", return_code=True), "failed", "invoke_failed", False),
    "return-code-text": (lambda: _ir()(success=True, output="ok", return_code="a\ud800"), "failed", "invoke_failed", False),
}


def _returner(make):
    async def ex(_agent_id, _full_prompt, _context):
        return make()

    return ex


def _events_with_extra(monkeypatch, main):
    seen = []

    async def fake_emit(**kw):
        seen.append((kw.get("event"), kw.get("extra")))

    import src.adapters.mcp_bridge as mb

    monkeypatch.setattr(main, "emit_audit_event", fake_emit)
    monkeypatch.setattr(mb, "emit_audit_event", fake_emit)
    return seen


class TestRestJob:
    @pytest.mark.parametrize("kind", list(RESULTS))
    def test_terminal_state_with_an_encodable_closing_event(self, app_env, monkeypatch, kind):
        make, status, event, _ = RESULTS[kind]
        main = _with_executor(app_env, monkeypatch, _returner(make))
        seen = _events_with_extra(monkeypatch, main)
        assert _run_job(main) is None
        job = main._jobs["j-h"]
        assert job.status.value == status and job.completed_at, (job.status, job.error)
        assert [e[0] for e in seen] == [event], [e[0] for e in seen]
        assert _strict(seen[0][1]), seen[0][1]

    def test_the_job_is_readable(self, app_env, monkeypatch):
        main = _with_executor(app_env, monkeypatch, _returner(RESULTS["success-true-then-raises"][0]))
        _events(monkeypatch, main)
        client = TestClient(main.app, raise_server_exceptions=False)
        r = client.post("/api/v1/agents/test-standard/invoke", json={"prompt": "hi", "caller_id": "c"}, headers=H)
        g = client.get(f"/api/v1/jobs/{r.json()['job_id']}", headers=H)
        assert g.status_code == 200 and g.json()["status"] == "completed" and g.json()["result"] == "ok", g.text


class TestMcp:
    @pytest.mark.parametrize("kind", list(RESULTS))
    def test_answers_with_an_encodable_closing_event(self, app_env, monkeypatch, kind):
        make, _status, event, internal_error = RESULTS[kind]
        main = _with_executor(app_env, monkeypatch, _returner(make))
        seen = _events_with_extra(monkeypatch, main)
        client = TestClient(main.app, raise_server_exceptions=False)
        r = client.post("/mcp", json=MCP_BODY, headers=H)
        assert r.status_code == 200, r.status_code
        body = r.json()
        if internal_error:
            assert body["error"]["code"] == -32603, body
        else:
            assert body["result"]["isError"] is (event != "invoke_complete"), body
        assert [e[0] for e in seen] == ["invoke_start", event], [e[0] for e in seen]
        assert _strict(seen[1][1]), seen[1][1]


class TestCheckedResult:
    def test_each_field_is_read_exactly_once(self):
        import src.invoker as invoker

        reads = {"success": 0, "output": 0, "error": 0, "return_code": 0}

        def counted(field, value):
            def get(_self):
                reads[field] += 1
                return value

            return property(get, lambda self, _v: None)

        cls = type("Counted", (invoker.InvocationResult,), {
            "success": counted("success", True), "output": counted("output", "o"),
            "error": counted("error", None), "return_code": counted("return_code", 0),
        })
        copy = invoker.checked_result(cls(success=True))
        assert reads == {"success": 1, "output": 1, "error": 1, "return_code": 1}, reads
        assert type(copy) is invoker.InvocationResult
        assert (copy.success, copy.output, copy.error, copy.return_code) == (True, "o", None, 0)

    def test_a_str_subclass_becomes_plain_text(self):
        import src.invoker as invoker

        class S(str):
            pass

        copy = invoker.checked_result(invoker.InvocationResult(success=True, output=S("x"), error=S("y")))
        assert type(copy.output) is str and type(copy.error) is str

    @pytest.mark.parametrize("value", [None, 0, -1, 2**63 - 1, -(2**63)])
    def test_int_or_none_return_code_is_kept(self, value):
        import src.invoker as invoker

        assert invoker.checked_result(invoker.InvocationResult(success=True, return_code=value)).return_code == value

    @pytest.mark.parametrize("value", [True, 1.0, float("nan"), "0", object(), 2**63, 2**70])
    def test_other_return_code_is_refused(self, value):
        import src.invoker as invoker

        with pytest.raises(invoker.BadResult, match="wrongly typed return_code"):
            invoker.checked_result(invoker.InvocationResult(success=True, return_code=value))


class TestAuditEventsEncode:
    @pytest.mark.parametrize(
        "extra",
        [
            {"return_code": float("nan")},
            {"return_code": float("-inf"), "x": [float("inf"), (1, 2)]},
            {"error": "a\ud800b"},
            {"thing": object(), "nested": {"k": {"k": {"k": float("nan")}}}},
            {"deep": __import__("functools").reduce(lambda a, _: [a], range(100), [])},
        ],
        ids=["nan", "inf-and-tuple", "surrogate", "object-and-nested", "deep"],
    )
    def test_build_audit_event_is_strict_json(self, extra):
        from src.audit import build_audit_event

        body = build_audit_event(
            category="agent.dispatch", event="invoke_failed", agent_id="a\ud800",
            caller_id="c", job_id="j", trust_level="standard", extra=extra,
        )
        assert _strict(body), body

    def test_values_that_encode_are_unchanged(self):
        from src.audit import json_safe

        value = {"a": 1, "b": 1.5, "c": None, "d": True, "e": "text", "f": [1, "x"]}
        assert json_safe(value) == value
        assert json_safe(float("nan")) == "nan" and json_safe(float("-inf")) == "-inf"

    def test_a_nan_return_code_event_reaches_the_sink(self, monkeypatch):
        from src import audit

        seen = []

        def handler(request):
            seen.append(json.loads(request.content))
            return httpx.Response(202)

        real = httpx.AsyncClient

        def client(*args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(handler)
            return real(*args, **kwargs)

        monkeypatch.setattr(audit.httpx, "AsyncClient", client)
        asyncio.run(audit.emit_audit_event(
            category="agent.dispatch", event="invoke_complete", agent_id="a", caller_id="c",
            job_id="j", trust_level="standard",
            extra={"channel": "rest", "success": True, "return_code": float("nan")},
        ))
        assert len(seen) == 1 and seen[0]["payload"]["return_code"] == "nan"

    def test_error_text_is_capped(self):
        from src.audit import MAX_EVENT_ERROR_CHARS, build_audit_event

        body = build_audit_event(
            category="agent.dispatch", event="invoke_error", agent_id="a", caller_id="c",
            job_id="j", trust_level="standard", extra={"error": "x" * 30_000},
        )
        error = body["payload"]["error"]
        assert error.startswith("x" * MAX_EVENT_ERROR_CHARS)
        assert error.endswith("… (cut; 30000 characters in all)") and len(error) < MAX_EVENT_ERROR_CHARS + 50

    def test_rest_invoke_error_for_a_huge_exception_is_capped(self, app_env, monkeypatch):
        from src.audit import MAX_EVENT_ERROR_CHARS

        main = _with_executor(app_env, monkeypatch, _raiser(lambda: RuntimeError("x" * 100_000)))
        sent = []

        async def capture(**kw):
            from src.audit import build_audit_event

            sent.append(build_audit_event(**kw))

        monkeypatch.setattr(main, "emit_audit_event", capture)
        assert _run_job(main) is None
        assert len(sent[0]["payload"]["error"]) < MAX_EVENT_ERROR_CHARS + 50


class _KISub(KeyboardInterrupt):
    pass


class _SESub(SystemExit):
    pass


SUBCLASSES = {"keyboard-interrupt-subclass": _KISub, "system-exit-subclass": _SESub}


class TestInterruptSubclassesAndGroups:
    def test_is_interrupt_accepts_subclasses(self):
        from src.text_safety import is_interrupt

        assert is_interrupt(_KISub()) and is_interrupt(_SESub())
        assert not is_interrupt(BaseExceptionGroup("g", [KeyboardInterrupt()]))

    @pytest.mark.parametrize("kind", list(SUBCLASSES))
    def test_rest_reraises_a_subclass(self, app_env, monkeypatch, kind):
        main = _with_executor(app_env, monkeypatch, _raiser(SUBCLASSES[kind]))
        seen = _events(monkeypatch, main)
        caught = []

        async def run():
            try:
                await main._run_agent_job("j-s", "test-standard", "p", None, "c", "standard")
            except BaseException as exc:  # noqa: BLE001
                caught.append(type(exc))

        main._jobs["j-s"] = main.JobRecord(job_id="j-s", agent_id="test-standard", caller_id="c")
        asyncio.run(run())
        assert caught == [SUBCLASSES[kind]], caught
        assert main._jobs["j-s"].status.value == "failed"
        assert [e[0] for e in seen] == ["invoke_error"], seen

    @pytest.mark.parametrize("kind", list(SUBCLASSES))
    def test_mcp_reraises_a_subclass(self, app_env, monkeypatch, kind):
        main = _with_executor(app_env, monkeypatch, _raiser(SUBCLASSES[kind]))
        seen = _events(monkeypatch, main)

        async def run():
            transport = httpx.ASGITransport(app=main.app)
            try:
                async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
                    await c.post("/mcp", json=MCP_BODY, headers=H)
            except BaseException as exc:  # noqa: BLE001
                inner = getattr(exc, "exceptions", None) or (exc,)
                return [type(e) for e in inner]
            return []

        assert SUBCLASSES[kind] in asyncio.run(run())
        assert [e[0] for e in seen] == ["invoke_start", "invoke_error"], seen

    def test_a_group_holding_an_interrupt_is_not_reraised(self, app_env, monkeypatch):
        main = _with_executor(app_env, monkeypatch, _raiser(lambda: BaseExceptionGroup("g", [KeyboardInterrupt()])))
        seen = _events(monkeypatch, main)
        assert _run_job(main) is None
        assert main._jobs["j-h"].status.value == "failed"
        assert seen == [("invoke_error", "interrupted: BaseExceptionGroup")], seen
        client = TestClient(main.app, raise_server_exceptions=False)
        assert client.post("/mcp", json=MCP_BODY, headers=H).json()["error"]["code"] == -32603


class TestEachLayerCopies:
    """The invoker returns a plain copy, and each handler copies again what invoke_agent returned."""

    def test_invoke_agent_returns_a_plain_copy(self, app_env, monkeypatch):
        main = _with_executor(app_env, monkeypatch, _returner(RESULTS["success-true-then-raises"][0]))
        import src.invoker as invoker

        out = asyncio.run(invoker.invoke_agent("test-standard", "p"))
        assert type(out) is invoker.InvocationResult and out.success is True and out.success is True
        assert main is not None

    def _hostile_invoke_agent(self, monkeypatch, main):
        make = RESULTS["success-true-then-raises"][0]

        async def fake(*_args, **_kwargs):
            return make()

        import src.adapters.mcp_bridge as mb

        monkeypatch.setattr(main, "invoke_agent", fake)
        monkeypatch.setattr(mb, "invoke_agent", fake)

    def test_rest_copies_what_invoke_agent_returned(self, app_env, monkeypatch):
        main = app_env()
        self._hostile_invoke_agent(monkeypatch, main)
        seen = _events_with_extra(monkeypatch, main)
        assert _run_job(main) is None
        assert main._jobs["j-h"].status.value == "completed"
        assert [e[0] for e in seen] == ["invoke_complete"], seen

    def test_mcp_copies_what_invoke_agent_returned(self, app_env, monkeypatch):
        main = app_env()
        self._hostile_invoke_agent(monkeypatch, main)
        seen = _events_with_extra(monkeypatch, main)
        r = TestClient(main.app, raise_server_exceptions=False).post("/mcp", json=MCP_BODY, headers=H)
        assert r.status_code == 200 and r.json()["result"]["isError"] is False, r.text[:200]
        assert [e[0] for e in seen] == ["invoke_start", "invoke_complete"], seen


def test_a_raising_field_read_is_described_in_the_event(app_env, monkeypatch):
    """The field's own error reaches invoke_error, not one raised while handling it."""
    main = _with_executor(app_env, monkeypatch, _returner(RESULTS["return-code-raises"][0]))
    seen = _events(monkeypatch, main)
    assert _run_job(main) is None
    assert seen == [("invoke_error", "read")], seen


def test_an_object_that_only_claims_to_be_a_result_is_refused(app_env, monkeypatch):
    """Decided by the real type: a __class__ that names InvocationResult is not enough."""

    def make():
        cls = _ir()

        class Claims:
            success = True
            output = "ok"
            error = None
            return_code = 0

            @property
            def __class__(self):
                return cls

        return Claims()

    main = _with_executor(app_env, monkeypatch, _returner(make))
    seen = _events(monkeypatch, main)
    assert _run_job(main) is None
    assert main._jobs["j-h"].status.value == "failed"
    assert [e[0] for e in seen] == ["invoke_failed"], seen


# The reference is uuid4().hex: 32 lowercase hex digits.
GENERIC = re.compile(r"agent invocation failed \(reference [0-9a-f]{32}\); the detail is in the gateway log")


class _PlainIntSub(int):
    pass


class _ReprRaisesInt(int):
    def __repr__(self):
        raise ValueError("repr")


class _EqRaisesInt(int):
    def __eq__(self, other):
        raise ValueError("eq")

    __hash__ = int.__hash__


def _int_enum_member():
    import enum

    class Code(enum.IntEnum):
        OK = 0

    return Code.OK


INT_SUBCLASSES = {
    "plain-subclass": lambda: _PlainIntSub(0),
    "int-enum": _int_enum_member,
    "repr-raises": lambda: _ReprRaisesInt(0),
    "eq-raises": lambda: _EqRaisesInt(0),
}


class TestIntSubclassReturnCodeIsRefused:
    """HOW-TO-USE: a return_code that is an int subclass is a wrongly typed result."""

    @pytest.mark.parametrize("kind", list(INT_SUBCLASSES))
    def test_rest(self, app_env, monkeypatch, kind):
        code = INT_SUBCLASSES[kind]
        main = _with_executor(app_env, monkeypatch, _returner(lambda: _ir()(success=True, output="ok", return_code=code())))
        seen = _events_with_extra(monkeypatch, main)
        assert _run_job(main) is None
        job = main._jobs["j-h"]
        assert job.status.value == "failed" and GENERIC.fullmatch(job.error), job.error
        assert [e[0] for e in seen] == ["invoke_failed"] and seen[0][1]["return_code"] == -1

    @pytest.mark.parametrize("kind", list(INT_SUBCLASSES))
    def test_mcp(self, app_env, monkeypatch, kind):
        code = INT_SUBCLASSES[kind]
        main = _with_executor(app_env, monkeypatch, _returner(lambda: _ir()(success=True, output="ok", return_code=code())))
        seen = _events_with_extra(monkeypatch, main)
        client = TestClient(main.app, raise_server_exceptions=False)
        result = client.post("/mcp", json=MCP_BODY, headers=H).json()["result"]
        assert result["isError"] is True and GENERIC.fullmatch(result["content"][0]["text"]), result
        assert [e[0] for e in seen] == ["invoke_start", "invoke_failed"]


# (output, error) -> MCP text, as HOW-TO-USE documents it
MCP_TEXT = {
    "output-and-error": ("partial", "bad", "bad\n\npartial"),
    "empty-output-and-error": ("", "bad", "bad"),
    "neither": (None, None, "(no output)"),
}


class TestMcpFailureText:
    @pytest.mark.parametrize("kind", list(MCP_TEXT))
    def test_text_is_output_then_error_then_placeholder(self, app_env, monkeypatch, kind):
        output, error, text = MCP_TEXT[kind]
        main = _with_executor(
            app_env, monkeypatch,
            _returner(lambda: _ir()(success=False, output=output, error=error, return_code=2)),
        )
        _events_with_extra(monkeypatch, main)
        client = TestClient(main.app, raise_server_exceptions=False)
        result = client.post("/mcp", json=MCP_BODY, headers=H).json()["result"]
        assert result == {"content": [{"type": "text", "text": text}], "isError": True}, result


class TestGenericErrorText:
    """The full generic text, on both channels, for a wrongly typed result."""

    def test_rest_job_error(self, app_env, monkeypatch):
        main = _with_executor(app_env, monkeypatch, _returner(RESULTS["return-code-nan"][0]))
        _events_with_extra(monkeypatch, main)
        assert _run_job(main) is None
        assert GENERIC.fullmatch(main._jobs["j-h"].error), main._jobs["j-h"].error

    def test_mcp_text(self, app_env, monkeypatch):
        main = _with_executor(app_env, monkeypatch, _returner(RESULTS["return-code-nan"][0]))
        _events_with_extra(monkeypatch, main)
        client = TestClient(main.app, raise_server_exceptions=False)
        result = client.post("/mcp", json=MCP_BODY, headers=H).json()["result"]
        assert GENERIC.fullmatch(result["content"][0]["text"]), result
