from __future__ import annotations

import threading
import time
from typing import TYPE_CHECKING

import pytest
from filelock import Timeout

from documents import shared_lock as shared_lock_module
from documents.media_lock import media_lock
from documents.shared_lock import shared_lock

if TYPE_CHECKING:
    from pytest_mock import MockerFixture

    from paperless_testing.redis import FakeRedis


def _held_by_other_thread(name: str) -> bool:
    """Whether another thread fails to take the lock name right away."""
    result = {}

    def take() -> None:
        try:
            with shared_lock(name, timeout=0.05):
                result["held"] = False
        except Timeout:
            result["held"] = True

    thread = threading.Thread(target=take)
    thread.start()
    thread.join()
    return result["held"]


@pytest.mark.usefixtures("shared_nothing")
class TestSharedLock:
    def test_excludes_other_holders_and_is_reentrant(self):
        with shared_lock("media"):
            with shared_lock("media"):
                assert _held_by_other_thread("media")
            # Still held after the inner block
            assert _held_by_other_thread("media")
            assert not _held_by_other_thread("other")
        assert not _held_by_other_thread("media")

    def test_renews_while_held(
        self,
        shared_nothing: FakeRedis,
        mocker: MockerFixture,
    ):
        mocker.patch.object(shared_lock_module, "LEASE_SECONDS", 0.03)
        with shared_lock("media"):
            time.sleep(0.1)
        assert shared_nothing.renewals > 0

    def test_media_lock_uses_it(self):
        with media_lock():
            assert _held_by_other_thread("media")
        assert not _held_by_other_thread("media")
