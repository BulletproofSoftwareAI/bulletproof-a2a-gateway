"""1.2.4: rendered log records are one line; every job reaches a terminal state.

1. ``logger.exception`` in the REST job path appends a traceback whose last line
   repeats ``str(exc)`` unescaped, so a newline in the exception text started a
   forged line in the rendered log. The MCP warning escaped only CR and LF, so a
   custom ``__repr__`` could still emit NEL, U+2028, VT, FF or an ANSI escape. Both
   loggers now render every record, traceback included, as one physical line with
   every control and line-separator character escaped.
2. An executor result whose ``output`` or ``error`` is not text completed the job,
   but polling it answered 500 (``JobResponse`` rejects a dict). It now ends
   ``failed`` with a closing audit event, on REST and MCP.
3. An executor that raises ``asyncio.CancelledError`` (a ``BaseException``) left the
   REST job ``running`` with only ``invoke_start``. It now ends ``failed`` with a
   closing ``invoke_error`` event, on REST and MCP.
"""

from __future__ import annotations

import asyncio
import io
import logging

import pytest

from tests.conftest import API_KEY

FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"  # src/main.py basicConfig
# CR, LF, ANSI escape and the other characters str.splitlines() treats as line breaks.
BREAKS = ["\n", "\r", "\r\n", "\x1b[31m", "\u2028", "\u2029", "\x85", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e"]
BREAK_IDS = ["lf", "cr", "crlf", "ansi", "u2028", "u2029", "nel", "vt", "ff", "fs", "gs", "rs"]
ALL_AT_ONCE = "first\nFORGED-LF entry\rFORGED-CR entry\x1b[2KFORGED-ANSI\u2028FORGED-LS entry"


@pytest.fixture
def rendered():
    """Attach a real formatter to a logger and return its rendered text."""
    attached = []

    def _attach(name: str):
        buf = io.StringIO()
        handler = logging.StreamHandler(buf)
        handler.setFormatter(logging.Formatter(FORMAT))
        handler.setLevel(logging.INFO)
        logger = logging.getLogger(name)
        logger.addHandler(handler)
        old_level = logger.level
        logger.setLevel(logging.INFO)
        attached.append((logger, handler, old_level))
        return buf

    yield _attach
    for logger, handler, old_level in attached:
        logger.removeHandler(handler)
        logger.setLevel(old_level)


def _assert_one_line_per_record(text: str, needle: str) -> str:
    """Return the single rendered line holding ``needle``; fail on any forged line."""
    physical = text.split("\n")
    assert physical[-1] == "", repr(text)  # each record ends with exactly one LF
    physical = physical[:-1]
    for line in physical:
        assert not line.lstrip().startswith("FORGED"), repr(text)
        assert "\r" not in line and "\x1b" not in line, repr(line)
        assert len(line.splitlines()) == 1, repr(line)  # no NEL/U+2028/VT/FF/FS...
    hits = [line for line in physical if needle in line]
    assert len(hits) == 1, repr(text)
    return hits[0]


def _wire_raises(app_env, monkeypatch, exc: BaseException):
    main = app_env(A2A_INVOKER_EXECUTOR="raises")
    import src.invoker as invoker

    async def raises(_agent_id, _prompt, _context):
        raise exc

    monkeypatch.setitem(invoker.EXECUTORS, "raises", raises)
    return main


def _post_job(client):
    r = client.post(
        "/api/v1/agents/test-standard/invoke",
        json={"prompt": "hi", "caller_id": "c-r3"},
        headers={"X-API-Key": API_KEY},
    )
    assert r.status_code == 202, r.text
    return r.json()["job_id"]


def _poll(client, job_id):
    return client.get(f"/api/v1/jobs/{job_id}", headers={"X-API-Key": API_KEY})


def _mcp_call(client):
    return client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "test-standard", "arguments": {"prompt": "hi", "caller_id": "c-r3"}},
        },
        headers={"X-API-Key": API_KEY},
    )


