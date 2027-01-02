"""What happens to a running agent command when the gateway is stopped (real processes).

SECURITY.md says it per signal; these tests start uvicorn and send the signals.
"""

import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
#: Long enough that a command that was not stopped is plainly still there.
COMMAND_S = 12


def _until(check, seconds=30):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(0.05)
    return False


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


@pytest.fixture
def start(tmp_path):
    """Start a gateway in a process group of its own with one command running."""
    started = []

    def _start(*options, seconds=COMMAND_S):
        script = tmp_path / "cmd.py"
        script.write_text(
            "import os, pathlib, sys, time\n"
            "d = pathlib.Path(sys.argv[1])\n"
            "(d / 'tmp').write_text(str(os.getpid()))\n"
            "(d / 'tmp').rename(d / 'pid')\n"
            "time.sleep(float(sys.argv[2]))\n"
            "(d / 'done').write_text('done')\n"
        )
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        env = {k: v for k, v in os.environ.items() if not k.startswith(("A2A_", "AAB_", "RATE_LIMIT"))}
        env.update(API_KEYS="test-key-stop", A2A_INVOKER_EXECUTOR="subprocess", A2A_INVOKER_TIMEOUT_S="60",
                   A2A_INVOKER_TEMPLATE=f"{sys.executable} {script} {tmp_path} {seconds}")
        with open(tmp_path / "gateway.log", "wb") as log:
            gateway = subprocess.Popen(
                [sys.executable, "-m", "uvicorn", "src.main:app", "--host", "127.0.0.1", "--port", str(port), *options],
                cwd=ROOT, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
        started.append(gateway)
        url = f"http://127.0.0.1:{port}"

        def up():
            assert gateway.poll() is None, (tmp_path / "gateway.log").read_text()
            try:
                return urllib.request.urlopen(f"{url}/health", timeout=2).status == 200
            except OSError:
                return False

        assert _until(up)
        urllib.request.urlopen(urllib.request.Request(
            f"{url}/api/v1/agents/example-reviewer/invoke", method="POST",
            data=json.dumps({"prompt": "p", "caller_id": "stop-test"}).encode(),
            headers={"X-API-Key": "test-key-stop", "Content-Type": "application/json"}), timeout=10).close()
        assert _until((tmp_path / "pid").exists)
        pid = int((tmp_path / "pid").read_text())
        started.append(pid)
        return gateway, pid

    yield _start
    for p in started:  # the gateway first, then its command
        if isinstance(p, int):
            if _alive(p):
                os.kill(p, signal.SIGKILL)
        else:
            if p.poll() is None:
                p.kill()
            p.wait()


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
def test_a_signal_to_the_group_stops_the_command_at_once(start, tmp_path, sig):
    """Ctrl-C in a terminal is a SIGINT to the group."""
    gateway, pid = start()
    os.killpg(gateway.pid, sig)
    assert _until(lambda: not _alive(pid), COMMAND_S / 2)
    gateway.wait(COMMAND_S / 2)
    assert not (tmp_path / "done").exists()


def test_sigterm_to_the_gateway_waits_for_the_command(start, tmp_path):
    gateway, _pid = start(seconds=4)
    gateway.send_signal(signal.SIGTERM)
    gateway.wait(30)
    assert (tmp_path / "done").exists()


@pytest.mark.parametrize("loop", ["asyncio", "auto"])
def test_sigterm_kills_the_command_when_the_graceful_timeout_runs_out(start, tmp_path, loop):
    gateway, pid = start("--timeout-graceful-shutdown", "1", "--loop", loop)
    gateway.send_signal(signal.SIGTERM)
    gateway.wait(COMMAND_S / 2)
    assert _until(lambda: not _alive(pid), 2)
    assert not (tmp_path / "done").exists()
