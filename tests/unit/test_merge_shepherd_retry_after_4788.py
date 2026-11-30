"""RD#4788: shepherd fetch resilience and hold-independent disarm revalidation.

1. **A 429 that names its own wait is weather.** #4547 excluded every 429 from the
   retryable class because a bare rate limit means "stop hammering this installation",
   and that stays true. GitHub's secondary rate limits carry ``Retry-After``; treating
   ``Retry-After: 30`` as fatal throws away a repo whose queue was already read.
2. **Pagination must survive a blip mid-connection.** A 502/504 on page 2 of
   ``armedPullRequests`` discarded every page already collected and re-paid the whole
   snapshot — ~50 s per read on UpstreamDrift (#4547).
3. **Disarm revalidation must not become hold-sensitive.** ``plan_repo_disarms`` applies
   hub holds to *arming* only, so a hold never makes a planned disarm unexecutable. If
   that flips, ``_revalidate_disarm`` would refuse the very disarms a hold caused — the
   #4251 class: armed PRs staying armed. Pinned here because the #4788 brief assumed the
   opposite (see the PR body).
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
for _p in (str(_REPO_ROOT / "backend"), str(_REPO_ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import merge_shepherd_pass as msp  # noqa: E402
from coordination.merge_shepherd_pass import (  # noqa: E402
    RETRY_AFTER_CAP_SEC,
    is_retryable_fetch_error,
    plan_repo_disarms,
    retry_after_seconds,
    run_merge_shepherd_pass,
)

from tests.unit.test_merge_shepherd_disarm_revalidate_4251 import _suppression_node  # noqa: E402
from tests.unit.test_merge_shepherd_fetch_retry_4547 import _config  # noqa: E402
from tests.unit.test_merge_shepherd_pass import _EMPTY_REPO_PAYLOAD  # noqa: E402

pytestmark = pytest.mark.unit

REPO = "D-sorganization/AffineDrift"
HEAD = "d" * 40


def _completed(stdout: str = "", returncode: int = 0, stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


# --------------------------------------------------------------------------
# 1. Retry-After on a rate limit is a bounded, honored wait
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "message,expected",
    [
        ("gh: HTTP 429: Too Many Requests\nretry-after: 30", 30.0),
        ("gh: HTTP 429: Too Many Requests (Retry-After: 3)", 3.0),
        ("gh: 429 rate limited; Retry-After=12", 12.0),
    ],
)
def test_retry_after_hint_is_read_from_the_failure(message: str, expected: float) -> None:
    assert retry_after_seconds(message) == expected


@pytest.mark.parametrize(
    "message",
    [
        "gh: HTTP 429: Too Many Requests",
        "gh: API rate limit exceeded for installation ID 1.",
        "gh: HTTP 429: Too Many Requests\nretry-after: not-a-number",
        "gh: HTTP 429: Too Many Requests\nretry-after: 0",
    ],
)
def test_a_rate_limit_without_a_usable_hint_has_no_wait(message: str) -> None:
    """Absent, unparseable or non-positive waits stay unbounded verdicts, not weather."""
    assert retry_after_seconds(message) is None


def test_a_wait_longer_than_the_pass_budget_is_not_weather() -> None:
    """A 40-minute Retry-After outlives the 15-minute job cap; sleeping it is a red run."""
    message = "gh: HTTP 429: Too Many Requests\nretry-after: 2400"
    assert retry_after_seconds(message) is None
    assert is_retryable_fetch_error(message) is False


def test_a_bare_rate_limit_stays_fatal_after_this_change() -> None:
    """#4547's pinned contract is untouched: no hint, no retry."""
    assert is_retryable_fetch_error("gh: HTTP 429: Too Many Requests") is False


def test_an_in_budget_rate_limit_retry_is_weather() -> None:
    assert is_retryable_fetch_error("gh: HTTP 429: Too Many Requests\nretry-after: 30") is True


