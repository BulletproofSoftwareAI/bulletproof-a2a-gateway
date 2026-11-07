"""1.2.7: an exception the gateway cannot name still ends the work.

1. ``type(exc).__name__`` is operator code too: a metaclass can make it raise, or
   return an object that cannot be formatted. The REST and MCP handlers read it
   while ending an invocation, so a ``BaseException`` subclass with such a class
   left the REST job ``running`` (or failed with no ``invoke_error``) and gave
   MCP a 500. ``describe_exception`` read it outside its own guard, so an
   ``Exception`` whose ``__str__`` raises and whose name cannot be formatted made
   the helper raise. Class names now come from ``text_safety.class_name``, which
   falls back to ``exception`` (tests/test_hostile_exception_attributes.py covers
   what can still raise inside it).
2. ``describe_exception`` caught only ``Exception`` from ``__str__``. A
   ``__str__`` that raises another ``BaseException`` escaped it and left the job
   ``running``. It now catches every ``BaseException``; a ``KeyboardInterrupt``,
   ``SystemExit`` or ``GeneratorExit`` raised while describing is handed back to
   the caller, which ends the job failed and then re-raises it (the PROPAGATE
   rule in ``src/audit.py``).
3. ``A2A_INVOKER_TIMEOUT_S=inf`` (or ``-inf``, ``1e400``) raised an uncaught
   ``OverflowError`` on every subprocess invocation instead of falling back to
   300 as docs/ADMINISTRATOR.md says.
"""

from __future__ import annotations

import asyncio
import io
import logging

import pytest
from fastapi.testclient import TestClient

from tests.conftest import API_KEY

FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"  # src/main.py basicConfig
H = {"X-API-Key": API_KEY}


class _Unformattable:
    def __format__(self, spec):
        raise ValueError("format fails")

    def __str__(self):
        raise ValueError("str fails")

    def __repr__(self):
        raise ValueError("repr fails")


class _MetaNameRaises(type):
    @property
    def __name__(cls):
        raise ValueError("no name")


class _MetaNameWeird(type):
    @property
    def __name__(cls):
        return _Unformattable()


class _MetaNameInterrupts(type):
    @property
    def __name__(cls):
        raise KeyboardInterrupt()


class _MetaNameStrSubclass(type):
    @property
    def __name__(cls):
        class _S(str):
            def __format__(self, spec):
                raise ValueError("evil format")

        return _S("Evil")


class _CustomBase(BaseException):
    pass


# Case A: a BaseException subclass whose class name raises.
class BaseNameRaises(BaseException, metaclass=_MetaNameRaises):
    pass


# Case B: the same, with a class name that cannot be formatted.
class BaseNameWeird(BaseException, metaclass=_MetaNameWeird):
    pass


class BaseNameStrSubclass(BaseException, metaclass=_MetaNameStrSubclass):
    pass


# Case C: an Exception whose __str__ raises and whose class name cannot be used.
class NameWeirdStrRaises(Exception, metaclass=_MetaNameWeird):
    def __str__(self):
        raise ValueError("x")


class NameRaisesStrRaises(Exception, metaclass=_MetaNameRaises):
    def __str__(self):
        raise ValueError("x")


# Case D: an Exception whose __str__ raises a non-Exception BaseException.
class StrRaisesCustomBase(Exception):
    def __str__(self):
        raise _CustomBase("from str")


class StrRaisesKeyboardInterrupt(Exception):
    def __str__(self):
        raise KeyboardInterrupt()


class StrRaisesSystemExit(Exception):
    def __str__(self):
        raise SystemExit(3)


# A BaseException whose class-name lookup raises KeyboardInterrupt.
class BaseNameInterrupts(BaseException, metaclass=_MetaNameInterrupts):
    pass


HANDLED = {
    "A-base-name-raises": BaseNameRaises,
    "B-base-name-weird": BaseNameWeird,
    "B-base-name-str-subclass": BaseNameStrSubclass,
    "C-name-weird-str-raises": NameWeirdStrRaises,
    "C-name-raises-str-raises": NameRaisesStrRaises,
    "D-str-raises-custom-base": StrRaisesCustomBase,
}

