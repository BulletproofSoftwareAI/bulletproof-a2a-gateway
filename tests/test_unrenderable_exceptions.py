"""1.2.6: an exception or log argument that cannot be rendered still ends the work.

1. An executor exception whose ``str()`` raises, or returns a non-str, made the
   REST handler raise inside its own ``except`` block (``str(exc)`` for the log
   line and the audit event), so the job stayed ``running`` with only
   ``invoke_start``. MCP answered 500 with no ``invoke_error``. Exception text is
   now described by ``text_safety.describe_exception``, which never raises and
   always returns UTF-8 encodable text.
2. The single-line log filter called ``record.getMessage()`` itself, inside
   ``Logger.handle``, which catches nothing. A ``%r`` argument whose ``repr``
   raises, or a bad format string, raised in the caller (MCP answered 500 after
   ``invoke_error``). The standard library formats in ``Handler.emit`` and never
   lets a log call raise; the filter now falls back to a safe one-line text.
3. An ``InvocationResult`` whose ``success`` is not a bool (one whose ``__bool__``
   raises) left the REST job ``running`` and made MCP answer 500.
"""

from __future__ import annotations

import io
import json as json_mod
import logging

import pytest
from fastapi.testclient import TestClient

from tests.conftest import API_KEY

FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"  # src/main.py basicConfig
H = {"X-API-Key": API_KEY}


@pytest.fixture
def root_render():
    """A handler on the ROOT logger, as basicConfig installs it in production."""
    buf = io.StringIO()
    handler = logging.StreamHandler(buf)
    handler.setFormatter(logging.Formatter(FORMAT))
    root = logging.getLogger()
    old = root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    yield buf
    root.removeHandler(handler)
    root.setLevel(old)


def _assert_one_line_each(text: str) -> None:
    physical = text.split("\n")
    assert physical[-1] == "", repr(text[-300:])
    for line in physical[:-1]:
        assert len(line.splitlines()) == 1, repr(line)
        assert "\r" not in line and "\x1b" not in line, repr(line)
        line.encode("utf-8")


class _StrRaises(Exception):
    def __str__(self):
        raise ValueError("str() of this exception fails")


class _StrNonStr(Exception):
    def __str__(self):
        return 42  # str() raises TypeError


class _ReprRaises(Exception):
    def __repr__(self):
        raise ValueError("repr() of this exception fails")


class _StrSurrogate(Exception):
    def __str__(self):
        return "bad\ud800text"


class _BothRaise(Exception):
    def __str__(self):
        raise ValueError("str fails")

    def __repr__(self):
        raise ValueError("repr fails")


EXC = {
    "str-raises": _StrRaises,
    "str-non-str": _StrNonStr,
    "repr-raises": lambda: _ReprRaises("x"),
    "str-surrogate": _StrSurrogate,
    "str-and-repr-raise": _BothRaise,
}


def _with_executor(app_env, monkeypatch, fn):
    main = app_env(A2A_INVOKER_EXECUTOR="r5probe")
    import src.invoker as invoker

    monkeypatch.setitem(invoker.EXECUTORS, "r5probe", fn)
    return main


def _events(monkeypatch, main):
    seen = []

    async def fake_emit(**kw):
        seen.append((kw.get("event"), (kw.get("extra") or {}).get("error")))

    import src.adapters.mcp_bridge as mb

    monkeypatch.setattr(main, "emit_audit_event", fake_emit)
    monkeypatch.setattr(mb, "emit_audit_event", fake_emit)
    return seen


def _raiser(make):
    async def ex(_agent_id, _full_prompt, _context):
        raise make()

    return ex


def _post(client):
    return client.post(
        "/api/v1/agents/test-standard/invoke",
        json={"prompt": "hi", "caller_id": "c-r5"},
        headers=H,
    )


def _mcp(client):
    return client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {"name": "test-standard", "arguments": {"prompt": "hi", "caller_id": "c-r5"}},
        },
        headers=H,
    )


# --- 1. exceptions whose text cannot be rendered ---------------------------------