class TestRestTracebackIsOneLine:
    @pytest.mark.parametrize("brk", BREAKS, ids=BREAK_IDS)
    def test_each_break_is_escaped_in_message_and_traceback(self, app_env, monkeypatch, rendered, brk):
        from fastapi.testclient import TestClient

        main = _wire_raises(app_env, monkeypatch, RuntimeError(f"first{brk}FORGED entry"))
        buf = rendered("src.main")
        _post_job(TestClient(main.app))
        line = _assert_one_line_per_record(buf.getvalue(), "failed with an unhandled error")
        assert "Traceback (most recent call last):" in line
        assert "RuntimeError: first" in line

    def test_all_breaks_at_once(self, app_env, monkeypatch, rendered):
        from fastapi.testclient import TestClient

        main = _wire_raises(app_env, monkeypatch, RuntimeError(ALL_AT_ONCE))
        buf = rendered("src.main")
        client = TestClient(main.app)
        job_id = _post_job(client)
        text = buf.getvalue()
        line = _assert_one_line_per_record(text, "failed with an unhandled error")
        # Exactly two records from src.main: "created" and "failed", each one line.
        assert text.count("\n") == 2, repr(text)
        assert "Traceback (most recent call last):\\n" in line
        assert "FORGED-LF entry\\rFORGED-CR entry\\x1b[2KFORGED-ANSI\\u2028FORGED-LS entry" in line
        assert _poll(client, job_id).json()["status"] == "failed"

    def test_chained_cause_is_escaped_too(self, app_env, monkeypatch, rendered):
        from fastapi.testclient import TestClient

        try:
            raise ValueError("cause\nFORGED-CAUSE entry")
        except ValueError as cause:
            outer = RuntimeError("outer\nFORGED-OUTER entry")
            outer.__cause__ = cause
        main = _wire_raises(app_env, monkeypatch, outer)
        buf = rendered("src.main")
        _post_job(TestClient(main.app))
        line = _assert_one_line_per_record(buf.getvalue(), "failed with an unhandled error")
        assert "FORGED-CAUSE" in line and "FORGED-OUTER" in line

    def test_ordinary_records_are_unchanged(self, app_env, rendered):
        from fastapi.testclient import TestClient

        main = app_env()
        buf = rendered("src.main")
        job_id = _post_job(TestClient(main.app))
        line = _assert_one_line_per_record(buf.getvalue(), "created for agent")
        assert line.endswith(f"Job {job_id} created for agent test-standard by caller c-r3")


class _ReprWith(RuntimeError):
    def __init__(self, brk: str) -> None:
        super().__init__("x")
        self.brk = brk

    def __repr__(self) -> str:  # operator code that does not escape
        return f"ReprWith({self.brk}FORGED-REPR entry)"


class TestMcpLogIsOneLine:
    @pytest.mark.parametrize("brk", BREAKS, ids=BREAK_IDS)
    def test_custom_repr_breaks_are_escaped(self, app_env, monkeypatch, rendered, brk):
        from fastapi.testclient import TestClient

        main = _wire_raises(app_env, monkeypatch, _ReprWith(brk))
        buf = rendered("src.adapters.mcp_bridge")
        r = _mcp_call(TestClient(main.app))
        assert r.json()["error"]["code"] == -32603
        _assert_one_line_per_record(buf.getvalue(), "agent invocation failed for job")

    def test_plain_message_with_all_breaks(self, app_env, monkeypatch, rendered):
        from fastapi.testclient import TestClient

        main = _wire_raises(app_env, monkeypatch, RuntimeError(ALL_AT_ONCE))
        buf = rendered("src.adapters.mcp_bridge")
        _mcp_call(TestClient(main.app))
        _assert_one_line_per_record(buf.getvalue(), "agent invocation failed for job")


def _wire_returns(app_env, monkeypatch, returned):
    main = app_env(A2A_INVOKER_EXECUTOR="odd")
    import src.adapters.mcp_bridge as bridge
    import src.invoker as invoker

    events = []

    async def capture(**kwargs):
        events.append(kwargs)

    async def odd(_agent_id, _prompt, _context):
        # Built from the reloaded module: app_env re-imports src.invoker, so a
        # class imported before it would fail isinstance() for the wrong reason.
        return invoker.InvocationResult(**returned)

    monkeypatch.setitem(invoker.EXECUTORS, "odd", odd)
    monkeypatch.setattr(main, "emit_audit_event", capture)
    monkeypatch.setattr(bridge, "emit_audit_event", capture)
    return main, events


NON_TEXT_RESULTS = {
    "dict-output": {"success": True, "output": {"k": 1}},
    "list-output": {"success": True, "output": ["a"]},
    "bytes-output": {"success": True, "output": b"x"},
    "int-output": {"success": True, "output": 7},
    "failed-dict-error": {"success": False, "error": {"e": 1}},
    "failed-dict-output": {"success": False, "output": {"k": 1}, "error": "boom"},
}


NON_TEXT = list(NON_TEXT_RESULTS)


