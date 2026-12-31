"""Loader completion and invalidation must leave the live claim cache usable."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from concurrent.futures import Future
from typing import Any

import pytest
from coordination import claims_check_cache as cache


@pytest.fixture(autouse=True)
def _isolated_cache() -> Iterator[None]:
    cache.reset()
    yield
    cache.reset()


def test_already_failed_loader_can_be_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    # Future.add_done_callback invokes the callback inline when already done.
    # Detect lock re-entry before it can hang the process, then run the real callback.
    failed: Future[Any] = Future()
    failed.set_exception(RuntimeError("loader failed"))
    add_callback = failed.add_done_callback

    def register(callback: Callable[[Future[Any]], object]) -> None:
        assert not cache._lock.locked(), "synchronous cleanup would deadlock"
        add_callback(callback)

    monkeypatch.setattr(failed, "add_done_callback", register)
    with monkeypatch.context() as patch:
        patch.setattr(cache._pool, "submit", lambda *_args: failed)
        with pytest.raises(RuntimeError, match="loader failed"):
            cache.read("Tools", 12)

    monkeypatch.setattr(cache, "_loader", lambda *_args: {"held": True})
    assert cache.read("Tools", 12)["held"] is True


def test_invalidation_during_load_cannot_publish_old_result(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    def load(repo: str, issue: int) -> dict[str, bool]:
        nonlocal calls
        calls += 1
        if calls == 1:
            cache.invalidate(repo, issue)
            return {"held": False}
        return {"held": True}

    monkeypatch.setattr(cache, "_loader", load)
    with pytest.raises(cache.ClaimCheckUnavailable, match="invalidated"):
        cache.read("Tools", 12)
    assert cache.read("Tools", 12)["held"] is True
    assert cache.read("Tools", 12)["held"] is True
    assert calls == 2


def test_late_cleanup_keeps_the_replacement_load(monkeypatch: pytest.MonkeyPatch) -> None:
    first: Future[Any] = Future()
    next_load: Future[Any] = Future()
    pending = iter((first, next_load))
    monkeypatch.setattr(cache._pool, "submit", lambda *_args: next(pending))

    assert cache._shared_load("Tools", 12, "old") is first
    cache.invalidate("Tools", 12)
    assert cache._shared_load("Tools", 12, "new") is next_load
    first.set_exception(RuntimeError("late failure"))
    assert cache._shared_load("Tools", 12, "join") is next_load
    next_load.cancel()