INTERRUPTING = {
    "D-str-raises-keyboard-interrupt": (StrRaisesKeyboardInterrupt, KeyboardInterrupt),
    "D-str-raises-system-exit": (StrRaisesSystemExit, SystemExit),
    "name-raises-keyboard-interrupt": (BaseNameInterrupts, KeyboardInterrupt),
}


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
        line.encode("utf-8")


def _with_executor(app_env, monkeypatch, fn):
    main = app_env(A2A_INVOKER_EXECUTOR="r6probe")
    import src.invoker as invoker

    monkeypatch.setitem(invoker.EXECUTORS, "r6probe", fn)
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
        json={"prompt": "hi", "caller_id": "c-r6"},
        headers=H,
    )


MCP_BODY = {
    "jsonrpc": "2.0",
    "id": 6,
    "method": "tools/call",
    "params": {"name": "test-standard", "arguments": {"prompt": "hi", "caller_id": "c-r6"}},
}


class TestClassName:
    @pytest.mark.parametrize(
        "obj",
        [BaseNameRaises(), BaseNameWeird(), BaseNameStrSubclass(), NameWeirdStrRaises()],
        ids=["raises", "weird", "str-subclass", "exception-weird"],
    )
    def test_falls_back_to_a_constant(self, obj):
        from src.text_safety import FALLBACK_CLASS_NAME, class_name

        out = class_name(obj)
        assert type(out) is str and out == FALLBACK_CLASS_NAME

    def test_plain_class_keeps_its_name(self):
        from src.text_safety import class_name

        assert class_name(ValueError("x")) == "ValueError"

    def test_interrupt_without_a_list_propagates(self):
        """An interrupt is never swallowed: with no list to hand it back through, it is raised."""
        from src.text_safety import class_name

        with pytest.raises(KeyboardInterrupt):
            class_name(BaseNameInterrupts())

    def test_interrupt_from_the_name_lookup_is_handed_back(self):
        from src.text_safety import class_name

        interrupts: list = []
        assert type(class_name(BaseNameInterrupts(), interrupts)) is str
        assert len(interrupts) == 1 and isinstance(interrupts[0], KeyboardInterrupt)


class TestDescribeExceptionNeverRaises:
    @pytest.mark.parametrize("kind", list(HANDLED))
    def test_handled_kinds(self, kind):
        from src.text_safety import describe_exception

        out = describe_exception(HANDLED[kind]())
        assert type(out) is str
        out.encode("utf-8")

    @pytest.mark.parametrize("kind", [k for k in INTERRUPTING if k.startswith("D-")])
    def test_interrupt_while_describing_is_handed_back_not_raised(self, kind):
        from src.text_safety import describe_exception

        exc_type, expected = INTERRUPTING[kind]
        interrupts: list = []
        out = describe_exception(exc_type(), interrupts)
        assert type(out) is str
        assert len(interrupts) == 1 and isinstance(interrupts[0], expected), interrupts

    def test_custom_base_from_str_is_not_handed_back(self):
        """Only the PROPAGATE kinds are re-raised; any other BaseException is described."""
        from src.text_safety import describe_exception

        interrupts: list = []
        out = describe_exception(StrRaisesCustomBase(), interrupts)
        assert "StrRaisesCustomBase" in out and interrupts == []


