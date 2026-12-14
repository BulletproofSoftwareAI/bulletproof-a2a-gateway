"""``python -m src``: loads ./.env when present and binds HOST / PORT."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

import pytest

from tests.conftest import REPO_ROOT, TEST_REGISTRY

from src import __main__ as entry


# --- bind_address ---------------------------------------------------------


def test_bind_defaults_when_unset():
    assert entry.bind_address({}) == ("0.0.0.0", 8100)


def test_bind_defaults_when_blank():
    assert entry.bind_address({"HOST": " ", "PORT": ""}) == ("0.0.0.0", 8100)


def test_bind_honours_host_and_port():
    assert entry.bind_address({"HOST": "127.0.0.1", "PORT": "18999"}) == ("127.0.0.1", 18999)


@pytest.mark.parametrize("bad", ["abc", "0", "65536", "-1", "80.5"])
def test_bind_rejects_bad_port(bad):
    with pytest.raises(ValueError, match="PORT"):
        entry.bind_address({"PORT": bad})


# --- load_env_file --------------------------------------------------------


def test_missing_env_file_is_not_an_error(tmp_path):
    assert entry.load_env_file(tmp_path / ".env") is False


def test_env_file_loads_without_overriding_the_environment(tmp_path, monkeypatch):
    monkeypatch.delenv("A2A_TEST_FROM_FILE", raising=False)
    monkeypatch.setenv("A2A_TEST_ALREADY_SET", "from-environment")
    env_file = tmp_path / ".env"
    env_file.write_text("A2A_TEST_FROM_FILE=from-file\nA2A_TEST_ALREADY_SET=from-file\n")

    assert entry.load_env_file(env_file) is True
    assert os.environ["A2A_TEST_FROM_FILE"] == "from-file"
    assert os.environ["A2A_TEST_ALREADY_SET"] == "from-environment"


# --- main -----------------------------------------------------------------


def test_main_passes_host_and_port_from_env_file_to_uvicorn(tmp_path, monkeypatch):
    import uvicorn

    monkeypatch.delenv("HOST", raising=False)
    monkeypatch.delenv("PORT", raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text("HOST=127.0.0.1\nPORT=18765\n")
    calls = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: calls.append((app, kw)))

    assert entry.main(env_file=env_file) == 0
    assert calls == [("src.main:app", {"host": "127.0.0.1", "port": 18765})]


def test_main_refuses_a_bad_port(tmp_path, monkeypatch, capsys):
    import uvicorn

    monkeypatch.setenv("PORT", "not-a-port")
    monkeypatch.setattr(uvicorn, "run", lambda *a, **kw: pytest.fail("must not start"))

    assert entry.main(env_file=tmp_path / "absent.env") == 2
    assert "PORT must be an integer" in capsys.readouterr().err


# --- end to end: a real server started the way the README says -----------


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _get(url: str, headers=None):
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=2) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, None


def test_python_m_src_serves_with_settings_from_dotenv(tmp_path):
    port = _free_port()
    (tmp_path / ".env").write_text(
        "HOST=127.0.0.1\n"
        f"PORT={port}\n"
        "API_KEYS=entrypoint-test-key\n"
        "A2A_INVOKER_EXECUTOR=echo\n"
        f"A2A_REGISTRY_PATH={TEST_REGISTRY}\n"
        "A2A_AUDIT_EVENT_ROUTER_URL=http://127.0.0.1:1/events\n"
    )
    # Only what the interpreter needs; everything else must come from .env.
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "TMPDIR", "SYSTEMROOT")}
    env["PYTHONPATH"] = str(REPO_ROOT)
    proc = subprocess.Popen(
        [sys.executable, "-m", "src"],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    base = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 20
        status = None
        while time.monotonic() < deadline and proc.poll() is None:
            try:
                status, body = _get(f"{base}/health")
                break
            except (urllib.error.URLError, ConnectionError, OSError):
                time.sleep(0.2)
        assert status == 200, f"server did not come up; exit={proc.poll()}"
        assert body["status"] == "ok" and body["contract"] == "health/v1"

        assert _get(f"{base}/api/v1/agents")[0] == 401
        status, agents = _get(f"{base}/api/v1/agents", {"X-API-Key": "entrypoint-test-key"})
        assert status == 200
        assert agents
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
