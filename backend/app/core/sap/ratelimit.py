"""A small in-process sliding-window rate limiter for the PUBLIC gateway endpoints.

No rate-limiting mechanism existed in the application and none may be introduced as an external service, so this is deliberately minimal:
per-process memory, keyed by client address. LIMITS (documented, not hidden): with several worker processes each has its own counters (the
effective limit is `limit x workers`), and behind a reverse proxy the client address is the proxy's unless the deployment forwards it. It
bounds abuse of the unauthenticated endpoints; it is not a substitute for network-level protection."""
import threading
import time
from collections import deque


class SlidingWindowLimiter:
    def __init__(self, max_keys: int = 10_000) -> None:
        self._hits: dict[str, deque] = {}
        self._lock = threading.Lock()
        self._max_keys = max_keys

    def allow(self, key: str, limit: int, window_seconds: float = 60.0) -> bool:
        if limit <= 0:
            return True
        t = time.monotonic()
        with self._lock:
            if len(self._hits) > self._max_keys:                 # bound memory: drop idle keys, then (worst case) everything
                for k in [k for k, d in self._hits.items() if not d or t - d[-1] > window_seconds]:
                    del self._hits[k]
                if len(self._hits) > self._max_keys:
                    self._hits.clear()
            d = self._hits.setdefault(key, deque())
            while d and t - d[0] > window_seconds:
                d.popleft()
            if len(d) >= limit:
                return False
            d.append(t)
            return True

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


public_limiter = SlidingWindowLimiter()
