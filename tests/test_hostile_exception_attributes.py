"""1.2.8: an exception whose attributes raise still ends the work.

An executor's exception is operator code in more places than ``__str__`` and the
class name:

1. ``isinstance(err, ...)`` reads ``err.__class__``, which a property can make
   raise (``isinstance`` then raises) or point at another class. The gateway used
   it to decide whether an error raised while describing an exception was an
   interrupt, and whether the invoking exception itself should be re-raised, so
   such an exception made the REST handler raise before the closing event and
   gave MCP a 500. Interrupts are now decided by ``type()``
   (``text_safety.is_interrupt``), which does not consult ``__class__``.
2. ``logger.exception`` formats a traceback, which reads the exception's
   ``__notes__`` and its class's ``__qualname__`` and ``__module__``; the standard
   library catches only ``Exception`` there. A ``BaseException`` from any of them
   escaped the REST handler, which logged before it sent ``invoke_error``. The
   closing event is now sent first, and the traceback is rendered by
   ``text_safety.describe_traceback``.
3. A ``__repr__`` that raises a ``BaseException`` crashed the MCP call after
   ``invoke_error`` (``%r`` in the log call). MCP now logs
   ``text_safety.describe_repr``, and the log filter catches every
   ``BaseException`` except an interrupt.
4. ``class_name`` replaces a lone surrogate in a class name, so the closing
   event that carries it can be encoded.
5. The invoker names an executor's wrongly typed result with ``class_name``, so
   an unnameable result ends the job with the invoker's own failure, not the
   catch-all.

A ``KeyboardInterrupt``, ``SystemExit`` or ``GeneratorExit`` raised by any of
these is never swallowed: the job ends ``failed`` and the trail is closed, then
it is re-raised.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging

import pytest
from fastapi.testclient import TestClient

from tests.test_unnameable_exceptions import MCP_BODY, H, _events, _raiser, _with_executor

FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


class _Custom(BaseException):
    pass


def _meta_attr_raises(attr, make):
    class _Meta(type):
        def __getattribute__(cls, name):
            if name == attr:
                raise make()
            return super().__getattribute__(name)

    return _Meta


class QualnameRaisesBase(Exception, metaclass=_meta_attr_raises("__qualname__", lambda: _Custom("q"))):
    pass


class ModuleRaisesBase(Exception, metaclass=_meta_attr_raises("__module__", lambda: _Custom("m"))):
    pass


class NotesRaisesBase(Exception):
    @property
    def __notes__(self):
        raise _Custom("notes")


class ReprRaisesBase(Exception):
    def __repr__(self):
        raise _Custom("repr")


class _ClassRaises(Exception):
    @property
    def __class__(self):
        raise ValueError("no class")


class StrRaisesClassRaiser(Exception):
    """``__str__`` raises an exception whose ``__class__`` raises."""

    def __str__(self):
        raise _ClassRaises()


class _ClassSaysInterrupt(Exception):
    @property
    def __class__(self):
        return KeyboardInterrupt


class StrRaisesFakeInterrupt(Exception):
    """``__str__`` raises a plain Exception that claims to be a KeyboardInterrupt."""

    def __str__(self):
        raise _ClassSaysInterrupt()


class BaseClassRaises(BaseException):
    @property
    def __class__(self):
        raise ValueError("no class")


class BaseNotesRaisesBase(BaseException):
    @property
    def __notes__(self):
        raise _Custom("notes")


class _MetaSurrogateName(type):
    @property
    def __name__(cls):
        return "Bad\ud800Name"


class BaseSurrogateName(BaseException, metaclass=_MetaSurrogateName):
    pass


class QualnameInterrupts(Exception, metaclass=_meta_attr_raises("__qualname__", KeyboardInterrupt)):
    pass


class NotesInterrupts(Exception):
    @property
    def __notes__(self):
        raise KeyboardInterrupt()


class ReprInterrupts(Exception):
    def __repr__(self):
        raise KeyboardInterrupt()


HANDLED = {
    "qualname-raises-base": QualnameRaisesBase,
    "module-raises-base": ModuleRaisesBase,
    "notes-raises-base": NotesRaisesBase,
    "repr-raises-base": ReprRaisesBase,
    "str-raises-class-raiser": StrRaisesClassRaiser,
    "str-raises-fake-interrupt": StrRaisesFakeInterrupt,
    "base-class-raises": BaseClassRaises,
    "base-notes-raises-base": BaseNotesRaisesBase,
    "base-surrogate-name": BaseSurrogateName,
}

INTERRUPTING = {
    "qualname-interrupts": QualnameInterrupts,
    "notes-interrupts": NotesInterrupts,
    "repr-interrupts": ReprInterrupts,
}


@pytest.fixture
def root_render():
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


def _one_line_each(text: str) -> bool:
    physical = text.split("\n")
    if physical[-1] != "":
        return False
    for line in physical[:-1]:
        if len(line.splitlines()) != 1:
            return False
        line.encode("utf-8")
    return True


def _run_job(main):
    """Run the REST background job directly; return the name of what escaped, if anything."""
    main._jobs["j-h"] = main.JobRecord(job_id="j-h", agent_id="test-standard", caller_id="c")

    async def run():
        try:
            await main._run_agent_job("j-h", "test-standard", "p", None, "c", "standard")
        except KeyboardInterrupt:
            return "KeyboardInterrupt"
        except BaseException:  # noqa: BLE001 - report only a plain name, never the object
            return "other"
        return None

    return asyncio.run(run())


def _encodable(event_error) -> bool:
    try:
        json.dumps({"error": event_error}, ensure_ascii=False).encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


class TestRestJob:
    @pytest.mark.parametrize("kind", list(HANDLED))
    def test_failed_with_invoke_error_and_nothing_escapes(self, app_env, monkeypatch, root_render, kind):
        main = _with_executor(app_env, monkeypatch, _raiser(HANDLED[kind]))
        seen = _events(monkeypatch, main)
        escaped = _run_job(main)
        job = main._jobs["j-h"]
        assert escaped is None, escaped
        assert job.status == main.JobStatus.FAILED and job.completed_at
        assert [e[0] for e in seen] == ["invoke_error"], [e[0] for e in seen]
        assert _encodable(seen[0][1])
        assert _one_line_each(root_render.getvalue())

    @pytest.mark.parametrize("kind", list(INTERRUPTING))
    def test_interrupt_ends_the_job_closes_the_trail_then_propagates(self, app_env, monkeypatch, root_render, kind):
        main = _with_executor(app_env, monkeypatch, _raiser(INTERRUPTING[kind]))
        seen = _events(monkeypatch, main)
        escaped = _run_job(main)
        job = main._jobs["j-h"]
        assert job.status == main.JobStatus.FAILED and job.completed_at
        assert [e[0] for e in seen] == ["invoke_error"], [e[0] for e in seen]
        # REST never reads __repr__, so only the traceback kinds raise here.
        assert escaped == (None if kind == "repr-interrupts" else "KeyboardInterrupt"), escaped
        # The failure is logged before the interrupt is re-raised.
        assert "Job j-h failed with an unhandled error (reference " in root_render.getvalue()

    def test_interrupted_line_names_the_class(self, app_env, monkeypatch, root_render):
        main = _with_executor(app_env, monkeypatch, _raiser(lambda: _Custom("text, not the name")))
        _events(monkeypatch, main)
        assert _run_job(main) is None
        assert "Job j-h was interrupted by _Custom (reference " in root_render.getvalue()

    def test_closing_event_is_sent_before_the_failure_is_logged(self, app_env, monkeypatch):
        main = _with_executor(app_env, monkeypatch, _raiser(lambda: RuntimeError("boom")))
        order = []

        async def fake_emit(**kw):
            order.append(("event", kw.get("event")))

        class _Spy(logging.Handler):
            def emit(self, record):
                order.append(("log", record.levelname))

        monkeypatch.setattr(main, "emit_audit_event", fake_emit)
        spy = _Spy()
        main.logger.addHandler(spy)
        try:
            assert _run_job(main) is None
        finally:
            main.logger.removeHandler(spy)
        assert order[:2] == [("event", "invoke_error"), ("log", "ERROR")], order

    def test_surrogate_class_name_reaches_the_event_encodable(self, app_env, monkeypatch):
        main = _with_executor(app_env, monkeypatch, _raiser(BaseSurrogateName))
        seen = _events(monkeypatch, main)
        assert _run_job(main) is None
        assert seen == [("invoke_error", "interrupted: Bad\ufffdName")], seen

    def test_failure_log_keeps_job_and_reference_when_the_traceback_fails(self, app_env, monkeypatch, root_render):
        """Only the traceback is replaced, not the whole record (the filter's last resort)."""
        main = _with_executor(app_env, monkeypatch, _raiser(NotesRaisesBase))
        _events(monkeypatch, main)
        assert _run_job(main) is None
        error_id = main._jobs["j-h"].error.split("reference ")[1].split(")")[0]
        text = root_render.getvalue()
        assert f"Job j-h failed with an unhandled error (reference {error_id})" in text
        assert "<traceback of NotesRaisesBase could not be formatted: _Custom>" in text


class TestMcp:
    @pytest.mark.parametrize("kind", list(HANDLED))
    def test_32603_with_invoke_error(self, app_env, monkeypatch, root_render, kind):
        main = _with_executor(app_env, monkeypatch, _raiser(HANDLED[kind]))
        seen = _events(monkeypatch, main)
        client = TestClient(main.app, raise_server_exceptions=False)
        r = client.post("/mcp", json=MCP_BODY, headers=H)
        assert r.status_code == 200, r.status_code
        assert r.json()["error"]["code"] == -32603, r.text[:200]
        assert [e[0] for e in seen] == ["invoke_start", "invoke_error"], [e[0] for e in seen]
        assert _encodable(seen[1][1])
        assert _one_line_each(root_render.getvalue())

    def test_failure_log_keeps_the_job_id_when_repr_raises(self, app_env, monkeypatch, root_render):
        """The MCP log line is formatted, not replaced by the filter's fallback."""
        main = _with_executor(app_env, monkeypatch, _raiser(ReprRaisesBase))
        seen = []

        async def fake_emit(**kw):
            seen.append(kw.get("job_id"))

        import src.adapters.mcp_bridge as mb

        monkeypatch.setattr(mb, "emit_audit_event", fake_emit)
        client = TestClient(main.app, raise_server_exceptions=False)
        assert client.post("/mcp", json=MCP_BODY, headers=H).json()["error"]["code"] == -32603
        text = root_render.getvalue()
        assert f"agent invocation failed for job {seen[-1]}: <ReprRaisesBase: repr() failed with _Custom>" in text

    def test_failure_log_keeps_a_repr_returned_as_a_str_subclass(self, app_env, monkeypatch, root_render):
        class _Text(str):
            def __str__(self):
                raise _Custom("subclass str")

        class ReprSubclass(Exception):
            def __repr__(self):
                return _Text("plain repr chars")

        main = _with_executor(app_env, monkeypatch, _raiser(ReprSubclass))
        _events(monkeypatch, main)
        client = TestClient(main.app, raise_server_exceptions=False)
        assert client.post("/mcp", json=MCP_BODY, headers=H).json()["error"]["code"] == -32603
        assert ": plain repr chars" in root_render.getvalue()

    def test_repr_interrupt_closes_the_trail_then_propagates(self, app_env, monkeypatch, root_render):
        import httpx

        main = _with_executor(app_env, monkeypatch, _raiser(ReprInterrupts))
        seen = _events(monkeypatch, main)

        async def run():
            transport = httpx.ASGITransport(app=main.app)
            try:
                async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
                    await c.post("/mcp", json=MCP_BODY, headers=H)
            except KeyboardInterrupt:
                return "KeyboardInterrupt"
            except BaseException as exc:  # noqa: BLE001
                # anyio may wrap it in an exception group
                inner = getattr(exc, "exceptions", ())
                return "KeyboardInterrupt" if any(type(e) is KeyboardInterrupt for e in inner) else "other"
            return None

        assert asyncio.run(run()) == "KeyboardInterrupt"
        assert [e[0] for e in seen] == ["invoke_start", "invoke_error"], [e[0] for e in seen]
        # The failure is logged before the interrupt is re-raised.
        assert "agent invocation failed for job " in root_render.getvalue()

    def test_surrogate_class_name_reaches_the_event_encodable(self, app_env, monkeypatch):
        main = _with_executor(app_env, monkeypatch, _raiser(BaseSurrogateName))
        seen = _events(monkeypatch, main)
        client = TestClient(main.app, raise_server_exceptions=False)
        r = client.post("/mcp", json=MCP_BODY, headers=H)
        assert r.json()["error"]["code"] == -32603
        assert seen[1] == ("invoke_error", "interrupted: Bad\ufffdName"), seen


class TestHelpers:
    def test_is_interrupt_uses_the_real_type(self):
        from src.text_safety import is_interrupt

        assert is_interrupt(KeyboardInterrupt()) and is_interrupt(SystemExit()) and is_interrupt(GeneratorExit())
        assert not is_interrupt(_ClassSaysInterrupt())  # __class__ lies
        assert not is_interrupt(_ClassRaises())  # __class__ raises
        assert not is_interrupt(_Custom())

    @pytest.mark.parametrize("kind", list(HANDLED))
    def test_describe_helpers_never_raise_with_a_list(self, kind):
        from src.text_safety import describe_exception, describe_repr, describe_traceback

        exc = HANDLED[kind]()
        interrupts: list = []
        for helper in (describe_exception, describe_repr, describe_traceback):
            out = helper(exc, interrupts)
            assert type(out) is str
            out.encode("utf-8")
        assert interrupts == []

    @pytest.mark.parametrize(
        "kind,helper",
        [("notes-interrupts", "describe_traceback"), ("qualname-interrupts", "describe_traceback"),
         ("repr-interrupts", "describe_repr")],
    )
    def test_interrupt_is_handed_back_with_a_list_and_raised_without(self, kind, helper):
        import src.text_safety as ts

        fn = getattr(ts, helper)
        interrupts: list = []
        assert type(fn(INTERRUPTING[kind](), interrupts)) is str
        assert [type(e) for e in interrupts] == [KeyboardInterrupt]
        with pytest.raises(KeyboardInterrupt):
            fn(INTERRUPTING[kind]())

    def test_class_name_replaces_a_lone_surrogate(self):
        from src.text_safety import class_name

        assert class_name(BaseSurrogateName()) == "Bad\ufffdName"

    def test_describe_traceback_matches_the_standard_rendering(self):
        import traceback

        from src.text_safety import describe_traceback

        try:
            raise RuntimeError("plain")
        except RuntimeError as exc:
            expected = "".join(traceback.format_exception(exc)).rstrip("\n")
            assert describe_traceback(exc) == expected

    def test_close_trail_awaits_the_event_for_a_class_that_raises(self):
        from src.audit import close_trail

        sent = []

        async def event():
            sent.append(1)

        asyncio.run(close_trail(event(), BaseClassRaises()))
        assert sent == [1]


class TestLogFilter:
    def _logger(self, name):
        from src.log_safety import get_logger

        buf = io.StringIO()
        handler = logging.StreamHandler(buf)
        handler.setFormatter(logging.Formatter(FORMAT))
        logger = get_logger(name)
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False
        return logger, buf

    def test_exc_info_whose_notes_raise_a_base_exception_is_one_line(self):
        logger, buf = self._logger("src.hostile.notes")
        try:
            raise NotesRaisesBase("x")
        except NotesRaisesBase:
            logger.exception("failed")
        assert _one_line_each(buf.getvalue()) and buf.getvalue().count("\n") == 1

    def test_repr_argument_raising_a_base_exception_is_one_line(self):
        logger, buf = self._logger("src.hostile.repr")
        logger.warning("value %r", ReprRaisesBase())
        assert "log message could not be formatted" in buf.getvalue()
        assert _one_line_each(buf.getvalue())

    def test_unprintable_unnameable_message_keeps_the_formatted_fallback(self):
        """Naming the message's class must not fail too, or only the last-resort line is left."""
        from tests.test_unnameable_exceptions import NameRaisesStrRaises

        logger, buf = self._logger("src.hostile.unnameable")
        logger.warning(NameRaisesStrRaises())
        text = buf.getvalue()
        assert "log message could not be formatted (ValueError); template: <exception: str() failed with ValueError>" in text
        assert _one_line_each(text)

    def test_message_whose_str_raises_a_base_exception_keeps_the_formatted_fallback(self):
        from tests.test_unnameable_exceptions import StrRaisesCustomBase

        logger, buf = self._logger("src.hostile.strbase")
        logger.warning(StrRaisesCustomBase())
        assert "template: <StrRaisesCustomBase: str() failed with _CustomBase>" in buf.getvalue()

    def test_an_interrupt_in_the_template_fallback_propagates(self):
        """getMessage fails first; the interrupt comes from rendering the template for the fallback."""
        calls = {"n": 0}

        class Msg:
            def __str__(self):
                calls["n"] += 1
                if calls["n"] == 1:
                    raise ValueError("first")
                raise KeyboardInterrupt()

        logger, _buf = self._logger("src.hostile.fallback-interrupt")
        with pytest.raises(KeyboardInterrupt):
            logger.warning(Msg())
        assert calls["n"] == 2

    def test_an_interrupt_while_rendering_propagates(self):
        logger, _buf = self._logger("src.hostile.interrupt")
        with pytest.raises(KeyboardInterrupt):
            logger.warning("value %r", ReprInterrupts())


class _MetaNameRaises(type):
    @property
    def __name__(cls):
        raise ValueError("no name")


class Unnameable(metaclass=_MetaNameRaises):
    pass


class TestInvokerNamesWrongResults:
    """The invoker's own failure, not the gateway's catch-all, for an unnameable result."""

    def _job(self, app_env, monkeypatch, make_result):
        async def ex(_agent_id, _full_prompt, _context):
            import src.invoker as invoker  # app_env reloads the module: take its class now

            return make_result(invoker)

        main = _with_executor(app_env, monkeypatch, ex)
        _events(monkeypatch, main)
        assert _run_job(main) is None
        return main._jobs["j-h"]

    def test_unnameable_non_result(self, app_env, monkeypatch, caplog):
        caplog.set_level(logging.ERROR, logger="src.invoker")
        job = self._job(app_env, monkeypatch, lambda _inv: Unnameable())
        assert job.status.value == "failed"
        assert job.error.startswith("agent invocation failed (reference "), job.error
        assert any("returned exception, not an InvocationResult" in r.getMessage() for r in caplog.records)

    def test_unnameable_output_field(self, app_env, monkeypatch, caplog):
        caplog.set_level(logging.ERROR, logger="src.invoker")
        job = self._job(
            app_env, monkeypatch, lambda inv: inv.InvocationResult(success=True, output=Unnameable())
        )
        assert job.status.value == "failed"
        assert job.error.startswith("agent invocation failed (reference "), job.error
        assert any("wrongly typed output (exception)" in r.getMessage() for r in caplog.records)