def test_the_pass_waits_the_server_hint_instead_of_its_own_jitter() -> None:
    """Honoring Retry-After means sleeping what GitHub asked for, not a 1 s guess."""
    slept: list[float] = []
    fetch = _QueuedFetch({"UpstreamDrift": [OSError("gh: HTTP 429: Too Many Requests\nretry-after: 7")]})
    config = _config(fetch_attempts=2, sleep=slept.append, rng=lambda: 1.0, fetch_backoff_sec=1.0)
    run_merge_shepherd_pass(config=config, fetch_graphql=fetch)
    assert slept and slept[0] == pytest.approx(7.0), f"Retry-After was ignored: {slept}"
    assert fetch.count("UpstreamDrift") == 2


def test_an_access_denial_still_never_sleeps() -> None:
    """The skip path must stay instant: a denial is not a wait."""
    slept: list[float] = []
    fetch = _QueuedFetch(
        {"Repository_Management": [OSError("gh: Resource not accessible by integration")]},
    )
    summary = run_merge_shepherd_pass(config=_config(sleep=slept.append), fetch_graphql=fetch)
    assert slept == []
    assert [row["repo"] for row in summary.inaccessible_repos] == ["D-sorganization/Repository_Management"]


class _QueuedFetch:
    """Fetch stub that raises the queued errors per repo, then returns an empty payload."""

    def __init__(self, responses: dict[str, list[BaseException]]) -> None:
        self.responses = {name: list(rows) for name, rows in responses.items()}
        self.calls: list[str] = []

    def __call__(self, owner: str, name: str) -> dict[str, Any]:
        self.calls.append(name)
        queued = self.responses.get(name)
        if queued:
            raise queued.pop(0)
        return dict(_EMPTY_REPO_PAYLOAD)

    def count(self, name: str) -> int:
        return self.calls.count(name)


# --------------------------------------------------------------------------
# 2. Pagination checkpoints its pages across a retryable gateway blip
# --------------------------------------------------------------------------


def _page(nodes: list[int], *, has_next: bool, cursor: str) -> str:
    block = {
        "nodes": [{"number": n, "autoMergeRequest": {"enabledAt": "t"}} for n in nodes],
        "pageInfo": {"hasNextPage": has_next, "endCursor": cursor},
    }
    return json.dumps({"data": {"repository": {"armedPullRequests": block}}})


def _first_page() -> str:
    block = {
        "nodes": [{"number": n, "autoMergeRequest": None} for n in range(1, 101)],
        "pageInfo": {"hasNextPage": True, "endCursor": "page-1"},
    }
    payload = {
        "repository": {
            "mergeQueue": {"entries": {"totalCount": 0}},
            "armedPullRequests": block,
            "pullRequests": {"nodes": []},
        }
    }
    return json.dumps({"data": payload})


class _PagingGh:
    """Page 1 always succeeds; follow-up pages replay ``followups``, repeating the last."""

    def __init__(self, followups: list[Any]) -> None:
        self.followups = list(followups)
        self.followup_calls = 0

    def __call__(self, cmd: list[str]) -> subprocess.CompletedProcess[str]:
        argv = list(cmd)
        if any(isinstance(p, str) and p.startswith("after=") for p in argv):
            self.followup_calls += 1
            outcome = self.followups.pop(0) if len(self.followups) > 1 else (self.followups or [None])[0]
            if isinstance(outcome, BaseException):
                raise outcome
            if isinstance(outcome, subprocess.CompletedProcess):
                return outcome
            return _completed(stdout=str(outcome))
        return _completed(stdout=_first_page())