class TestUnrenderableException:
    @pytest.mark.parametrize("kind", list(EXC))
    def test_rest_job_ends_failed_and_readable(self, app_env, monkeypatch, root_render, kind):
        main = _with_executor(app_env, monkeypatch, _raiser(EXC[kind]))
        seen = _events(monkeypatch, main)
        client = TestClient(main.app, raise_server_exceptions=False)
        r = _post(client)
        assert r.status_code == 202, r.text
        g = client.get(f"/api/v1/jobs/{r.json()['job_id']}", headers=H)
        assert g.status_code == 200, g.text
        assert g.json()["status"] == "failed", g.json()
        assert g.json()["error"].startswith("internal error (reference "), g.json()
        assert seen and seen[-1][0] == "invoke_error", seen
        assert isinstance(seen[-1][1], str)
        seen[-1][1].encode("utf-8")
        _assert_one_line_each(root_render.getvalue())

    @pytest.mark.parametrize("kind", list(EXC))
    def test_mcp_answers_internal_error(self, app_env, monkeypatch, root_render, kind):
        main = _with_executor(app_env, monkeypatch, _raiser(EXC[kind]))
        seen = _events(monkeypatch, main)
        client = TestClient(main.app, raise_server_exceptions=False)
        r = _mcp(client)
        assert r.status_code == 200, r.text
        assert r.json()["error"]["code"] == -32603, r.json()
        assert seen and seen[-1][0] == "invoke_error", seen
        assert isinstance(seen[-1][1], str)
        seen[-1][1].encode("utf-8")
        _assert_one_line_each(root_render.getvalue())

    def test_rest_closing_event_with_surrogate_text_reaches_the_sink(self, app_env, monkeypatch):
        """The invoke_error body is JSON the sink POST must be able to encode."""
        main = _with_executor(app_env, monkeypatch, _raiser(_StrSurrogate))
        import src.audit as audit

        sent = []

        class FakeClient:
            def __init__(self, *_a, **_k):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_a):
                return False

            async def post(self, _url, json=None, headers=None):  # noqa: A002 - httpx's name
                sent.append(json_mod.dumps(json, ensure_ascii=False).encode("utf-8"))

                class R:
                    is_success = True
                    status_code = 200
                    text = ""

                return R()

        monkeypatch.setattr(audit.httpx, "AsyncClient", FakeClient)
        client = TestClient(main.app)
        job_id = _post(client).json()["job_id"]
        assert client.get(f"/api/v1/jobs/{job_id}", headers=H).json()["status"] == "failed"
        closing = [b for b in sent if b'"invoke_error"' in b]
        assert closing, sent
        assert "bad\ufffdtext".encode("utf-8") in closing[-1]


class TestDescribeException:
    @pytest.mark.parametrize("kind", list(EXC))
    def test_never_raises_and_encodes(self, kind):
        from src.text_safety import describe_exception

        text = describe_exception(EXC[kind]())
        assert type(text) is str
        text.encode("utf-8")

    def test_names_the_class_when_str_fails(self):
        from src.text_safety import describe_exception

        assert "_StrRaises" in describe_exception(_StrRaises())
        assert "_StrNonStr" in describe_exception(_StrNonStr())

    def test_keeps_ordinary_text(self):
        from src.text_safety import describe_exception

        assert describe_exception(RuntimeError("upstream 502")) == "upstream 502"

    def test_str_subclass_is_returned_as_plain_str(self):
        from src.text_safety import describe_exception

        class S(str):
            pass

        class E(Exception):
            def __str__(self):
                return S("sub")

        text = describe_exception(E())
        assert type(text) is str and text == "sub"


# --- 2. the log filter never raises ----------------------------------------------


class _ArgReprRaises:
    def __repr__(self):
        raise ValueError("repr fails")

    def __str__(self):
        raise ValueError("str fails")