class TestRestJobEndsFailed:
    @pytest.mark.parametrize("kind", list(HANDLED))
    def test_job_failed_readable_with_invoke_error(self, app_env, monkeypatch, root_render, kind):
        main = _with_executor(app_env, monkeypatch, _raiser(HANDLED[kind]))
        seen = _events(monkeypatch, main)
        client = TestClient(main.app, raise_server_exceptions=False)
        r = _post(client)
        assert r.status_code == 202, r.text
        g = client.get(f"/api/v1/jobs/{r.json()['job_id']}", headers=H)
        assert g.status_code == 200 and g.json()["status"] == "failed", g.text
        assert "reference" in g.json()["error"], g.text
        assert [e[0] for e in seen] == ["invoke_start", "invoke_error"], seen
        _assert_one_line_each(root_render.getvalue())

    @pytest.mark.parametrize("kind", list(INTERRUPTING))
    def test_interrupt_ends_the_job_then_propagates(self, app_env, monkeypatch, kind):
        exc_type, expected = INTERRUPTING[kind]
        main = _with_executor(app_env, monkeypatch, _raiser(exc_type))
        seen = _events(monkeypatch, main)
        main._jobs["j-r6"] = main.JobRecord(job_id="j-r6", agent_id="test-standard", caller_id="c")

        async def run():
            try:
                await main._run_agent_job("j-r6", "test-standard", "p", None, "c", "standard")
            except BaseException as exc:  # noqa: BLE001
                return exc
            return None

        caught = asyncio.run(run())
        assert isinstance(caught, expected), repr(caught)
        job = main._jobs["j-r6"]
        assert job.status == main.JobStatus.FAILED and job.completed_at, job
        assert seen and seen[-1][0] == "invoke_error", seen


class TestMcpAnswersInternalError:
    @pytest.mark.parametrize("kind", list(HANDLED))
    def test_32603_with_invoke_error(self, app_env, monkeypatch, root_render, kind):
        main = _with_executor(app_env, monkeypatch, _raiser(HANDLED[kind]))
        seen = _events(monkeypatch, main)
        client = TestClient(main.app, raise_server_exceptions=False)
        r = client.post("/mcp", json=MCP_BODY, headers=H)
        assert r.status_code == 200, r.text
        assert r.json()["error"]["code"] == -32603, r.text
        assert [e[0] for e in seen] == ["invoke_start", "invoke_error"], seen
        _assert_one_line_each(root_render.getvalue())

    @pytest.mark.parametrize("kind", list(INTERRUPTING))
    def test_interrupt_closes_the_trail_then_propagates(self, app_env, monkeypatch, kind):
        import httpx

        exc_type, expected = INTERRUPTING[kind]
        main = _with_executor(app_env, monkeypatch, _raiser(exc_type))
        seen = _events(monkeypatch, main)

        async def run():
            transport = httpx.ASGITransport(app=main.app)
            try:
                async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
                    await c.post("/mcp", json=MCP_BODY, headers=H)
            except BaseException as exc:  # noqa: BLE001
                return exc
            return None

        caught = asyncio.run(run())
        assert caught is not None, "the interrupt was swallowed"
        chain, visited = caught, set()
        while chain is not None and not isinstance(chain, expected) and id(chain) not in visited:
            visited.add(id(chain))
            if hasattr(chain, "exceptions"):
                chain = chain.exceptions[0]
            else:
                chain = chain.__cause__ or chain.__context__
        assert isinstance(chain, expected), repr(caught)
        assert [e[0] for e in seen] == ["invoke_start", "invoke_error"], seen


class TestTimeoutFallback:
    @pytest.mark.parametrize("raw", ["inf", "-inf", "1e400", "Infinity", "nan", "abc", "0", "-5"])
    def test_invalid_values_fall_back_to_300(self, monkeypatch, raw):
        import src.invoker as invoker

        monkeypatch.setenv("A2A_INVOKER_TIMEOUT_S", raw)
        assert invoker._timeout_seconds() == 300

    def test_valid_value_is_used(self, monkeypatch):
        import src.invoker as invoker

        monkeypatch.setenv("A2A_INVOKER_TIMEOUT_S", "12.7")
        assert invoker._timeout_seconds() == 12

    def test_subprocess_job_completes_with_inf(self, app_env):
        main = app_env(
            A2A_INVOKER_EXECUTOR="subprocess",
            A2A_INVOKER_TEMPLATE="echo {prompt}",
            A2A_INVOKER_TIMEOUT_S="inf",
        )
        client = TestClient(main.app, raise_server_exceptions=False)
        job_id = _post(client).json()["job_id"]
        body = client.get(f"/api/v1/jobs/{job_id}", headers=H).json()
        assert body["status"] == "completed", body


def test_interrupt_kinds_match_propagate():
    """text_safety hands back exactly the kinds the invoke paths re-raise."""
    from src import audit, text_safety

    assert text_safety._INTERRUPTS == audit.PROPAGATE
