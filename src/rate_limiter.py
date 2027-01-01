"""In-memory sliding window rate limiter.

Each request counts twice: against the API key it was sent with, and against
the ``caller_id`` it names. The caller chooses ``caller_id`` and nothing
verifies it, so only the key's limit holds against a caller that changes it.

``RATE_LIMIT_RPM`` (requests per minute, default 60) is the limit per
``caller_id``; ``RATE_LIMIT_KEY_RPM`` is the limit per API key and defaults to
five times ``RATE_LIMIT_RPM`` (300), so that callers can share a key. Because the window is in-process, the limits apply per
gateway worker — run a single worker, or put a shared limiter in front, if you
need a cluster-wide guarantee.
"""

import os
import time
from collections import OrderedDict, deque
from typing import Deque, Optional

from fastapi import HTTPException, status

from .log_safety import get_logger

# One-line records: see src/log_safety.py.
logger = get_logger(__name__)

DEFAULT_RATE_LIMIT_RPM = 60
#: Without a limit per API key, a key gets this many times the limit per caller_id.
KEY_LIMIT_FACTOR = 5


#: Most callers (and most keys) remembered at once; the least recently seen goes first.
MAX_TRACKED = 10_000


class _Window:
    """Request times per name, least recently seen name first."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.entries: "OrderedDict[str, Deque[float]]" = OrderedDict()

    def prune(self, cutoff: float) -> None:
        """Forget every name with no request since ``cutoff``."""
        while self.entries:
            name = next(iter(self.entries))
            if self.entries[name][-1] > cutoff:
                break
            del self.entries[name]

    def is_full(self, name: str, cutoff: float) -> bool:
        times = self.entries.get(name)
        if times is None:
            return False
        while times and times[0] <= cutoff:
            times.popleft()
        return len(times) >= self.limit

    def record(self, name: str, now: float) -> None:
        self.entries.setdefault(name, deque()).append(now)
        self.entries.move_to_end(name)
        while len(self.entries) > MAX_TRACKED:
            self.entries.popitem(last=False)


class SlidingWindowRateLimiter:
    """Rate limiter using sliding windows of timestamps per caller and per API key."""

    def __init__(
        self,
        max_requests: int = 60,
        window_seconds: int = 60,
        max_requests_per_key: Optional[int] = None,
    ) -> None:
        self.max_requests = max_requests
        self.max_requests_per_key = (
            max_requests * KEY_LIMIT_FACTOR if max_requests_per_key is None else max_requests_per_key
        )
        self.window_seconds = window_seconds
        self._callers = _Window(self.max_requests)
        self._keys = _Window(self.max_requests_per_key)

    def check(self, caller_id: str, api_key: str) -> None:
        """Count one request, or raise HTTPException(429) when a limit is reached.

        A refused request is counted against neither limit.
        """
        now = time.monotonic()
        cutoff = now - self.window_seconds
        used = ((self._keys, api_key, " for this API key"), (self._callers, caller_id, ""))
        for window, name, scope in used:
            window.prune(cutoff)
            if window.is_full(name, cutoff):
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail=(
                        f"Rate limit exceeded{scope}: {window.limit} requests "
                        f"per {self.window_seconds}s"
                    ),
                )
        for window, name, _ in used:
            window.record(name, now)


def _limit_from_env(name: str, default: int) -> int:
    raw = os.environ.get(name) or str(default)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        logger.warning("%s=%r is not an integer; using %d", name, raw, default)
        return default
    if value < 1:
        logger.warning("%s=%r must be >= 1; using %d", name, raw, default)
        return default
    return value


def rate_limit_rpm() -> int:
    """Read the per-caller requests-per-minute limit from the environment."""
    return _limit_from_env("RATE_LIMIT_RPM", DEFAULT_RATE_LIMIT_RPM)


def rate_limit_key_rpm() -> int:
    """Read the per-API-key limit; without one it is five times the per-caller limit."""
    return _limit_from_env("RATE_LIMIT_KEY_RPM", rate_limit_rpm() * KEY_LIMIT_FACTOR)


# Singleton instance — limits driven by RATE_LIMIT_RPM and RATE_LIMIT_KEY_RPM.
rate_limiter = SlidingWindowRateLimiter(
    max_requests=rate_limit_rpm(),
    window_seconds=60,
    max_requests_per_key=rate_limit_key_rpm(),
)