class TestLogFilterNeverRaises:
    def _logger(self, name):
        from src.log_safety import get_logger

        return get_logger(name)

    def test_raising_repr_arg(self, root_render):
        self._logger("src.r5probe.a").warning("value %r here", _ArgReprRaises())
        out = root_render.getvalue()
        _assert_one_line_each(out)
        assert "value %r here" in out and "ValueError" in out, out

    def test_bad_format_string(self, root_render):
        self._logger("src.r5probe.b").warning("two %s %s", "only-one")
        out = root_render.getvalue()
        _assert_one_line_each(out)
        assert "two %s %s" in out and "TypeError" in out, out

    def test_message_object_whose_str_raises(self, root_render):
        self._logger("src.r5probe.c").warning(_ArgReprRaises())
        out = root_render.getvalue()
        _assert_one_line_each(out)
        assert "ValueError" in out, out

    def test_template_with_breakers_stays_one_line(self, root_render):
        self._logger("src.r5probe.d").warning("x\nFORGED %s %s", "one")
        out = root_render.getvalue()
        _assert_one_line_each(out)
        assert "x\\nFORGED" in out, out

    def test_unformattable_record_keeps_its_traceback_on_the_line(self, root_render):
        try:
            raise RuntimeError("boom\nFORGED")
        except RuntimeError:
            self._logger("src.r5probe.e").exception("bad %d", "not-a-number")
        out = root_render.getvalue()
        _assert_one_line_each(out)
        assert "boom\\nFORGED" in out, out

    def test_traceback_that_cannot_be_formatted(self, root_render):
        self._logger("src.r5probe.g").error("with a broken exc_info", exc_info=("not", "an", "exc"))
        out = root_render.getvalue()
        _assert_one_line_each(out)
        assert "log record could not be rendered" in out, out

    def test_lone_surrogate_is_escaped(self, root_render):
        self._logger("src.r5probe.f").warning("before %s after", "a\ud800b\udfffc")
        out = root_render.getvalue()
        _assert_one_line_each(out)
        assert "a\\ud800b\\udfffc" in out, out


# --- 3. a success flag that is not a bool -----------------------------------------


class _BoolRaises:
    def __bool__(self):
        raise RuntimeError("truthiness fails")


def _bad_success_executor():
    async def ex(_agent_id, _full_prompt, _context):
        import src.invoker as invoker  # the class after app_env's reload

        return invoker.InvocationResult(success=_BoolRaises(), output="o")

    return ex


class TestNonBoolSuccess:
    def test_rest_job_ends_failed(self, app_env, monkeypatch):
        main = _with_executor(app_env, monkeypatch, _bad_success_executor())
        client = TestClient(main.app, raise_server_exceptions=False)
        job_id = _post(client).json()["job_id"]
        g = client.get(f"/api/v1/jobs/{job_id}", headers=H)
        assert g.status_code == 200, g.text
        assert g.json()["status"] == "failed", g.json()
        assert g.json()["error"].startswith("agent invocation failed (reference "), g.json()

    def test_mcp_returns_an_error_result(self, app_env, monkeypatch):
        main = _with_executor(app_env, monkeypatch, _bad_success_executor())
        client = TestClient(main.app, raise_server_exceptions=False)
        r = _mcp(client)
        assert r.status_code == 200, r.text
        assert r.json()["result"]["isError"] is True, r.json()


# --- 4. a lone surrogate in a key the request does not define ---------------------

UNMODELLED = {
    "extra-key": {"\ud800": "v"},
    "extra-value": {"note": "x\ud800"},
    "nested-extra": {"meta": {"deep": ["\udc00"]}},
}


@pytest.mark.parametrize("where", list(UNMODELLED))
def test_rest_unmodelled_surrogate_is_ignored(app_env, monkeypatch, root_render, where):
    """HOW-TO-USE: an undefined key is ignored and never reaches the executor or the log."""
    seen = []

    async def ex(_agent_id, full_prompt, context):
        import src.invoker as invoker

        seen.append((full_prompt, context))
        return invoker.InvocationResult(success=True, output="done", return_code=0)

    main = _with_executor(app_env, monkeypatch, ex)
    client = TestClient(main.app)
    body = {"prompt": "hi", "caller_id": "c-r5", **UNMODELLED[where]}
    raw = json_mod.dumps(body)  # ensure_ascii: the surrogate travels as a \\ud800 escape
    r = client.post(
        "/api/v1/agents/test-standard/invoke",
        content=raw.encode("ascii"),
        headers={**H, "Content-Type": "application/json"},
    )
    assert r.status_code == 202, r.text
    g = client.get(f"/api/v1/jobs/{r.json()['job_id']}", headers=H)
    assert g.json()["status"] == "completed", g.json()
    assert seen == [("hi", None)], seen
    out = root_render.getvalue()
    _assert_one_line_each(out)
    assert "ud800" not in out and "udc00" not in out, out
