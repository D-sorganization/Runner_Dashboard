"""#4702: the job-board issue listing is cached, budget-bounded and non-authorising.

The first section pins the guards on the shared cache itself — a second copy of the
pattern dropped two of them in review — and the second pins what the job board does
with them.
"""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest
from coordination import gh_cli, issue_list_cache
from coordination import jobs as jobs_mod
from coordination import single_flight_cache as sfc


class _Clock:
    """Manual monotonic clock: ``now`` for ordinary steps, ``script`` for one call."""

    def __init__(self, now: float = 0.0) -> None:
        self.now = float(now)
        self._script: list[float] | None = None
        self._index = 0

    def script(self, *values: float) -> None:
        self._script = [float(value) for value in values]
        self._index = 0

    def __call__(self) -> float:
        if self._script is None:
            return self.now
        value = self._script[min(self._index, len(self._script) - 1)]
        self._index += 1
        return value


_SEQ = 0


def _cache(clock: _Clock, *, max_workers: int = 2) -> sfc.SingleFlightCache:
    global _SEQ
    _SEQ += 1
    return sfc.SingleFlightCache(name=f"sfc-test-{_SEQ}", max_workers=max_workers, clock=clock)


def _fallback_after_blocked_refresh(
    cache: sfc.SingleFlightCache,
    clock: _Clock,
    *,
    now: float,
    ttl: float,
    max_stale: float | None,
) -> sfc.ReadResult:
    """Prime a value, age the clock, then race a stalled refresh against a giving-up read."""
    clock.now = 0.0
    cache.read("k", lambda: "v1", ttl_seconds=ttl, budget_seconds=5.0)
    clock.now = float(now)
    gate = threading.Event()

    def slow() -> str:
        gate.wait(timeout=5.0)
        return "v2"

    holder = threading.Thread(target=lambda: cache.read("k", slow, ttl_seconds=ttl, budget_seconds=0.05))
    holder.start()
    result = cache.read("k", slow, ttl_seconds=ttl, budget_seconds=0.05, max_stale_seconds=max_stale)
    gate.set()
    holder.join(timeout=5.0)
    return result


def test_fresh_hit_calls_the_loader_once() -> None:
    cache = _cache(_Clock())
    calls: list[int] = []

    def loader() -> str:
        calls.append(1)
        return "v1"

    first = cache.read("k", loader, ttl_seconds=10.0, budget_seconds=5.0)
    second = cache.read("k", loader, ttl_seconds=10.0, budget_seconds=5.0)

    assert first.fresh and second.fresh
    assert first.value == second.value == "v1"
    assert len(calls) == 1


def test_concurrent_misses_coalesce_into_one_loader_call() -> None:
    cache = _cache(_Clock(), max_workers=4)
    gate = threading.Event()
    started = threading.Event()
    calls: list[int] = []
    guard = threading.Lock()
    results: list[sfc.ReadResult] = []

    def loader() -> str:
        with guard:
            calls.append(1)
        started.set()
        gate.wait(timeout=5.0)
        return "v1"

    def reader() -> None:
        results.append(cache.read("k", loader, ttl_seconds=10.0, budget_seconds=5.0))

    threads = [threading.Thread(target=reader) for _ in range(8)]
    for one in threads:
        one.start()
    assert started.wait(timeout=2.0)
    gate.set()
    for one in threads:
        one.join(timeout=5.0)

    assert len(calls) == 1
    assert len(results) == 8
    assert all(one.fresh and one.value == "v1" for one in results)


def test_fresh_entry_is_not_refetched_when_the_inflight_future_already_drained() -> None:
    """A reader past the TTL probe must not submit a second upstream call.

    The done callback removes a finished future from the in-flight map, so without
    the re-check a caller that missed the TTL probe by one lock acquisition pays for
    the fetch again — the exact cost this cache exists to remove. The clock is
    scripted so the probe sees an expired entry and the re-check sees a fresh one.
    """

    def boom() -> str:  # pragma: no cover - reaching this is the failure
        raise AssertionError("loader must not run again for a fresh cached entry")

    clock = _Clock()
    cache = _cache(clock)
    assert cache.read("k", lambda: "v1", ttl_seconds=10.0, budget_seconds=5.0).fresh

    clock.script(0.0, 100.0, 0.0, 0.0)
    result = cache.read("k", boom, ttl_seconds=10.0, budget_seconds=5.0)

    assert result.fresh
    assert result.value == "v1"


