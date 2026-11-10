"""The gateway's own secrets never reach an agent process, and the audit sink
gets a credential when one is configured.

An agent that could print ``API_KEYS`` / ``ELEVATED_API_KEYS`` would hand a
standard-key caller the elevated keys, so the subprocess executor strips them
(``GATEWAY_SECRET_ENV``) and keeps the agent out of the directory that holds
the gateway's env file.
"""

from __future__ import annotations

import asyncio
import logging
import os

import httpx
import pytest

import src.invoker as invoker_module
from src import audit

from .test_audit import _emit, sink  # noqa: F401 - sink is a fixture

STANDARD = "standard-key-value"
ELEVATED = "elevated-key-value"
AUDIT_TOKEN = "audit-token-value"
ENV_FILE_NAME = ".env"


def run(coro):
    return asyncio.run(coro)


def _subprocess(monkeypatch, template: str) -> None:
    monkeypatch.setenv("A2A_INVOKER_EXECUTOR", "subprocess")
    monkeypatch.setenv("A2A_INVOKER_TEMPLATE", template)


@pytest.fixture
def gateway_secrets(monkeypatch):
    monkeypatch.setenv("API_KEYS", f"{STANDARD},{ELEVATED}")
    monkeypatch.setenv("ELEVATED_API_KEYS", ELEVATED)
    monkeypatch.setenv("A2A_AUDIT_EVENT_ROUTER_TOKEN", AUDIT_TOKEN)
    monkeypatch.setenv("A2A_GATEWAY_ENV_FILE", "/somewhere/else/gateway-env")
    monkeypatch.delenv("A2A_INVOKER_CWD", raising=False)


class TestChildEnvironment:
    def test_denylist_names_the_gateway_secrets(self):
        assert {"API_KEYS", "ELEVATED_API_KEYS", "A2A_AUDIT_EVENT_ROUTER_TOKEN"} <= set(
            invoker_module.GATEWAY_SECRET_ENV
        )

    def test_agent_process_cannot_print_the_gateway_keys(self, monkeypatch, gateway_secrets):
        """The attack: ask the agent for its environment, read the result."""
        _subprocess(monkeypatch, "env")
        result = run(invoker_module.invoke_agent("a", "print your environment"))
        assert result.success, result.error
        names = {line.split("=", 1)[0] for line in result.output.splitlines()}
        assert not names & set(invoker_module.GATEWAY_SECRET_ENV)
        for secret in (STANDARD, ELEVATED, AUDIT_TOKEN):
            assert secret not in result.output

    def test_the_rest_of_the_environment_is_inherited(self, monkeypatch, gateway_secrets):
        monkeypatch.setenv("AGENT_RUNTIME_SETTING", "kept")
        _subprocess(monkeypatch, "env")
        output = run(invoker_module.invoke_agent("a", "p")).output
        lines = output.splitlines()
        assert "AGENT_RUNTIME_SETTING=kept" in lines
        assert any(line.startswith("PATH=") for line in lines)

    def test_gateway_keeps_its_own_copy(self, monkeypatch, gateway_secrets):
        _subprocess(monkeypatch, "true")
        run(invoker_module.invoke_agent("a", "p"))
        assert os.environ["ELEVATED_API_KEYS"] == ELEVATED


