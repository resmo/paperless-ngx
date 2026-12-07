"""An in-memory stand-in for the Redis client used for shared state."""

from __future__ import annotations

import threading
from collections import defaultdict


class FakeLock:
    def __init__(self, redis: FakeRedis, name: str, blocking_timeout: float | None):
        self._redis = redis
        self._lock = redis.locks[name]
        self._blocking_timeout = blocking_timeout

    def acquire(self) -> bool:
        if self._blocking_timeout is None:
            return self._lock.acquire()
        return self._lock.acquire(timeout=self._blocking_timeout)

    def reacquire(self) -> None:
        self._redis.renewals += 1

    def release(self) -> None:
        self._lock.release()


class FakeRedis:
    """Enough of a Redis client for shared locks and values."""

    def __init__(self) -> None:
        self.locks: defaultdict[str, threading.Lock] = defaultdict(threading.Lock)
        self.values: dict[str, str] = {}
        self.renewals = 0

    def lock(self, name: str, *, blocking_timeout: float | None, **kwargs) -> FakeLock:
        return FakeLock(self, name, blocking_timeout)

    def get(self, key: str) -> bytes | None:
        value = self.values.get(key)
        return None if value is None else value.encode()

    def set(self, key: str, value: str) -> None:
        self.values[key] = value