def test_reset_during_an_inflight_load_cannot_resurrect_the_old_value() -> None:
    clock = _Clock()
    cache = _cache(clock)
    gate = threading.Event()
    started = threading.Event()
    calls: list[int] = []
    outcome: list[sfc.ReadResult] = []

    def slow_loader() -> str:
        calls.append(1)
        started.set()
        gate.wait(timeout=5.0)
        return "v1"

    worker = threading.Thread(
        target=lambda: outcome.append(cache.read("k", slow_loader, ttl_seconds=10.0, budget_seconds=5.0))
    )
    worker.start()
    assert started.wait(timeout=2.0)

    cache.reset()
    gate.set()
    worker.join(timeout=5.0)

    assert outcome[0].status == sfc.EMPTY
    assert outcome[0].reason == sfc.INVALIDATED

    def reload() -> str:
        calls.append(2)
        return "v2"

    assert cache.read("k", reload, ttl_seconds=10.0, budget_seconds=5.0).value == "v2"
    assert calls == [1, 2]


def test_loader_failure_falls_back_to_the_last_known_value() -> None:
    cache = _cache(_Clock())
    cache.read("k", lambda: "v1", ttl_seconds=0.0, budget_seconds=5.0)

    def broken() -> str:
        raise RuntimeError("gh api exploded")

    result = cache.read("k", broken, ttl_seconds=0.0, budget_seconds=5.0)

    assert (result.status, result.reason, result.value) == (sfc.STALE, sfc.ERROR, "v1")


def test_budget_miss_without_any_cached_value_is_empty() -> None:
    cache = _cache(_Clock())
    gate = threading.Event()

    def slow() -> str:
        gate.wait(timeout=5.0)
        return "v1"

    try:
        result = cache.read("k", slow, ttl_seconds=10.0, budget_seconds=0.0)
        assert (result.status, result.reason, result.value) == (sfc.EMPTY, sfc.BUDGET, None)
    finally:
        gate.set()


def test_budget_miss_with_a_cached_value_is_stale() -> None:
    clock = _Clock()
    cache = _cache(clock, max_workers=4)
    result = _fallback_after_blocked_refresh(cache, clock, now=1.0, ttl=0.0, max_stale=None)
    assert (result.status, result.reason, result.value) == (sfc.STALE, sfc.BUDGET, "v1")


def test_ancient_entry_is_refused_beyond_the_stale_bound() -> None:
    """An unbounded fallback would offer a hours-old board as live work."""
    clock = _Clock()
    cache = _cache(clock, max_workers=4)
    result = _fallback_after_blocked_refresh(cache, clock, now=400.0, ttl=10.0, max_stale=60.0)
    assert (result.status, result.reason, result.value) == (sfc.EMPTY, sfc.TOO_OLD, None)


def test_recent_entry_is_served_inside_the_stale_bound() -> None:
    clock = _Clock()
    cache = _cache(clock, max_workers=4)
    result = _fallback_after_blocked_refresh(cache, clock, now=30.0, ttl=10.0, max_stale=60.0)
    assert (result.status, result.value) == (sfc.STALE, "v1")


def test_constructing_a_cache_starts_no_threads() -> None:
    """Building the cache must not leave a live pool in every process that imports it."""
    name = "sfc-test-lazy"
    cache = sfc.SingleFlightCache(name=name, max_workers=2, clock=_Clock())
    assert _pool_threads(name) == []

    cache.read("k", lambda: "v1", ttl_seconds=10.0, budget_seconds=5.0)
    assert _pool_threads(name) != []


