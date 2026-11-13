"""Exception text never reaches a caller; the gateway log keeps it.

An unexpected exception can carry file paths, upstream URLs and other
internals. Callers holding any API key get a generic message with a reference
id instead; the operator matches that id to the full detail in the gateway log
and the audit record.
"""

from __future__ import annotations

import logging
import re
import secrets

import pytest

from tests.conftest import API_KEY

# Recognisable internals: an upstream URL and a server-side file path.
SENTINEL = "SENTINEL-7f3c upstream https://internal-llm.invalid/v1 file /srv/agents/private/creds.json"
REF_RE = re.compile(r"reference ([0-9a-f]{32})")


def _assert_hidden(text: str) -> str:
    assert "SENTINEL-7f3c" not in text
    assert "internal-llm.invalid" not in text
    assert "/srv/agents/private" not in text
    match = REF_RE.search(text)
    assert match, f"no reference id in {text!r}"
    return match.group(1)


def _assert_logged(caplog, ref: str) -> None:
    lines = [r.getMessage() for r in caplog.records]
    assert any(ref in line and "SENTINEL-7f3c" in line for line in lines), lines


def _post_job(client):
    r = client.post(
        "/api/v1/agents/test-standard/invoke",
        json={"prompt": "hi", "caller_id": "c-leak"},
        headers={"X-API-Key": API_KEY},
    )
    assert r.status_code == 202
    job = client.get(
        f"/api/v1/jobs/{r.json()['job_id']}", headers={"X-API-Key": API_KEY}
    )
    assert job.status_code == 200
    return job


def _mcp_call(client):
    return client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "test-standard",
                "arguments": {"prompt": "hi", "caller_id": "c-leak"},
            },
        },
        headers={"X-API-Key": API_KEY},
    )


class TestRaisingExecutor:
    """A custom executor that raises: the REST job path (src/main.py)."""

    @pytest.fixture
    def main(self, app_env, monkeypatch):
        main = app_env(A2A_INVOKER_EXECUTOR="raises")
        import src.invoker as invoker

        async def raises(_agent_id, _prompt, _context):
            raise RuntimeError(SENTINEL)

        monkeypatch.setitem(invoker.EXECUTORS, "raises", raises)
        return main

    def test_rest_job_error_hides_exception_text(self, main, caplog):
        from fastapi.testclient import TestClient

        caplog.set_level(logging.INFO)
        job = _post_job(TestClient(main.app))
        body = job.json()
        assert body["status"] == "failed"
        assert body["error"].startswith("internal error")
        ref = _assert_hidden(job.text)
        _assert_logged(caplog, ref)

    def test_rest_job_audit_record_keeps_detail_and_reference(
        self, main, monkeypatch
    ):
        from fastapi.testclient import TestClient

        events = []

        async def capture(**kwargs):
            events.append(kwargs)

        monkeypatch.setattr(main, "emit_audit_event", capture)
        job = _post_job(TestClient(main.app))
        ref = _assert_hidden(job.text)
        closing = events[-1]
        assert closing["event"] == "invoke_error"
        assert closing["extra"]["error"] == SENTINEL
        assert closing["extra"]["error_id"] == ref

    def test_mcp_call_hides_exception_text(self, main):
        from fastapi.testclient import TestClient

        r = _mcp_call(TestClient(main.app))
        assert r.json()["error"]["code"] == -32603
        assert "SENTINEL-7f3c" not in r.text
        assert "internal-llm.invalid" not in r.text


class TestSubprocessExecutorUnexpectedError:
    """The shipped subprocess executor's catch-all (src/invoker.py)."""

    @pytest.fixture
    def main(self, app_env, monkeypatch):
        main = app_env(
            A2A_INVOKER_EXECUTOR="subprocess",
            A2A_INVOKER_TEMPLATE="agent-cli {prompt}",
        )
        import src.invoker as invoker

        async def fails(*_args, **_kwargs):
            raise OSError(SENTINEL)

        monkeypatch.setattr(invoker.asyncio, "create_subprocess_exec", fails)
        return main

    def test_rest_job_error_hides_exception_text(self, main, caplog):
        from fastapi.testclient import TestClient

        caplog.set_level(logging.INFO)
        job = _post_job(TestClient(main.app))
        assert job.json()["status"] == "failed"
        ref = _assert_hidden(job.text)
        _assert_logged(caplog, ref)

    def test_mcp_result_hides_exception_text(self, main, caplog):
        from fastapi.testclient import TestClient

        caplog.set_level(logging.INFO)
        r = _mcp_call(TestClient(main.app))
        result = r.json()["result"]
        assert result["isError"] is True
        ref = _assert_hidden(r.text)
        _assert_logged(caplog, ref)


