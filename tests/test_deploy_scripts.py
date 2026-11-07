"""Run the bats-free shell tests for the deploy/ scripts as part of the suite."""

from __future__ import annotations

import shutil
import subprocess

import pytest

from tests.conftest import REPO_ROOT


@pytest.mark.skipif(shutil.which("curl") is None, reason="gateway-health.sh probes with curl")
def test_gateway_health_logs_the_real_restart_exit_code():
    result = subprocess.run(
        ["bash", str(REPO_ROOT / "tests" / "deploy" / "test-gateway-health.sh")],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "0 failed" in result.stdout


def test_run_gateway_env_file_mode_check_works_on_gnu_and_bsd_stat():
    result = subprocess.run(
        ["bash", str(REPO_ROOT / "tests" / "deploy" / "test-run-gateway.sh")],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "0 failed" in result.stdout
