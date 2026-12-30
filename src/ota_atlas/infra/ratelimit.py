"""Token-bucket style per-host rate limiter (thread-safe, monotonic clock)."""

from __future__ import annotations

import random
import threading
import time
from collections.abc import Callable


class RateLimiter:
    """Reserve a time slot per key so concurrent callers are spaced out.

    The first call for a key does not sleep. Every reservation pushes the next
    allowed slot forward by ``min_interval * (1 + jitter)``.
    """

    def __init__(
        self,
        jitter: float = 0.3,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._jitter = max(0.0, jitter)
        self._clock = clock
        self._sleep = sleep
        self._next: dict[str, float] = {}
        self._lock = threading.Lock()

    def wait(self, key: str, min_interval: float) -> float:
        """Block until the reserved slot for ``key``; return the slept seconds."""
        if min_interval <= 0:
            return 0.0
        with self._lock:
            now = self._clock()
            slot = max(now, self._next.get(key, 0.0))
            delay = slot - now
            jittered = min_interval * (1.0 + random.uniform(0.0, self._jitter))
            self._next[key] = slot + jittered
        if delay > 0:
            self._sleep(delay)
        return delay

    def reset(self) -> None:
        with self._lock:
            self._next.clear()
