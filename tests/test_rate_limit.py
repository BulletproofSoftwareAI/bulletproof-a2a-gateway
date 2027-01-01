"""Rate limiting, including that RATE_LIMIT_RPM is actually honoured."""

from __future__ import annotations

import importlib

import pytest
from fastapi import HTTPException

from tests.conftest import API_KEY, OTHER_KEY


def _invoke(client, caller="rl-caller", agent="test-standard", key=API_KEY):
    return client.post(
        f"/api/v1/agents/{agent}/invoke",
        json={"prompt": "hello", "caller_id": caller},
        headers={"X-API-Key": key},
    )


class TestRateLimitConfig:
    def test_env_var_sets_the_limit(self, monkeypatch):
        """Regression: RATE_LIMIT_RPM used to be documented but never read."""
        import src.rate_limiter as rl

        monkeypatch.setenv("RATE_LIMIT_RPM", "7")
        importlib.reload(rl)
        assert rl.rate_limiter.max_requests == 7

    def test_default_is_60(self, monkeypatch):
        import src.rate_limiter as rl

        monkeypatch.delenv("RATE_LIMIT_RPM", raising=False)
        importlib.reload(rl)
        assert rl.rate_limiter.max_requests == 60

    def test_non_numeric_falls_back_to_default(self, monkeypatch):
        import src.rate_limiter as rl

        monkeypatch.setenv("RATE_LIMIT_RPM", "not-a-number")
        importlib.reload(rl)
        assert rl.rate_limiter.max_requests == 60

    def test_zero_falls_back_to_default(self, monkeypatch):
        """A limit of 0 would lock everyone out; refuse it."""
        import src.rate_limiter as rl

        monkeypatch.setenv("RATE_LIMIT_RPM", "0")
        importlib.reload(rl)
        assert rl.rate_limiter.max_requests == 60

    @pytest.mark.parametrize("raw, expected", [(None, 35), ("", 35), ("0", 35), ("many", 35), ("40", 40), ("3", 3)])
    def test_key_limit_defaults_to_five_times_the_caller_limit(self, monkeypatch, raw, expected):
        import src.rate_limiter as rl

        monkeypatch.setenv("RATE_LIMIT_RPM", "7")
        if raw is None:
            monkeypatch.delenv("RATE_LIMIT_KEY_RPM", raising=False)
        else:
            monkeypatch.setenv("RATE_LIMIT_KEY_RPM", raw)
        importlib.reload(rl)
        assert rl.rate_limiter.max_requests_per_key == expected


class TestRateLimitEnforcement:
    def test_limit_is_enforced_at_the_configured_value(self, client):
        c = client(RATE_LIMIT_RPM="3")
        assert [_invoke(c).status_code for _ in range(3)] == [202, 202, 202]
        assert _invoke(c).status_code == 429

    def test_429_body_reports_the_limit(self, client):
        c = client(RATE_LIMIT_RPM="2")
        for _ in range(2):
            _invoke(c)
        r = _invoke(c)
        assert r.status_code == 429
        assert "2 requests" in r.json()["detail"]

    def test_limit_is_per_caller(self, client):
        c = client(RATE_LIMIT_RPM="2")
        for _ in range(2):
            assert _invoke(c, caller="caller-a").status_code == 202
        assert _invoke(c, caller="caller-a").status_code == 429
        # A different caller has its own budget.
        assert _invoke(c, caller="caller-b").status_code == 202

    def test_changing_caller_id_does_not_evade_the_limit(self, client):
        c = client(RATE_LIMIT_RPM="1")
        assert [_invoke(c, caller=f"caller-{i}").status_code for i in range(6)] == [202] * 5 + [429]
        # Another key has its own budget.
        assert _invoke(c, caller="caller-9", key=OTHER_KEY).status_code == 202


class TestSlidingWindow:
    def test_expired_timestamps_are_pruned(self, monkeypatch):
        import src.rate_limiter as rl

        limiter = rl.SlidingWindowRateLimiter(max_requests=2, window_seconds=60)
        now = [1000.0]
        monkeypatch.setattr(rl.time, "monotonic", lambda: now[0])

        limiter.check("c", "k")
        limiter.check("c", "k")
        # Advance past the window; the earlier entries must age out.
        now[0] += 61
        limiter.check("c", "k")
        assert len(limiter._callers.entries["c"]) == 1

    def test_callers_that_went_quiet_are_forgotten(self, monkeypatch):
        import src.rate_limiter as rl

        limiter = rl.SlidingWindowRateLimiter(max_requests=100, window_seconds=60)
        now = [1000.0]
        monkeypatch.setattr(rl.time, "monotonic", lambda: now[0])
        for i in range(50):
            limiter.check(f"c{i}", "k")
        now[0] += 61
        limiter.check("new", "k")
        assert list(limiter._callers.entries) == ["new"]

    def test_number_of_remembered_callers_is_capped(self, monkeypatch):
        import src.rate_limiter as rl

        monkeypatch.setattr(rl, "MAX_TRACKED", 3)
        limiter = rl.SlidingWindowRateLimiter(max_requests=100, window_seconds=60)
        for i in range(10):
            limiter.check(f"c{i}", "k")
        assert list(limiter._callers.entries) == ["c7", "c8", "c9"]

    def test_refused_request_leaves_no_entry(self):
        import src.rate_limiter as rl

        limiter = rl.SlidingWindowRateLimiter(max_requests=1, window_seconds=60, max_requests_per_key=1)
        limiter.check("a", "k")
        with pytest.raises(HTTPException):
            limiter.check("b", "k")
        assert list(limiter._callers.entries) == ["a"]
