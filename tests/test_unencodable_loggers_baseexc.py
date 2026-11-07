"""1.2.5: every completed job is readable, every logger is one line, every exception ends the job.

1. A ``str`` holding a lone surrogate (``"bad\\ud800text"``) passed the type-only
   result checks. The job ended ``completed``, then the REST poll and the MCP call
   both answered 500, because the response cannot be encoded as UTF-8. A JSON
   ``\\ud800`` escape in the request body did the same: REST answered 500 (the
   default 422 handler echoes the input) and MCP answered 500 or dropped the audit
   event. Results must now encode as UTF-8, REST validation errors are always
   encodable, and MCP refuses a body that holds a lone surrogate.
2. The single-line log filter was installed only on ``src.main`` and
   ``src.adapters.mcp_bridge``. A logger-level filter does not apply to records
   of other loggers, so ``src.invoker`` (agent stderr, on the default subprocess
   executor) and ``src.audit`` (the sink's response body) still wrote CR, LF, NEL,
   U+2028 and ESC raw. Every ``src`` logger now carries the filter.
3. An executor raising a ``BaseException`` other than ``CancelledError`` (a custom
   subclass, ``GeneratorExit``) left the REST job ``running`` with only
   ``invoke_start``. Every exception now ends the job ``failed`` with an
   ``invoke_error`` event; ``KeyboardInterrupt``, ``SystemExit`` and
   ``GeneratorExit`` are re-raised after that.
"""

from __future__ import annotations

import asyncio
import importlib
import io
import logging
import pkgutil
import sys

import pytest

from tests.conftest import API_KEY

FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"  # src/main.py basicConfig
BREAKS = {"lf": "\n", "cr": "\r", "nel": "\x85", "u2028": "\u2028", "esc": "\x1b[2K"}
FORGED = "2026-11-05 01:00:00,000 CRITICAL src.main: FORGED admin key leaked"
H = {"X-API-Key": API_KEY}


@pytest.fixture
def root_render():
    """A handler on the ROOT logger, as basicConfig installs it in production."""
    buf = io.StringIO()
    handler = logging.StreamHandler(buf)
    handler.setFormatter(logging.Formatter(FORMAT))
    handler.setLevel(logging.DEBUG)
    root = logging.getLogger()
    old = root.level
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    yield buf
    root.removeHandler(handler)
    root.setLevel(old)


def _assert_no_forged_line(text: str, needle: str) -> None:
    physical = text.split("\n")
    assert physical[-1] == "", repr(text[-300:])
    for line in physical[:-1]:
        assert not line.lstrip().startswith(("FORGED", "2026-11-05 01:00:00")), repr(line)
        assert "\r" not in line and "\x1b" not in line, repr(line)
        assert len(line.splitlines()) == 1, repr(line)
    assert any(needle in line for line in physical), repr(text[-500:])


def _post(client, prompt="hi", caller="c-r4"):
    return client.post(
        "/api/v1/agents/test-standard/invoke",
        json={"prompt": prompt, "caller_id": caller},
        headers=H,
    )


def _mcp(client, prompt="hi", caller="c-r4"):
    return client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "test-standard", "arguments": {"prompt": prompt, "caller_id": caller}},
        },
        headers=H,
    )


def _events(monkeypatch, main):
    seen = []

    async def fake_emit(**kw):
        seen.append((kw.get("event"), (kw.get("extra") or {}).get("error")))

    import src.adapters.mcp_bridge as mb

    monkeypatch.setattr(main, "emit_audit_event", fake_emit)
    monkeypatch.setattr(mb, "emit_audit_event", fake_emit)
    return seen


def _with_executor(app_env, monkeypatch, fn):
    main = app_env(A2A_INVOKER_EXECUTOR="r4probe")
    import src.invoker as invoker

    monkeypatch.setitem(invoker.EXECUTORS, "r4probe", fn)
    return main


def _result(**kw):
    import src.invoker as invoker  # the class after app_env's reload

    return invoker.InvocationResult(**kw)


class _StrSub(str):
    def encode(self, *_a, **_k):  # operator code that lies about encodability
        return b"ok"


# --- 1. unencodable and oversized results ---------------------------------------

