"""A renewed subscription must return to the board and reviewer pool without a restart."""

from __future__ import annotations

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from staff.review_metrics import unhealthy_providers

from staff import provider_auth_preflight as preflight
from staff import review, review_metrics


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
    delays = _run_until_sleep(monkeypatch, 4, evening=450)

    assert delays == [10, 300, 300, 150]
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


@pytest.mark.parametrize(("older", "newer"), [("expired", "ok"), ("ok", "expired")])
def test_slow_board_probe_cannot_reverse_newer_preflight(
    monkeypatch: pytest.MonkeyPatch, older: str, newer: str
) -> None:
    """The first board request and periodic bootstrap can both see a cold cache."""
    monkeypatch.setattr(preflight, "_cache", {"checked_at": None, "providers": {}})
    started = threading.Event()
    resume = threading.Event()

    def probe(machine: str) -> dict[str, Any]:
        if not started.is_set():
            started.set()
            assert resume.wait(timeout=5)
            return _report(older)
        return _report(newer)

    monkeypatch.setattr(preflight, "probe_local_provider_auth", probe)
    with ThreadPoolExecutor(max_workers=1) as pool:
        board = pool.submit(preflight.run_preflight_and_cache, "local")
        try:
            assert started.wait(timeout=5)
            assert preflight.run_preflight_and_cache("local") == _report(newer)
        finally:
            resume.set()
        assert board.result() == _report(newer)
    assert preflight.provider_auth_cache_snapshot() == _report(newer)


def test_failed_periodic_check_retries_even_if_last_report_was_healthy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(preflight, "_cache", _report("ok"))
    probe = Mock(side_effect=OSError("unavailable"))
    monkeypatch.setattr(preflight, "probe_local_provider_auth", probe)
    assert _run_until_sleep(monkeypatch, 5, evening=450) == [10, 300, 150, 300, 300]
    assert probe.call_count == 2
    assert preflight.provider_auth_cache_snapshot() == _report("ok")


