"""
Locks held across all instances through Redis, for PAPERLESS_SHARED_NOTHING,
where instances have no file system to hold a FileLock in.
"""

from __future__ import annotations

import logging
import threading
from contextlib import contextmanager
from functools import cache
from typing import TYPE_CHECKING

from django.conf import settings
from filelock import Timeout
from redis import Redis
from redis.exceptions import LockError

if TYPE_CHECKING:
    from collections.abc import Iterator

logger = logging.getLogger("paperless.shared_lock")

# A lock expires this long after its holder stopped renewing it, for example
# because the process was killed
LEASE_SECONDS = 60

_held = threading.local()


@cache
def redis_client() -> Redis:
    return Redis.from_url(settings._CHANNELS_REDIS_URL)


@contextmanager
def shared_lock(name: str, timeout: float = -1) -> Iterator[None]:
    """
    Hold the lock name across all instances for the block. Like a FileLock it
    is reentrant within a thread and raises filelock.Timeout after timeout
    seconds; a negative timeout waits forever.
    """
    counts = _held.__dict__.setdefault("counts", {})
    if counts.get(name):
        counts[name] += 1
        try:
            yield
        finally:
            counts[name] -= 1
        return

    # Not thread local: the renewing thread uses the token of this one
    lock = redis_client().lock(
        f"{settings._REDIS_KEY_PREFIX}paperless:lock:{name}",
        timeout=LEASE_SECONDS,
        blocking_timeout=None if timeout < 0 else timeout,
        thread_local=False,
    )
    if not lock.acquire():
        raise Timeout(name)
    stop = threading.Event()

    def renew() -> None:
        while not stop.wait(LEASE_SECONDS / 3):
            try:
                lock.reacquire()
            except Exception:
                logger.exception(f"Could not renew the shared lock {name}")

    renewer = threading.Thread(target=renew, name=f"renew {name} lock", daemon=True)
    renewer.start()
    counts[name] = 1
    try:
        yield
    finally:
        counts[name] = 0
        stop.set()
        renewer.join()
        try:
            lock.release()
        except LockError:
            logger.warning(f"The shared lock {name} expired before it was released")