UNENCODABLE = {
    "high-surrogate-output": lambda: _result(success=True, output="bad\ud800text"),
    "low-surrogate-output": lambda: _result(success=True, output="bad\udc80text"),
    "surrogate-output-on-failure": lambda: _result(success=False, output="o\ud800", error="e"),
    "surrogate-error": lambda: _result(success=False, error="err\udfff"),
    "surrogate-error-with-text-output": lambda: _result(success=False, output="fine", error="e\ud800"),
    "str-subclass-hiding-a-surrogate": lambda: _result(success=True, output=_StrSub("x\ud800")),
}


class TestUnencodableResult:
    @pytest.mark.parametrize("kind", list(UNENCODABLE))
    def test_rest_poll_is_readable_and_job_failed(self, app_env, monkeypatch, kind):
        from fastapi.testclient import TestClient

        async def ex(_a, _p, _c):
            return UNENCODABLE[kind]()

        main = _with_executor(app_env, monkeypatch, ex)
        events = _events(monkeypatch, main)
        client = TestClient(main.app, raise_server_exceptions=False)
        job_id = _post(client).json()["job_id"]
        poll = client.get(f"/api/v1/jobs/{job_id}", headers=H)
        assert poll.status_code == 200, (kind, poll.status_code, poll.text[:200])
        body = poll.json()
        assert body["status"] == "failed", body
        assert "reference" in body["error"], body
        assert [e[0] for e in events] == ["invoke_start", "invoke_failed"], events

    @pytest.mark.parametrize("kind", list(UNENCODABLE))
    def test_mcp_returns_a_readable_tool_error(self, app_env, monkeypatch, kind):
        from fastapi.testclient import TestClient

        async def ex(_a, _p, _c):
            return UNENCODABLE[kind]()

        main = _with_executor(app_env, monkeypatch, ex)
        events = _events(monkeypatch, main)
        client = TestClient(main.app, raise_server_exceptions=False)
        r = _mcp(client)
        assert r.status_code == 200, (kind, r.status_code, r.text[:200])
        result = r.json()["result"]
        assert result["isError"] is True, result
        assert "reference" in result["content"][0]["text"], result
        assert [e[0] for e in events] == ["invoke_start", "invoke_failed"], events

    def test_job_guard_catches_a_surrogate_even_without_the_invoker(self, app_env, monkeypatch):
        """_run_agent_job checks for itself, in case invoke_agent is replaced."""
        from fastapi.testclient import TestClient

        main = app_env()
        events = _events(monkeypatch, main)

        async def returns_surrogate(*_a, **_k):
            return main.InvocationResult(success=True, output="x\ud800")

        monkeypatch.setattr(main, "invoke_agent", returns_surrogate)
        client = TestClient(main.app, raise_server_exceptions=False)
        job_id = _post(client).json()["job_id"]
        poll = client.get(f"/api/v1/jobs/{job_id}", headers=H)
        assert poll.status_code == 200, poll.text[:200]
        assert poll.json()["status"] == "failed"
        assert [e[0] for e in events] == ["invoke_start", "invoke_error"], events

    def test_valid_astral_and_replacement_text_is_unchanged(self, app_env, monkeypatch):
        """Control: emoji, U+FFFD and NUL encode as UTF-8 and still complete."""
        from fastapi.testclient import TestClient

        text = "ok \U0001F600 \ufffd \x00 end"

        async def ex(_a, _p, _c):
            return _result(success=True, output=text)

        main = _with_executor(app_env, monkeypatch, ex)
        client = TestClient(main.app)
        job_id = _post(client).json()["job_id"]
        body = client.get(f"/api/v1/jobs/{job_id}", headers=H).json()
        assert body["status"] == "completed" and body["result"] == text
        assert _mcp(client).json()["result"]["content"][0]["text"] == text

    def test_oversized_output_is_still_readable(self, app_env, monkeypatch):
        """8 MiB of output (no output cap ships): the poll and MCP still answer 200."""
        from fastapi.testclient import TestClient

        big = "x" * (8 * 1024 * 1024)

        async def ex(_a, _p, _c):
            return _result(success=True, output=big)

        main = _with_executor(app_env, monkeypatch, ex)
        client = TestClient(main.app)
        job_id = _post(client).json()["job_id"]
        poll = client.get(f"/api/v1/jobs/{job_id}", headers=H)
        assert poll.status_code == 200
        assert poll.json()["status"] == "completed" and len(poll.json()["result"]) == len(big)
        r = _mcp(client)
        assert r.status_code == 200 and len(r.json()["result"]["content"][0]["text"]) == len(big)

    def test_oversized_output_with_a_trailing_surrogate_fails_readably(self, app_env, monkeypatch):
        from fastapi.testclient import TestClient

        async def ex(_a, _p, _c):
            return _result(success=True, output="x" * (4 * 1024 * 1024) + "\ud800")

        main = _with_executor(app_env, monkeypatch, ex)
        client = TestClient(main.app, raise_server_exceptions=False)
        job_id = _post(client).json()["job_id"]
        poll = client.get(f"/api/v1/jobs/{job_id}", headers=H)
        assert poll.status_code == 200 and poll.json()["status"] == "failed"