def test_cold_bootstrap_retries_then_resumes_healthy_schedule(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(preflight, "_cache", {"checked_at": None, "providers": {}})
    probe = Mock(side_effect=[OSError("unavailable"), _report("ok")])
    monkeypatch.setattr(preflight, "probe_local_provider_auth", probe)
    assert _run_until_sleep(monkeypatch, 4, evening=450) == [10, 300, 300, 150]
    assert probe.call_count == 2
    assert preflight.provider_auth_cache_snapshot() == _report("ok")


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


@pytest.mark.parametrize("board_update", [None, "expired"])
def test_healthy_wait_notices_later_board_refusal(monkeypatch: pytest.MonkeyPatch, board_update: str | None) -> None:
    """A concurrent cold board read may finish after the periodic check starts sleeping."""
    monkeypatch.setattr(preflight, "_cache", {"checked_at": None, "providers": {}})
    monkeypatch.setattr(preflight, "_seconds_until_next_evening_pt", lambda: 14400)
    elapsed = 0.0
    calls: list[tuple[str, float]] = []

    def probe(machine: str) -> dict[str, Any]:
        calls.append((machine, elapsed))
        if machine == "board":
            return _report("expired")
        if len(calls) > 1:
            raise asyncio.CancelledError
        return _report("ok")

    async def sleep(seconds: float) -> None:
        nonlocal elapsed
        if board_update and len(calls) == 1:
            preflight.run_preflight_and_cache("board")
        elapsed += seconds
        assert elapsed <= 14410

    monkeypatch.setattr(preflight, "probe_local_provider_auth", probe)
    monkeypatch.setattr(preflight, "asyncio", SimpleNamespace(sleep=sleep, to_thread=asyncio.to_thread))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(preflight.periodic_provider_auth_evening_loop(lambda: "periodic"))

    assert calls[0] == ("periodic", 10)
    assert calls[-1] == ("periodic", 310 if board_update else 14410)


def test_reviewer_selection_tracks_expiry_and_verified_renewal(monkeypatch: pytest.MonkeyPatch) -> None:
    """A previously healthy seat can expire during the four-hour wait."""
    now = 1_800_000_000.0
    monkeypatch.setattr(preflight, "time", SimpleNamespace(time=lambda: now))
    monkeypatch.setattr(review_metrics, "_skip_counts", {"claude": 0})
    candidates = ["claude", "codex"]
    original = _report("ok")
    original["providers"]["claude"] = preflight._classify(
        "claude", True, "active", now + 310, None, has_refresh_token=True
    )
    monkeypatch.setattr(preflight, "_cache", original)
    probe = Mock(side_effect=[_report("expired"), _report("ok")])
    monkeypatch.setattr(preflight, "probe_local_provider_auth", probe)
    monkeypatch.setattr(preflight, "_seconds_until_next_evening_pt", lambda: 14400)
    selections = []

    async def sleep(seconds: float) -> None:
        nonlocal now
        now += seconds
        selections.append(review._fail_fast_unhealthy_providers(candidates))
        if len(selections) == 4:
            raise asyncio.CancelledError

    monkeypatch.setattr(preflight, "asyncio", SimpleNamespace(sleep=sleep, to_thread=asyncio.to_thread))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(preflight.periodic_provider_auth_evening_loop(lambda: "local"))

    assert selections == [
        (candidates, []),
        (["codex"], ["claude"]),
        (["codex"], ["claude"]),
        (candidates, []),
    ]
    assert probe.call_count == 2
    assert original["providers"]["claude"]["status"] == "ok"


@pytest.mark.parametrize("renewed", [True, False, None])
def test_one_unavailable_seat_does_not_reschedule_healthy_probes(
    monkeypatch: pytest.MonkeyPatch, renewed: bool | None
) -> None:
    """A five-minute recovery must neither recheck healthy seats nor postpone the full check."""
    initial = _report("expired")
    healthy = {"status": "ok", "detail": "original check"}
    initial["providers"]["codex"] = healthy
    monkeypatch.setattr(preflight, "_cache", initial)
    monkeypatch.setattr(preflight, "_PROBE_PROVIDERS", ("claude", "codex"))
    monkeypatch.setattr(preflight, "_skip_live_provider_auth_probe", lambda: False)
    monkeypatch.setattr(preflight, "oauth_expiry_epoch_for_provider", lambda _: None)
    monkeypatch.setattr(preflight, "oauth_last_refresh_epoch_for_provider", lambda _: None)
    monkeypatch.setattr(preflight, "oauth_has_refresh_token_for_provider", lambda _: False)
    monkeypatch.setattr("staff.credential_mirror_health.probe_credential_mirror_health", lambda: {})
    monkeypatch.setattr(preflight, "_seconds_until_next_evening_pt", lambda: 450)
    calls: list[tuple[str, float]] = []
    elapsed = 0.0
    monkeypatch.setattr(preflight, "monotonic", lambda: elapsed)

    def check(pid: str) -> tuple[bool, str]:
        calls.append((pid, elapsed))
        if renewed is None and elapsed == 310:
            raise OSError("provider unavailable")
        return pid == "codex" or bool(renewed), "checked"

    async def sleep(seconds: float) -> None:
        nonlocal elapsed
        if elapsed == 310:
            report = preflight.provider_auth_cache_snapshot()
            assert report["providers"]["codex"] == healthy
            assert report["providers"]["claude"]["status"] == ("ok" if renewed else "expired")
        if elapsed >= 460:
            raise asyncio.CancelledError
        elapsed += seconds

    monkeypatch.setattr(preflight, "provider_oauth_session_alive", check)
    monkeypatch.setattr(preflight, "asyncio", SimpleNamespace(sleep=sleep, to_thread=asyncio.to_thread))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(preflight.periodic_provider_auth_evening_loop(lambda: "local"))

    assert calls == [("claude", 310), ("claude", 460), ("codex", 460)]


@pytest.mark.parametrize("recovery_only", [False, True])
def test_unreadable_expiry_cannot_block_another_seats_renewal(
    monkeypatch: pytest.MonkeyPatch, recovery_only: bool
) -> None:
    """An out-of-range provider timestamp must not discard a peer's verified renewal."""
    initial = _report("expired")
    initial["providers"]["codex"] = {"status": "expired" if recovery_only else "ok"}
    monkeypatch.setattr(preflight, "_cache", initial)
    monkeypatch.setattr(preflight, "_PROBE_PROVIDERS", ("codex", "claude"))
    monkeypatch.setattr(preflight, "_skip_live_provider_auth_probe", lambda: False)
    monkeypatch.setattr(preflight, "provider_oauth_session_alive", lambda _: (True, "active"))
    monkeypatch.setattr(preflight, "oauth_expiry_epoch_for_provider", lambda pid: 1e30 if pid == "codex" else None)
    monkeypatch.setattr(preflight, "oauth_last_refresh_epoch_for_provider", lambda _: None)
    monkeypatch.setattr(preflight, "oauth_has_refresh_token_for_provider", lambda _: False)
    monkeypatch.setattr("staff.credential_mirror_health.probe_credential_mirror_health", lambda: {})
    monkeypatch.setattr(review_metrics, "_skip_counts", {"codex": 0})

    report = preflight.run_preflight_and_cache("local", recovery_only=recovery_only)

    assert unhealthy_providers(report) == {"codex"}
    assert review._fail_fast_unhealthy_providers(["codex", "claude"]) == (["claude"], ["codex"])
