"""TDD tests for backend/merge_shepherd_policy.py (RD#5312 slice).

Pins: budget growth INV-B1, contract validation (bool/NaN/inf/wrong-type),
terminal-PR skipping with fail-closed unknown states, page reuse keyed by
(head_sha, suite_id, cursor), stale-head and forged/drifted page rejection,
cursor-cycle detection, dedupe, and cap-truncation reporting (G2).
"""

from __future__ import annotations

import math
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "backend"))

import merge_shepherd_policy as msp  # noqa: E402

PER_PR = 20.0  # one existing check-runs fetch timeout, not a relayed latency


# ── Budget ────────────────────────────────────────────────────────────────


def test_budget_grows_with_backlog() -> None:
    assert msp.repo_budget(22, per_pr_sec=PER_PR).budget_sec >= 22 * PER_PR
    assert msp.repo_budget(22, per_pr_sec=PER_PR).budget_sec > msp.repo_budget(1, per_pr_sec=PER_PR).budget_sec


def test_flat_budget_violates_per_pr_floor() -> None:
    assert 90.0 / 22 < PER_PR  # legacy flat budget starves a 22-PR backlog


def test_budget_zero_backlog_is_base() -> None:
    result = msp.repo_budget(0, per_pr_sec=PER_PR)
    assert result.budget_sec == msp.DEFAULT_BASE_SEC
    assert result.truncated is False


def test_budget_capped_and_marked_truncated() -> None:
    result = msp.repo_budget(10_000, per_pr_sec=PER_PR, cap_sec=780.0)
    assert result.budget_sec == 780
    assert result.truncated is True
    assert result.uncapped_sec > result.budget_sec


@pytest.mark.parametrize("bad_n", [True, False, 1.5, "3", None, -1])
def test_budget_rejects_bad_count(bad_n: object) -> None:
    with pytest.raises((TypeError, ValueError)):
        msp.repo_budget(bad_n, per_pr_sec=PER_PR)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf, 0.0, -1.0, True, "20", None])
def test_budget_rejects_bad_per_pr(bad: object) -> None:
    with pytest.raises((TypeError, ValueError)):
        msp.repo_budget(3, per_pr_sec=bad)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"base_sec": -1.0},
        {"base_sec": math.nan},
        {"cap_sec": math.inf},
        {"cap_sec": 10.0, "base_sec": 90.0},  # cap below base
    ],
)
def test_budget_rejects_bad_base_or_cap(kwargs: dict) -> None:
    with pytest.raises((TypeError, ValueError)):
        msp.repo_budget(3, per_pr_sec=PER_PR, **kwargs)


# ── Terminal classification (fail-closed: unknown walks) ──────────────────


@pytest.mark.parametrize("state", ["draft", "hold", "changes_requested", "merge_state_blocked", "blocked"])
def test_skips_terminal_states(state: str) -> None:
    assert msp.is_terminal_state(state) is True
    assert msp.should_walk_pr({"number": 1, "state": state}) is False


def test_skips_draft_flag_and_changes_requested_review() -> None:
    assert msp.should_walk_pr({"number": 1, "draft": True}) is False
    assert msp.should_walk_pr({"number": 1, "review_decision": "CHANGES_REQUESTED"}) is False


@pytest.mark.parametrize("state", [None, "", "clean", "pending", "brand-new-state", 42, ["draft"]])
def test_walks_unknown_state(state: object) -> None:
    assert msp.should_walk_pr({"number": 1, "state": state}) is True


def test_walks_when_draft_flag_not_bool() -> None:
    assert msp.should_walk_pr({"number": 1, "draft": "yes"}) is True


# ── Page reuse ────────────────────────────────────────────────────────────


def test_reused_page_same_key_no_refetch() -> None:
    cache = msp.PageCache()
    calls = 0

    def fetch() -> dict:
        nonlocal calls
        calls += 1
        return {"page": [1, 2]}

    first = cache.get_or_fetch("abc", "suite-1", None, fetch)
    second = cache.get_or_fetch("abc", "suite-1", None, fetch)
    assert calls == 1
    assert first == second == {"page": [1, 2]}