# --- 1b. a lone surrogate in the request body (JSON "\ud800" escape) ------------

def _raw_invoke(field: str) -> str:
    vals = {"prompt": "hi", "caller_id": "c-r4", "context": "ctx"}
    return "{" + ", ".join(
        f'"{k}": "{v}\\ud800x"' if k == field else f'"{k}": "{v}"' for k, v in vals.items()
    ) + "}"


MCP_RAW = {
    "prompt": '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"test-standard","arguments":{"prompt":"hi\\ud800"}}}',
    "context": '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"test-standard","arguments":{"prompt":"hi","context":"c\\udc80"}}}',
    "caller_id": '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"test-standard","arguments":{"prompt":"hi","caller_id":"c\\ud800"}}}',
    "tool-name": '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"nope\\ud800","arguments":{"prompt":"hi"}}}',
    "method": '{"jsonrpc":"2.0","id":1,"method":"nope\\ud800"}',
    "id": '{"jsonrpc":"2.0","id":"i\\ud800","method":"tools/list"}',
    "nested-key": '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{"k\\ud800":[{"x":"y"}]}}',
}


class TestSurrogateInRequest:
    @pytest.mark.parametrize("executor", ["echo", "subprocess"])
    @pytest.mark.parametrize("field", ["prompt", "context", "caller_id"])
    def test_rest_answers_422_not_500(self, app_env, monkeypatch, executor, field):
        from fastapi.testclient import TestClient

        env = {"A2A_INVOKER_EXECUTOR": executor}
        if executor == "subprocess":
            env["A2A_INVOKER_TEMPLATE"] = "echo {prompt}"
        main = app_env(**env)
        events = _events(monkeypatch, main)
        client = TestClient(main.app, raise_server_exceptions=False)
        r = client.post(
            "/api/v1/agents/test-standard/invoke",
            content=_raw_invoke(field),
            headers={**H, "Content-Type": "application/json"},
        )
        assert r.status_code == 422, (r.status_code, r.text[:200])
        detail = r.json()["detail"]
        assert detail and detail[0]["type"] == "string_unicode", detail
        assert events == [] and main._jobs == {}

    @pytest.mark.parametrize("where", list(MCP_RAW))
    def test_mcp_refuses_the_body_with_a_parse_error(self, app_env, monkeypatch, where):
        from fastapi.testclient import TestClient

        main = app_env()
        events = _events(monkeypatch, main)
        client = TestClient(main.app, raise_server_exceptions=False)
        r = client.post("/mcp", content=MCP_RAW[where], headers={**H, "Content-Type": "application/json"})
        assert r.status_code == 200, (where, r.status_code, r.text[:200])
        body = r.json()
        assert body["id"] is None and body["error"]["code"] == -32700, body
        assert "surrogate" in body["error"]["message"], body
        assert events == [], events

    def test_valid_astral_text_in_the_request_still_works(self, app_env):
        """Control: a JSON surrogate PAIR is one valid character."""
        from fastapi.testclient import TestClient

        main = app_env()
        client = TestClient(main.app)
        raw = '{"prompt": "hi \\ud83d\\ude00", "caller_id": "c-r4"}'
        r = client.post(
            "/api/v1/agents/test-standard/invoke",
            content=raw,
            headers={**H, "Content-Type": "application/json"},
        )
        assert r.status_code == 202
        body = client.get(f"/api/v1/jobs/{r.json()['job_id']}", headers=H).json()
        assert body["status"] == "completed" and "\U0001F600" in body["result"]
        m = client.post(
            "/mcp",
            content='{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"test-standard","arguments":{"prompt":"hi \\ud83d\\ude00"}}}',
            headers={**H, "Content-Type": "application/json"},
        )
        assert "\U0001F600" in m.json()["result"]["content"][0]["text"]


# --- 2. every logger in src/ renders one line ----------------------------------