def _pool_threads(prefix: str) -> list[str]:
    return [one.name for one in threading.enumerate() if one.name.startswith(prefix)]


def _issue(number: int) -> dict[str, Any]:
    return {
        "number": number,
        "title": f"issue {number}",
        "labels": [],
        "created_at": "2026-01-01T00:00:00Z",
        "html_url": f"https://example.test/{number}",
        "updated_at": "2026-01-01T00:00:00Z",
    }


def _slow_listing(gate: threading.Event, number: int):
    def slow(_path: str) -> list[Any]:
        gate.wait(5)
        return [_issue(number)]

    return slow


@pytest.fixture(autouse=True)
def _reset_issue_list_cache() -> None:
    issue_list_cache.reset()
    yield
    issue_list_cache.reset()


def test_candidates_reuse_cached_issue_list(monkeypatch: pytest.MonkeyPatch) -> None:
    """A second job-board listing must not re-fetch the open-issues list from GitHub."""
    calls: list[str] = []

    def fake_paginate(path: str) -> list[Any]:
        calls.append(path)
        return [_issue(1)]

    monkeypatch.setattr(gh_cli, "gh_api_json_all", fake_paginate)

    first, complete_first = jobs_mod._candidates("Tools", [])
    second, complete_second = jobs_mod._candidates("Tools", [])

    assert complete_first is True
    assert complete_second is True
    assert first == second
    assert len(calls) == 1


def test_candidates_serve_stale_cache_when_fetch_misses_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(issue_list_cache, "_ttl_seconds", lambda: 0.0)
    monkeypatch.setattr(issue_list_cache, "_budget_seconds", lambda: 0.05)
    monkeypatch.setattr(gh_cli, "gh_api_json_all", lambda path: [_issue(1)])
    assert jobs_mod._candidates("Tools", []) == ([_issue(1)], True)

    gate = threading.Event()
    monkeypatch.setattr(gh_cli, "gh_api_json_all", _slow_listing(gate, 2))
    started = time.monotonic()
    try:
        issues, complete = jobs_mod._candidates("Tools", [])
    finally:
        gate.set()

    assert time.monotonic() - started < 0.5
    assert complete is False
    assert issues == [_issue(1)]


