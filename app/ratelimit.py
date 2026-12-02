"""Small in-process failure limiter for login and setup endpoints.

This is deliberately not a distributed service. It protects a single-container
installation from casual password/token guessing without putting rate-limit
state on the playback path.
"""
from __future__ import annotations

import threading
import time
from collections import deque


class RateLimiter:
    def __init__(self):
        self._lock = threading.Lock()
        self._events: dict[str, deque[float]] = {}

    @staticmethod
    def _key(scope: str, identity: str) -> str:
        return f"{scope}:{identity}"

    def _prune(self, key: str, window: float, now: float) -> deque[float]:
        events = self._events.setdefault(key, deque())
        cutoff = now - max(1.0, float(window))
        while events and events[0] < cutoff:
            events.popleft()
        return events

    def retry_after(self, scope: str, identity: str, *, limit: int,
                    window: float) -> int:
        now = time.monotonic()
        with self._lock:
            events = self._prune(self._key(scope, identity), window, now)
            if len(events) < max(1, int(limit)):
                return 0
            return max(1, int(window - (now - events[0])) + 1)

    def failure(self, scope: str, identity: str, *, limit: int,
                window: float) -> int:
        now = time.monotonic()
        with self._lock:
            events = self._prune(self._key(scope, identity), window, now)
            events.append(now)
            if len(events) <= max(1, int(limit)):
                return 0
            return max(1, int(window - (now - events[0])) + 1)

    def clear(self, scope: str, identity: str) -> None:
        with self._lock:
            self._events.pop(self._key(scope, identity), None)