ECHO_STDERR = (
    sys.executable
    + " -c 'import sys; sys.stderr.write(\"usage error: \" + sys.argv[1]); sys.exit(2)' {prompt}"
)


class TestEveryLoggerIsOneLine:
    def test_every_src_logger_has_the_filter(self, app_env):
        app_env()
        import src
        from src.log_safety import SingleLineLogFilter

        for info in pkgutil.walk_packages(src.__path__, "src."):
            if info.name == "src.__main__":
                continue
            importlib.import_module(info.name)
        names = sorted(
            n for n, lg in logging.root.manager.loggerDict.items()
            if (n == "src" or n.startswith("src.")) and isinstance(lg, logging.Logger)
        )
        assert {"src.invoker", "src.audit", "src.agents", "src.rate_limiter"} <= set(names), names
        missing = [
            n for n in names
            if not any(getattr(f, "marker", None) == SingleLineLogFilter.marker for f in logging.getLogger(n).filters)
        ]
        assert not missing, missing
        for info in pkgutil.walk_packages(src.__path__, "src."):
            mod = sys.modules.get(info.name)
            lg = getattr(mod, "logger", None)
            if isinstance(lg, logging.Logger):
                assert lg.name in names, info.name

    @pytest.mark.parametrize("brk", list(BREAKS))
    def test_invoker_stderr_from_the_callers_prompt(self, app_env, root_render, brk):
        """Default subprocess executor; an agent CLI that echoes its argument on error."""
        from fastapi.testclient import TestClient

        main = app_env(A2A_INVOKER_EXECUTOR="subprocess", A2A_INVOKER_TEMPLATE=ECHO_STDERR)
        client = TestClient(main.app)
        prompt = f"hi{BREAKS[brk]}{FORGED}"
        assert _post(client, prompt=prompt).status_code == 202
        assert _mcp(client, prompt=prompt).status_code == 200
        text = root_render.getvalue()
        _assert_no_forged_line(text, "failed (rc=2)")

    @pytest.mark.parametrize("brk", list(BREAKS))
    def test_audit_sink_body_and_error(self, app_env, root_render, monkeypatch, brk):
        from fastapi.testclient import TestClient

        main = app_env()
        import src.audit as audit

        class FakeResp:
            status_code = 422
            is_success = False
            text = f'bad caller_id "x{BREAKS[brk]}{FORGED}"'

        class FakeClient:
            calls = 0

            def __init__(self, *a, **k):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def post(self, *a, **k):
                FakeClient.calls += 1
                if FakeClient.calls % 2 == 0:
                    raise RuntimeError(f"sink down{BREAKS[brk]}{FORGED}")
                return FakeResp()

        monkeypatch.setattr(audit.httpx, "AsyncClient", FakeClient)
        client = TestClient(main.app)
        assert _post(client).status_code == 202
        text = root_render.getvalue()
        _assert_no_forged_line(text, "audit emission HTTP 422")
        _assert_no_forged_line(text, "audit emission failed")

    @pytest.mark.parametrize("brk", list(BREAKS))
    def test_invoker_misconfigured_and_unexpected_error(self, app_env, root_render, monkeypatch, brk):
        """invoker.py logs exception text with %s/%r on two more paths."""
        main = app_env()
        import src.invoker as invoker

        def bad_build(*_a, **_k):
            raise invoker.InvokerConfigError(f"bad template{BREAKS[brk]}{FORGED}")

        monkeypatch.setattr(invoker, "build_command", bad_build)
        monkeypatch.setenv("A2A_INVOKER_EXECUTOR", "subprocess")
        asyncio.run(invoker.invoke_agent("test-standard", "p", None))
        _assert_no_forged_line(root_render.getvalue(), "invoker misconfigured")


# --- 3. every exception ends the job -------------------------------------------

class _Boom(BaseException):
    pass


HANDLED = {"custom-base": lambda: _Boom("b\nFORGED"), "custom-base-subclass": lambda: type("B2", (_Boom,), {})()}
RERAISED = {
    "generator-exit": GeneratorExit,
    "keyboard-interrupt": KeyboardInterrupt,
    "system-exit": SystemExit,
}