def test_candidates_bound_the_fetch_by_the_remaining_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fetch must stop at the board's remaining time, not the cache default.

    ``COORDINATION_TIMEOUT`` is 4.0s and the route grants ``list_jobs`` 3.5s, so a
    cache allowed to wait on its own fixed budget can overrun the route and answer
    503 instead of a degraded board.
    """
    monkeypatch.setattr(issue_list_cache, "_ttl_seconds", lambda: 0.0)
    monkeypatch.setattr(issue_list_cache, "_budget_seconds", lambda: 30.0)
    gate = threading.Event()
    monkeypatch.setattr(gh_cli, "gh_api_json_all", _slow_listing(gate, 1))

    started = time.monotonic()
    try:
        issues, complete = jobs_mod._candidates("Tools", [], time.monotonic() + 0.1)
    finally:
        gate.set()

    assert complete is False
    assert issues == []
    assert time.monotonic() - started < 1.0


def test_a_generous_deadline_still_respects_the_configured_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """Slack in the deadline must not let the listing eat the whole response.

    The bound is min(caller's time left, configured budget): the route's claim checks
    need the difference, so a long deadline cannot convert this fetch into a stall.
    """
    monkeypatch.setattr(issue_list_cache, "_ttl_seconds", lambda: 0.0)
    monkeypatch.setattr(issue_list_cache, "_budget_seconds", lambda: 0.05)
    gate = threading.Event()
    monkeypatch.setattr(gh_cli, "gh_api_json_all", _slow_listing(gate, 1))

    started = time.monotonic()
    try:
        issues, complete = jobs_mod._candidates("Tools", [], time.monotonic() + 5.0)
    finally:
        gate.set()

    assert complete is False
    assert issues == []
    assert time.monotonic() - started < 1.0


def test_candidates_answer_from_cache_after_the_deadline_passed(monkeypatch: pytest.MonkeyPatch) -> None:
    """A warm listing still serves a board past the deadline; only a fetch is bounded."""
    monkeypatch.setattr(issue_list_cache, "_ttl_seconds", lambda: 60.0)
    monkeypatch.setattr(gh_cli, "gh_api_json_all", lambda path: [_issue(1)])
    jobs_mod._candidates("Tools", [])

    def exploding(_path: str) -> list[Any]:  # pragma: no cover - must not be reached
        raise AssertionError("a fresh cache entry must not trigger a fetch")

    monkeypatch.setattr(gh_cli, "gh_api_json_all", exploding)
    issues, complete = jobs_mod._candidates("Tools", [], time.monotonic() - 1.0)

    assert complete is True
    assert issues == [_issue(1)]


def test_candidates_drop_a_listing_older_than_the_stale_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(issue_list_cache, "_ttl_seconds", lambda: 0.0)
    monkeypatch.setattr(issue_list_cache, "_budget_seconds", lambda: 0.05)
    monkeypatch.setattr(gh_cli, "gh_api_json_all", lambda path: [_issue(1)])
    jobs_mod._candidates("Tools", [])
    monkeypatch.setattr(issue_list_cache, "_max_stale_seconds", lambda: 0.0)

    gate = threading.Event()
    monkeypatch.setattr(gh_cli, "gh_api_json_all", _slow_listing(gate, 2))
    try:
        issues, complete = jobs_mod._candidates("Tools", [], time.monotonic() + 5.0)
    finally:
        gate.set()

    assert complete is False
    assert issues == []


def test_list_jobs_marks_incomplete_when_issue_list_served_stale(monkeypatch: pytest.MonkeyPatch) -> None:
    """``list_jobs`` reports ``complete=False`` (not an empty board) on a stale issue list."""
    monkeypatch.setattr(issue_list_cache, "_ttl_seconds", lambda: 0.0)
    monkeypatch.setattr(issue_list_cache, "_budget_seconds", lambda: 0.05)
    monkeypatch.setattr(jobs_mod, "_safe_top_priorities", lambda _limit: ([], []))
    monkeypatch.setattr(jobs_mod, "repo_schedule_holds", lambda _repo: ([], True))
    monkeypatch.setattr(jobs_mod, "_closing_pr", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(jobs_mod.claims_mod, "check", lambda _repo, _n: {"available": True, "held": False})

    monkeypatch.setattr(gh_cli, "gh_api_json_all", lambda path: [_issue(1)])
    jobs_mod.list_jobs(repo="Tools", limit=10, include_excluded=False)

    gate = threading.Event()
    monkeypatch.setattr(gh_cli, "gh_api_json_all", _slow_listing(gate, 2))
    try:
        result = jobs_mod.list_jobs(repo="Tools", limit=10, include_excluded=False)
    finally:
        gate.set()

    assert result["complete"] is False
    assert [job["issue"] for job in result["jobs"]] == [1]
    assert any("cache" in warning or "budget" in warning for warning in result["warnings"])


def test_claim_path_never_consults_the_issue_list_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """Caching the board must not put a cached listing in the claim decision path.

    ``_assert_claimable`` re-fetches the issue and re-checks the lease uncached, so a
    stale or empty listing can omit work but can never authorise it.
    """

    def guarded(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("a cached listing must never be consulted to allow a claim")

    monkeypatch.setattr(issue_list_cache, "read", guarded)
    monkeypatch.setattr(jobs_mod, "_fetch_open_issue", lambda _repo, issue: {"number": issue, "labels": []})
    monkeypatch.setattr(jobs_mod, "repo_schedule_holds", lambda _repo: ([], True))
    monkeypatch.setattr(jobs_mod, "_closing_pr", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(jobs_mod.claims_mod, "check", lambda _repo, _num: {"available": True, "held": False})
    monkeypatch.setattr(jobs_mod, "check_launch_allowed", lambda _repo, _num: SimpleNamespace(allowed=True, reason=""))

    jobs_mod._assert_claimable("Tools", 5)