def test_a_gateway_blip_on_page_two_keeps_the_pages_already_read() -> None:
    """Checkpoint: the retry asks for page 2 again, not the whole snapshot from page 1."""
    good = _page([101, 102, 103], has_next=False, cursor="page-2")
    runner = _PagingGh([_completed(returncode=1, stderr="gh: HTTP 502"), _completed(stdout=good)])
    payload = msp._graphql("D-sorganization", "UpstreamDrift", runner=runner, attempts=2)

    from coordination.merge_shepherd_pass import graphql_nodes

    _, armed_count, _ = graphql_nodes(payload)
    assert armed_count == 3, f"the stitched snapshot lost its pages: {armed_count}"
    assert runner.followup_calls == 2, "page 2 was not retried in place"


def test_a_page_that_still_fails_after_the_checkpoint_is_fatal_as_before() -> None:
    """The sentinel keeps its meaning: an incomplete connection never reports a count."""
    runner = _PagingGh(
        [
            _completed(returncode=1, stderr="gh: HTTP 502"),
            _completed(returncode=1, stderr="gh: HTTP 502"),
        ]
    )
    with pytest.raises(OSError, match="gh: HTTP 502"):
        msp._graphql("D-sorganization", "UpstreamDrift", runner=runner, attempts=2)


def test_a_definitive_page_failure_is_not_retried() -> None:
    """#4547's polarity survives: a verdict gets one call, not a retry budget."""
    runner = _PagingGh([_completed(stdout=json.dumps({"data": []}))])
    with pytest.raises(OSError, match="armed_pull_requests_pagination_incomplete"):
        msp._graphql("D-sorganization", "UpstreamDrift", runner=runner, attempts=3)
    assert runner.followup_calls == 1, f"a verdict was retried {runner.followup_calls} times"


# --------------------------------------------------------------------------
# 3. Disarm revalidation is hold-independent (the #4251 failure class)
# --------------------------------------------------------------------------


def _hold_row(pr: int = 5781) -> dict[str, Any]:
    return {
        "active": True,
        "kind": "schedule",
        "applies_to": ["repo:affinedrift"],
        "text": f"owner hold on PR #{pr} pending review",
    }


def test_hub_holds_cannot_change_the_planned_disarm_set() -> None:
    """``plan_repo_disarms`` is hold-independent, so revalidating without holds is sound."""
    node = _suppression_node()
    bare = plan_repo_disarms(REPO, [node], skip_list=frozenset(), holds=(), live=True, review_passes=())
    held = plan_repo_disarms(REPO, [node], skip_list=frozenset(), holds=[_hold_row()], live=True, review_passes=())
    assert [(a.pr_number, a.head_sha, a.detail) for a in bare] == [(a.pr_number, a.head_sha, a.detail) for a in held]
    assert bare, "the fixture must actually plan a disarm for the invariant to mean anything"


def test_revalidate_disarm_still_confirms_a_pr_under_a_hub_hold(monkeypatch: pytest.MonkeyPatch) -> None:
    """A held PR must never become un-disarmable at revalidation time.

    This is the shape the #4788 brief claimed was broken. It pins the invariant so a
    future wiring of holds into disarm planning fails here instead of leaving Tools#6192
    armed, queued and merged under an active hold.
    """
    node = _suppression_node()
    monkeypatch.setattr(msp, "_graphql", lambda *args, **kw: {})
    monkeypatch.setattr(msp, "graphql_nodes", lambda payload: ([node], 1, 0))
    monkeypatch.setattr(msp, "resolve_merge_shepherd_review_store", lambda **kw: None)
    assert msp._revalidate_disarm(repo=REPO, pr=5781, head_sha=HEAD, repo_root=msp.Path.cwd()) is True


def test_retry_after_cap_is_a_bound_the_pass_can_act_on() -> None:
    """A hint exactly at the cap is honored; one second over is not."""
    at_cap = f"gh: HTTP 429: x\nretry-after: {int(RETRY_AFTER_CAP_SEC)}"
    over_cap = f"gh: HTTP 429: x\nretry-after: {int(RETRY_AFTER_CAP_SEC) + 1}"
    assert retry_after_seconds(at_cap) == RETRY_AFTER_CAP_SEC
    assert retry_after_seconds(over_cap) is None