def test_new_head_sha_never_reuses_old_page() -> None:
    cache = msp.PageCache()
    cache.get_or_fetch("old-sha", "suite-1", "c0", lambda: {"verdict": "old"})
    fresh = cache.get_or_fetch("new-sha", "suite-1", "c0", lambda: {"verdict": "new"})
    assert fresh == {"verdict": "new"}


def test_fetch_failure_after_sha_change_never_serves_stale() -> None:
    cache = msp.PageCache()
    cache.get_or_fetch("old-sha", "suite-1", "c0", lambda: {"verdict": "old"})

    def boom() -> dict:
        raise msp.PageFetchError("api down")

    with pytest.raises(msp.PageFetchError):
        cache.get_or_fetch("new-sha", "suite-1", "c0", boom)


def test_null_page_is_incomplete_never_empty_verdict() -> None:
    cache = msp.PageCache()
    with pytest.raises(msp.IncompletePageError):
        cache.get_or_fetch("sha", "suite-1", "c0", lambda: None)


def test_forged_cached_page_detected_by_hash() -> None:
    cache = msp.PageCache()
    page = cache.get_or_fetch("sha", "suite-1", "c0", lambda: {"verdict": "pass"})
    page["verdict"] = "forged"  # mutate the returned record
    with pytest.raises(msp.PageContentDriftError):
        cache.get_or_fetch("sha", "suite-1", "c0", lambda: {"verdict": "pass"})


def test_refetch_with_different_content_same_key_is_drift() -> None:
    cache = msp.PageCache()
    cache.get_or_fetch("sha", "suite-1", "c0", lambda: {"v": 1})
    with pytest.raises(msp.PageContentDriftError):
        cache.get_or_fetch("sha", "suite-1", "c0", lambda: {"v": 2}, refresh=True)


@pytest.mark.parametrize("bad_key", [("", "s", None), ("sha", "", None), (None, "s", None), ("sha", "s", 42)])
def test_page_cache_rejects_bad_key_parts(bad_key: tuple) -> None:
    cache = msp.PageCache()
    with pytest.raises((TypeError, ValueError)):
        cache.get_or_fetch(bad_key[0], bad_key[1], bad_key[2], lambda: {"v": 1})  # type: ignore[arg-type]


def test_cursor_cycle_detected() -> None:
    pages = {None: ({"v": 0}, "c1"), "c1": ({"v": 1}, "c1")}
    with pytest.raises(msp.PageCycleError):
        msp.walk_pages(lambda cursor: pages[cursor])


def test_walk_pages_iterates_until_no_next_cursor() -> None:
    pages = {None: ({"v": 0}, "c1"), "c1": ({"v": 1}, None)}
    assert msp.walk_pages(lambda cursor: pages[cursor]) == [{"v": 0}, {"v": 1}]


# ── Pass planning: dedupe + terminal skip + budget on live count ──────────


def test_plan_walks_dedupes_and_skips_terminal() -> None:
    prs = [
        {"number": 1, "state": "clean"},
        {"number": 1, "state": "clean"},
        {"number": 2, "draft": True},
        {"number": 3, "state": "mystery"},
    ]
    plan = msp.plan_walks(prs, per_pr_sec=PER_PR)
    assert [pr["number"] for pr in plan.live_prs] == [1, 3]
    assert [pr["number"] for pr in plan.skipped_prs] == [2]
    assert plan.budget.budget_sec >= 2 * PER_PR


def test_plan_walks_rejects_bad_pr_number() -> None:
    with pytest.raises((TypeError, ValueError)):
        msp.plan_walks([{"number": True, "state": "clean"}], per_pr_sec=PER_PR)
    with pytest.raises((TypeError, ValueError)):
        msp.plan_walks([{"number": "7", "state": "clean"}], per_pr_sec=PER_PR)


def test_terminal_pr_never_fetches_page() -> None:
    cache = msp.PageCache()
    calls = 0

    def fetch() -> dict:
        nonlocal calls
        calls += 1
        return {"v": 1}

    plan = msp.plan_walks([{"number": 2, "draft": True}, {"number": 1, "state": "clean"}], per_pr_sec=PER_PR)
    assert len(plan.live_prs) == 1
    for _live_pr in plan.live_prs:
        cache.get_or_fetch("sha", "suite-1", None, fetch)
    assert calls == 1