class TestNonTextResult:
    @pytest.mark.parametrize("kind", NON_TEXT)
    def test_rest_poll_is_200_and_job_failed(self, app_env, monkeypatch, kind):
        from fastapi.testclient import TestClient

        from src.audit import build_audit_event

        main, events = _wire_returns(app_env, monkeypatch, NON_TEXT_RESULTS[kind])
        client = TestClient(main.app, raise_server_exceptions=False)
        job_id = _post_job(client)
        r = _poll(client, job_id)
        assert r.status_code == 200, (kind, r.status_code, r.text[:300])
        job = r.json()
        assert job["status"] == "failed", job
        assert job["completed_at"]
        assert "reference" in job["error"]
        assert job["result"] is None
        assert [e["event"] for e in events] == ["invoke_start", "invoke_failed"], events
        assert events[-1]["job_id"] == job_id
        assert build_audit_event(**events[-1])["type"] == "agent_failed"

    @pytest.mark.parametrize("kind", NON_TEXT)
    def test_mcp_returns_a_text_tool_error(self, app_env, monkeypatch, kind):
        from fastapi.testclient import TestClient

        main, events = _wire_returns(app_env, monkeypatch, NON_TEXT_RESULTS[kind])
        r = _mcp_call(TestClient(main.app, raise_server_exceptions=False))
        assert r.status_code == 200, r.text
        result = r.json()["result"]
        assert result["isError"] is True
        assert isinstance(result["content"][0]["text"], str)
        assert "reference" in result["content"][0]["text"]
        assert [e["event"] for e in events] == ["invoke_start", "invoke_failed"]

    def test_text_results_are_unchanged(self, app_env, monkeypatch):
        from fastapi.testclient import TestClient

        main, events = _wire_returns(
            app_env, monkeypatch, {"success": True, "output": "ok", "return_code": 0}
        )
        client = TestClient(main.app)
        job = _poll(client, _post_job(client)).json()
        assert (job["status"], job["result"], job["error"]) == ("completed", "ok", None)
        assert [e["event"] for e in events] == ["invoke_start", "invoke_complete"]

    def test_job_guard_catches_non_text_even_without_the_invoker(self, app_env, monkeypatch):
        """src/main.py's own check, independent of invoke_agent's normalisation."""
        from fastapi.testclient import TestClient

        main = app_env()
        events = []

        async def capture(**kwargs):
            events.append(kwargs)

        async def returns_dict(*_args, **_kwargs):
            # main.InvocationResult: the class main checks against after app_env's reload.
            return main.InvocationResult(success=True, output={"k": 1})

        monkeypatch.setattr(main, "emit_audit_event", capture)
        monkeypatch.setattr(main, "invoke_agent", returns_dict)
        client = TestClient(main.app, raise_server_exceptions=False)
        r = _poll(client, _post_job(client))
        assert r.status_code == 200, r.text[:300]
        assert r.json()["status"] == "failed"
        assert [e["event"] for e in events] == ["invoke_start", "invoke_error"]


class TestCancelledExecutor:
    @staticmethod
    def _wire(app_env, monkeypatch):
        main = _wire_raises(app_env, monkeypatch, asyncio.CancelledError("executor gave up"))
        import src.adapters.mcp_bridge as bridge

        events = []

        async def capture(**kwargs):
            events.append(kwargs)

        monkeypatch.setattr(main, "emit_audit_event", capture)
        monkeypatch.setattr(bridge, "emit_audit_event", capture)
        return main, events

    def test_rest_job_ends_failed_with_a_closing_event(self, app_env, monkeypatch):
        from fastapi.testclient import TestClient

        from src.audit import build_audit_event

        main, events = self._wire(app_env, monkeypatch)
        client = TestClient(main.app, raise_server_exceptions=False)
        job_id = _post_job(client)
        r = _poll(client, job_id)
        assert r.status_code == 200, r.text[:300]
        job = r.json()
        assert job["status"] == "failed", job
        assert job["completed_at"]
        assert "cancelled" in job["error"] and "reference" in job["error"]
        assert [e["event"] for e in events] == ["invoke_start", "invoke_error"], events
        closing = events[-1]
        assert closing["job_id"] == job_id
        assert closing["extra"]["channel"] == "rest"
        assert closing["extra"]["error"] == "cancelled"
        assert build_audit_event(**closing)["type"] == "agent_failed"

    def test_mcp_call_returns_an_error_with_a_closing_event(self, app_env, monkeypatch):
        from fastapi.testclient import TestClient

        main, events = self._wire(app_env, monkeypatch)
        r = _mcp_call(TestClient(main.app, raise_server_exceptions=False))
        assert r.status_code == 200, r.text[:300]
        assert r.json()["error"]["code"] == -32603
        assert [e["event"] for e in events] == ["invoke_start", "invoke_error"], events
        assert events[-1]["extra"]["error"] == "cancelled"

    def test_real_task_cancellation_still_propagates(self, app_env, monkeypatch):
        """A job task cancelled from outside records the end, then re-raises."""
        main = app_env(A2A_INVOKER_EXECUTOR="slow")
        import src.invoker as invoker

        events = []

        async def capture(**kwargs):
            events.append(kwargs)

        async def slow(_agent_id, _prompt, _context):
            await asyncio.sleep(3600)

        monkeypatch.setitem(invoker.EXECUTORS, "slow", slow)
        monkeypatch.setattr(main, "emit_audit_event", capture)
        job = main.JobRecord(job_id="j-cancel", agent_id="test-standard", caller_id="c", created_at="t")
        monkeypatch.setitem(main._jobs, "j-cancel", job)

        async def run():
            task = asyncio.ensure_future(
                main._run_agent_job("j-cancel", "test-standard", "hi", None, "c", "standard")
            )
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        asyncio.run(run())
        assert job.status == main.JobStatus.FAILED
        assert [e["event"] for e in events] == ["invoke_error"]
        assert events[-1]["extra"]["error"] == "cancelled"
