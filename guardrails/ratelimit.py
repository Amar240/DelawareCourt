"""Per-client sliding-window rate limiting, in-process.

PROTOTYPE: an in-memory dict guarded by one lock, scoped to a single process —
fine for a demo behind one uvicorn worker, and it resets on restart. A
deployment with multiple workers or processes needs a shared store (Redis, a
database) instead; nothing here pretends otherwise.

Exists mainly to protect the Bedrock embedding calls a burst of retrieval
queries would trigger — both the cost and the account's own throttling, which
`ingest.embedder` already backs off against per-request but was never meant to
absorb from an open HTTP endpoint.
"""

from __future__ import annotations

import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass

from .config import RATE_LIMIT_MAX_REQUESTS, RATE_LIMIT_WINDOW_SECONDS


@dataclass
class RateLimitResult:
    allowed: bool
    retry_after_seconds: float | None = None


class RateLimiter:
    """Sliding-window limiter: at most `max_requests` per `window_seconds`, per key."""

    def __init__(
        self,
        max_requests: int = RATE_LIMIT_MAX_REQUESTS,
        window_seconds: float = RATE_LIMIT_WINDOW_SECONDS,
        time_fn=time.monotonic,
    ) -> None:
        self._max_requests = max_requests
        self._window_seconds = window_seconds
        self._time_fn = time_fn
        self._hits: dict = defaultdict(deque)
        self._lock = threading.Lock()

    def check(self, key: str) -> RateLimitResult:
        """Record one request attempt for `key` and say whether it is allowed.

        A blocked attempt is not itself recorded as a hit — it should not
        count against the caller once they slow down.
        """
        now = self._time_fn()
        with self._lock:
            hits = self._hits[key]
            cutoff = now - self._window_seconds
            while hits and hits[0] <= cutoff:
                hits.popleft()

            if len(hits) >= self._max_requests:
                retry_after = hits[0] + self._window_seconds - now
                return RateLimitResult(
                    allowed=False, retry_after_seconds=max(retry_after, 0.0)
                )

            hits.append(now)
            return RateLimitResult(allowed=True)

    def reset(self, key: str | None = None) -> None:
        """Clear one key's window, or every key's when `key` is None. Test hook."""
        with self._lock:
            if key is None:
                self._hits.clear()
            else:
                self._hits.pop(key, None)


# Process-wide default instance, shared by the API layer unless a caller
# builds its own (as tests do, to avoid cross-test interference on a shared
# key).
default_limiter = RateLimiter()


def check_rate_limit(key: str) -> RateLimitResult:
    """`default_limiter.check(key)` — the module-level entry point the API uses."""
    return default_limiter.check(key)