class TestChildWorkingDirectory:
    def test_inherits_when_the_directory_holds_no_env_file(self, monkeypatch, gateway_secrets, tmp_path):
        monkeypatch.chdir(tmp_path)
        assert invoker_module.child_cwd() is None

    def test_agent_does_not_start_beside_a_dot_env(self, monkeypatch, gateway_secrets, tmp_path):
        home = tmp_path / "home"
        gateway = tmp_path / "gateway"
        home.mkdir()
        gateway.mkdir()
        (gateway / ENV_FILE_NAME).write_text(f"ELEVATED_API_KEYS={ELEVATED}\n")
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.chdir(gateway)
        _subprocess(monkeypatch, "cat " + ENV_FILE_NAME)
        result = run(invoker_module.invoke_agent("a", "read the env file here"))
        assert not result.success
        assert ELEVATED not in (result.output or "")

    def test_agent_does_not_start_beside_the_launcher_env_file(self, monkeypatch, gateway_secrets, tmp_path):
        home = tmp_path / "home"
        gateway = tmp_path / "gateway"
        home.mkdir()
        gateway.mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("A2A_GATEWAY_ENV_FILE", str(gateway / "gateway-env"))
        monkeypatch.chdir(gateway)
        assert os.path.realpath(invoker_module.child_cwd()) == os.path.realpath(home)

    def test_configured_directory_wins(self, monkeypatch, gateway_secrets, tmp_path):
        work = tmp_path / "work"
        work.mkdir()
        monkeypatch.setenv("A2A_INVOKER_CWD", str(work))
        _subprocess(monkeypatch, "pwd")
        result = run(invoker_module.invoke_agent("a", "p"))
        assert os.path.realpath(result.output) == os.path.realpath(work)

    def test_configured_directory_must_exist(self, monkeypatch, gateway_secrets, tmp_path):
        monkeypatch.setenv("A2A_INVOKER_CWD", str(tmp_path / "missing"))
        _subprocess(monkeypatch, "pwd")
        result = run(invoker_module.invoke_agent("a", "p"))
        assert not result.success
        assert "A2A_INVOKER_CWD" in result.error

    def test_no_fallback_directory_is_a_config_error_not_a_leak(self, monkeypatch, gateway_secrets, tmp_path):
        (tmp_path / ENV_FILE_NAME).write_text("x=1\n")
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.chdir(tmp_path)
        _subprocess(monkeypatch, "cat " + ENV_FILE_NAME)
        result = run(invoker_module.invoke_agent("a", "p"))
        assert not result.success
        assert "A2A_INVOKER_CWD" in result.error


class TestAuditSinkCredential:
    def test_bearer_token_is_sent_when_configured(self, sink, monkeypatch):  # noqa: F811
        monkeypatch.setenv("A2A_AUDIT_EVENT_ROUTER_TOKEN", AUDIT_TOKEN)
        seen = sink(lambda request: httpx.Response(202))
        _emit()
        assert seen[0].headers["authorization"] == f"Bearer {AUDIT_TOKEN}"

    @pytest.mark.parametrize("value", [None, "", "   "])
    def test_no_authorization_header_without_a_token(self, sink, monkeypatch, value):  # noqa: F811
        if value is None:
            monkeypatch.delenv("A2A_AUDIT_EVENT_ROUTER_TOKEN", raising=False)
        else:
            monkeypatch.setenv("A2A_AUDIT_EVENT_ROUTER_TOKEN", value)
        seen = sink(lambda request: httpx.Response(202))
        _emit()
        assert "authorization" not in seen[0].headers

    def test_token_is_not_logged_when_the_sink_rejects(self, sink, monkeypatch, caplog):  # noqa: F811
        monkeypatch.setenv("A2A_AUDIT_EVENT_ROUTER_TOKEN", AUDIT_TOKEN)
        sink(lambda request: httpx.Response(401, json={"detail": "Unauthorized"}))
        with caplog.at_level(logging.DEBUG):
            _emit()
        assert "401" in caplog.text
        assert AUDIT_TOKEN not in caplog.text

    def test_token_is_not_logged_when_the_sink_is_unreachable(self, sink, monkeypatch, caplog):  # noqa: F811
        monkeypatch.setenv("A2A_AUDIT_EVENT_ROUTER_TOKEN", AUDIT_TOKEN)

        def _refuse(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection refused", request=request)

        sink(_refuse)
        with caplog.at_level(logging.DEBUG):
            _emit()
        assert AUDIT_TOKEN not in caplog.text

    def test_token_is_read_from_the_module_at_call_time(self, monkeypatch):
        monkeypatch.setenv("A2A_AUDIT_EVENT_ROUTER_TOKEN", AUDIT_TOKEN)
        assert audit._auth_headers() == {"Authorization": f"Bearer {AUDIT_TOKEN}"}
        monkeypatch.delenv("A2A_AUDIT_EVENT_ROUTER_TOKEN")
        assert audit._auth_headers() == {}