class TestSubprocessExecutorNonZeroExit:
    """A command that exits non-zero: its stderr stays in the gateway log."""

    @pytest.fixture
    def marker(self):
        return f"STDERR-{secrets.token_hex(16)}"

    @pytest.fixture
    def main(self, app_env, marker):
        return app_env(
            A2A_INVOKER_EXECUTOR="subprocess",
            A2A_INVOKER_TEMPLATE=f"sh -c 'echo {marker} >&2; exit 3'",
        )

    @staticmethod
    def _assert_reference_logged_with(caplog, text: str, marker: str) -> None:
        match = REF_RE.search(text)
        assert match, f"no reference id in {text!r}"
        lines = [r.getMessage() for r in caplog.records]
        assert any(match.group(1) in line and marker in line for line in lines), lines

    def test_rest_job_hides_stderr(self, main, marker, caplog):
        from fastapi.testclient import TestClient

        caplog.set_level(logging.INFO)
        client = TestClient(main.app)
        accepted = client.post(
            "/api/v1/agents/test-standard/invoke",
            json={"prompt": "hi", "caller_id": "c-leak"},
            headers={"X-API-Key": API_KEY},
        )
        assert accepted.status_code == 202
        job = client.get(
            f"/api/v1/jobs/{accepted.json()['job_id']}", headers={"X-API-Key": API_KEY}
        )
        assert job.status_code == 200
        assert job.json()["status"] == "failed"
        assert marker not in accepted.text
        assert marker not in job.text
        self._assert_reference_logged_with(caplog, job.json()["error"], marker)

    def test_mcp_result_hides_stderr(self, main, marker, caplog):
        from fastapi.testclient import TestClient

        caplog.set_level(logging.INFO)
        r = _mcp_call(TestClient(main.app))
        result = r.json()["result"]
        assert result["isError"] is True
        assert marker not in r.text
        self._assert_reference_logged_with(caplog, result["content"][0]["text"], marker)


class TestMcpFailedRunWithStdout:
    """A failed command that also wrote stdout: MCP gives the error, then the stdout."""

    @pytest.fixture
    def out_marker(self):
        return f"STDOUT-{secrets.token_hex(16)}"

    @pytest.fixture
    def err_marker(self):
        return f"STDERR-{secrets.token_hex(16)}"

    def test_mcp_text_is_error_with_reference_then_stdout(
        self, app_env, out_marker, err_marker, caplog
    ):
        from fastapi.testclient import TestClient

        main = app_env(
            A2A_INVOKER_EXECUTOR="subprocess",
            A2A_INVOKER_TEMPLATE=f"sh -c 'echo {out_marker}; echo {err_marker} >&2; exit 3'",
        )
        caplog.set_level(logging.INFO)
        r = _mcp_call(TestClient(main.app))
        result = r.json()["result"]
        assert result["isError"] is True
        text = result["content"][0]["text"]
        match = REF_RE.search(text)
        assert match, f"no reference id in {text!r}"
        ref = match.group(1)
        assert text == (
            f"agent exited with code 3 (reference {ref}); the detail is in the gateway log"
            f"\n\n{out_marker}"
        )
        assert err_marker not in r.text
        lines = [rec.getMessage() for rec in caplog.records]
        assert any(ref in line and err_marker in line for line in lines), lines

    def test_mcp_text_of_a_successful_run_is_its_stdout(
        self, app_env, out_marker, err_marker
    ):
        from fastapi.testclient import TestClient

        main = app_env(
            A2A_INVOKER_EXECUTOR="subprocess",
            A2A_INVOKER_TEMPLATE=f"sh -c 'echo {out_marker}; echo {err_marker} >&2'",
        )
        r = _mcp_call(TestClient(main.app))
        assert r.json()["result"] == {
            "content": [{"type": "text", "text": out_marker}],
            "isError": False,
        }


class _ReprWithNewline(RuntimeError):
    def __repr__(self) -> str:  # a custom repr that does not escape
        return "ReprWithNewline(\nFORGED-REPR entry)"


class TestMcpErrorLogIsOneLine:
    """The MCP catch-all logs the exception; CR/LF in it must not forge entries."""

    @pytest.mark.parametrize(
        "exc",
        [
            RuntimeError("first\nFORGED-LF entry"),
            RuntimeError("first\rFORGED-CR entry"),
            _ReprWithNewline("x"),
        ],
        ids=["lf", "cr", "custom-repr"],
    )
    def test_logged_on_one_line(self, app_env, monkeypatch, caplog, exc):
        from fastapi.testclient import TestClient

        main = app_env(A2A_INVOKER_EXECUTOR="raises")
        import src.invoker as invoker

        async def raises(_agent_id, _prompt, _context):
            raise exc

        monkeypatch.setitem(invoker.EXECUTORS, "raises", raises)
        caplog.set_level(logging.INFO, logger="src.adapters.mcp_bridge")
        r = _mcp_call(TestClient(main.app))
        assert r.json()["error"]["code"] == -32603
        lines = [
            rec.getMessage()
            for rec in caplog.records
            if rec.name == "src.adapters.mcp_bridge" and "FORGED" in rec.getMessage()
        ]
        assert lines, "the exception was not logged"
        for line in lines:
            assert "\n" not in line and "\r" not in line, repr(line)