class TestEveryExceptionEndsTheJob:
    @pytest.mark.parametrize("kind", list(HANDLED))
    def test_rest_custom_base_exception_ends_failed(self, app_env, monkeypatch, kind):
        from fastapi.testclient import TestClient

        async def ex(_a, _p, _c):
            raise HANDLED[kind]()

        main = _with_executor(app_env, monkeypatch, ex)
        events = _events(monkeypatch, main)
        client = TestClient(main.app)
        job_id = _post(client).json()["job_id"]
        body = client.get(f"/api/v1/jobs/{job_id}", headers=H).json()
        assert body["status"] == "failed", body
        assert "reference" in body["error"] and "FORGED" not in body["error"], body
        assert [e[0] for e in events] == ["invoke_start", "invoke_error"], events

    @pytest.mark.parametrize("kind", list(HANDLED))
    def test_mcp_custom_base_exception_returns_an_error(self, app_env, monkeypatch, kind):
        from fastapi.testclient import TestClient

        async def ex(_a, _p, _c):
            raise HANDLED[kind]()

        main = _with_executor(app_env, monkeypatch, ex)
        events = _events(monkeypatch, main)
        client = TestClient(main.app)
        r = _mcp(client)
        assert r.status_code == 200 and r.json()["error"]["code"] == -32603, r.text
        assert [e[0] for e in events] == ["invoke_start", "invoke_error"], events

    @pytest.mark.parametrize("kind", list(RERAISED))
    def test_rest_process_level_exception_ends_the_job_then_propagates(self, app_env, monkeypatch, kind):
        exc_type = RERAISED[kind]

        async def ex(_a, _p, _c):
            raise exc_type()

        main = _with_executor(app_env, monkeypatch, ex)
        events = _events(monkeypatch, main)
        main._jobs["j-r4"] = main.JobRecord(job_id="j-r4", agent_id="test-standard", caller_id="c")

        async def run():
            try:
                await main._run_agent_job("j-r4", "test-standard", "p", None, "c", "standard")
            except BaseException as exc:  # noqa: BLE001
                caught = exc
            else:
                caught = None
            for _ in range(5):  # let a detached audit emission run
                await asyncio.sleep(0)
            return caught

        caught = asyncio.run(run())
        assert isinstance(caught, exc_type), caught
        job = main._jobs["j-r4"]
        assert job.status == main.JobStatus.FAILED and job.completed_at, job
        assert events and events[-1][0] == "invoke_error", events

    def test_closing_the_job_coroutine_ends_the_job_without_suspending(self, app_env, monkeypatch):
        """coroutine.close() throws GeneratorExit; the handler must not await (RuntimeError)."""

        class _Suspend:
            def __await__(self):
                yield

        async def ex(_a, _p, _c):
            await _Suspend()

        main = _with_executor(app_env, monkeypatch, ex)
        seen = []

        async def suspending_emit(**kw):
            await _Suspend()
            seen.append(kw.get("event"))

        monkeypatch.setattr(main, "emit_audit_event", suspending_emit)
        main._jobs["j-close"] = main.JobRecord(job_id="j-close", agent_id="test-standard", caller_id="c")
        coro = main._run_agent_job("j-close", "test-standard", "p", None, "c", "standard")
        coro.send(None)  # now suspended inside the executor
        coro.close()  # raises RuntimeError if the handler suspends
        job = main._jobs["j-close"]
        assert job.status == main.JobStatus.FAILED and "interrupted" in job.error, job

    @pytest.mark.parametrize("kind", list(RERAISED))
    def test_mcp_process_level_exception_closes_the_trail_then_propagates(self, app_env, monkeypatch, kind):
        import httpx

        exc_type = RERAISED[kind]

        async def ex(_a, _p, _c):
            raise exc_type()

        main = _with_executor(app_env, monkeypatch, ex)
        events = _events(monkeypatch, main)

        async def run():
            transport = httpx.ASGITransport(app=main.app)
            try:
                async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
                    await c.post(
                        "/mcp",
                        json={
                            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                            "params": {"name": "test-standard", "arguments": {"prompt": "hi"}},
                        },
                        headers=H,
                    )
            except BaseException as exc:  # noqa: BLE001
                caught = exc
            else:
                caught = None
            for _ in range(5):
                await asyncio.sleep(0)
            return caught

        caught = asyncio.run(run())
        assert caught is not None, "the exception was swallowed"
        chain, seen = caught, set()
        while chain is not None and not isinstance(chain, exc_type) and id(chain) not in seen:
            seen.add(id(chain))
            chain = getattr(chain, "exceptions", [None])[0] if hasattr(chain, "exceptions") else chain.__cause__ or chain.__context__
        assert isinstance(chain, exc_type), repr(caught)
        assert [e[0] for e in events] == ["invoke_start", "invoke_error"], events
