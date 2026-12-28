"""A renewed subscription must return to the board and reviewer pool without a restart."""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from staff.review_metrics import unhealthy_providers

from staff import provider_auth_preflight as preflight


def _report(status: str) -> dict[str, Any]:
    return {"checked_at": "2026-01-01T00:00:00Z", "machine": "local", "providers": {"claude": {"status": status}}}


@pytest.mark.parametrize("status", ["expired", "stale", "expiring"])
def test_cached_refusal_rechecked_before_next_keepalive(monkeypatch: pytest.MonkeyPatch, status: str) -> None:
    monkeypatch.setattr(preflight, "_cache", _report(status))
    assert unhealthy_providers(preflight.provider_auth_cache_snapshot()) == {"claude"}
    caller = threading.get_ident()
    workers = []

    def renewed(machine: str) -> dict[str, Any]:
        workers.append((machine, threading.get_ident()))
        return _report("ok")

    monkeypatch.setattr(preflight, "probe_local_provider_auth", renewed)
    delays = _run_until_sleep(monkeypatch, 3)

    assert delays == [10, 300, 14400]
    assert len(workers) == 1 and workers[0][0] == "local" and workers[0][1] != caller
    assert not unhealthy_providers(preflight.provider_auth_cache_snapshot())


def test_failed_recheck_preserves_refusal_and_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(preflight, "_cache", _report("expired"))
    probe = Mock(side_effect=[OSError("unavailable"), _report("ok")])
    monkeypatch.setattr(preflight, "probe_local_provider_auth", probe)
    delays = _run_until_sleep(monkeypatch, 3)
    assert delays == [10, 300, 300]
    assert unhealthy_providers(preflight.provider_auth_cache_snapshot()) == {"claude"}
    assert probe.call_count == 1


def test_evening_probe_still_takes_precedence(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(preflight, "_cache", _report("expired"))
    assert _run_until_sleep(monkeypatch, 2, evening=70) == [10, 70]


def _run_until_sleep(monkeypatch: pytest.MonkeyPatch, count: int, *, evening: float = 14400) -> list[float]:
    delays: list[float] = []

    async def sleep(seconds: float) -> None:
        delays.append(seconds)
        if len(delays) == count:
            raise asyncio.CancelledError

    monkeypatch.setattr(preflight, "_seconds_until_next_evening_pt", lambda: evening)
    monkeypatch.setattr(preflight, "asyncio", SimpleNamespace(sleep=sleep, to_thread=asyncio.to_thread))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(preflight.periodic_provider_auth_evening_loop(lambda: "local"))
    return delays
