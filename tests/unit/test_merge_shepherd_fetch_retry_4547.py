"""#4547: a single transient gh failure must not be reported as a permanent repo state.

Live evidence (Runner_Dashboard, 2026-11-29): 6 of the 11 sampled scheduled Merge
shepherd runs went red on one repo's ``gh: HTTP 502``/``gh: HTTP 504`` from
``run_merge_shepherd_pass``'s read-only fetch, and ``inaccessible_repos`` reported
Repository_Management / Gasification_Model / Tools_Private as unreadable in runs at
06:10-07:24 and 10:05-13:05 while runs at 08:42 and 09:43 read all seven repos with
the same minted token. Neither class was retried: one flaky call was immediately
recorded as that repo's state for the pass.
"""

from __future__ import annotations

import importlib.util
import sys
from typing import Any
from unittest.mock import MagicMock

if "fcntl" not in sys.modules and importlib.util.find_spec("fcntl") is None:
    sys.modules["fcntl"] = MagicMock()

import pytest
from coordination.merge_shepherd_pass import (
    DEFAULT_FETCH_ATTEMPTS,
    SHEPHERD_REPOS,
    PassConfig,
    is_repo_access_error,
    is_retryable_fetch_error,
    run_merge_shepherd_pass,
    summary_to_json,
)

from tests.unit.test_merge_shepherd_pass import _EMPTY_REPO_PAYLOAD

ACCESS_DENIED = "Resource not accessible by integration"


class _RecordingFetch:
    """Callable fetch stub: raises the queued messages per repo, then returns a payload."""

    def __init__(self, responses: dict[str, list[Any]]) -> None:
        self.responses = {name: list(rows) for name, rows in responses.items()}
        self.calls: list[str] = []
        self.slept: list[float] = []

    def __call__(self, owner: str, name: str) -> dict[str, Any]:
        self.calls.append(name)
        queued = self.responses.get(name)
        if not queued:
            return dict(_EMPTY_REPO_PAYLOAD)
        outcome = queued.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return dict(_EMPTY_REPO_PAYLOAD)

    def count(self, name: str) -> int:
        return self.calls.count(name)


def _config(**overrides: Any) -> PassConfig:
    config = PassConfig(live=False, sleep=lambda seconds: None, rng=lambda: 1.0)
    for key, value in overrides.items():
        setattr(config, key, value)
    return config


@pytest.mark.parametrize(
    "message",
    [
        "gh: HTTP 502",
        "gh: HTTP 502: Bad Gateway",
        "gh: HTTP 504",
        "gh: HTTP 503: Service Unavailable",
        "gh: HTTP 500: Internal Server Error",
        'error connecting to api.github.com\nPost "https://api.github.com/graphql": EOF',
        'Post "https://api.github.com/graphql": dial tcp: lookup api.github.com: no such host',
        'Get "https://api.github.com/graphql": net/http: TLS handshake timeout',
        "gh: read tcp 10.0.0.2:52410->140.82.112.21:443: read: connection reset by peer",
        "gh: unexpected EOF",
    ],
)
def test_transient_transport_failures_are_retryable(message: str) -> None:
    assert is_retryable_fetch_error(message) is True


@pytest.mark.parametrize(
    "message",
    [
        "",
        "graphql failed",
        "gh: HTTP 401: Bad credentials (https://api.github.com/graphql)",
        "gh: HTTP 403: Resource not accessible by integration",
        "gh: HTTP 429: Too Many Requests",
        "gh: HTTP 451: Repository access blocked",
        ACCESS_DENIED,
        "gh: API rate limit exceeded for installation ID 1.",
        "armed_pull_requests_pagination_incomplete:missing_end_cursor",
        "Could not resolve to a Repository with the name 'D-sorganization/Tools_Private'.",
        "gh: HTTP 505: HTTP Version Not Supported",
    ],
)
def test_definitive_and_internal_failures_are_not_retryable(message: str) -> None:
    """Fail-closed: anything not known to be a transport blip keeps today's fatal handling."""
    assert is_retryable_fetch_error(message) is False


def test_retryable_class_never_overlaps_the_access_denial_class() -> None:
    """A denial is a definitive answer about permissions; it must stay on the skip path."""
    for message in (ACCESS_DENIED, f"gh: {ACCESS_DENIED}"):
        assert is_repo_access_error(message) is True
        assert is_retryable_fetch_error(message) is False


def test_transient_fetch_failure_recovers_within_the_budget() -> None:
    fetch = _RecordingFetch({"UpstreamDrift": [OSError("gh: HTTP 502"), OSError("gh: HTTP 504")]})
    summary = run_merge_shepherd_pass(
        config=_config(fetch_attempts=3),
        fetch_graphql=fetch,
    )

    assert fetch.count("UpstreamDrift") == 3
    assert summary.errors == []
    assert summary.inaccessible_repos == []
    assert "D-sorganization/UpstreamDrift" in [row["repo"] for row in summary.repos]
    assert summary.fetch_retries == [
        {
            "repo": "D-sorganization/UpstreamDrift",
            "attempts": 3,
            "errors": ["gh: HTTP 502", "gh: HTTP 504"],
        }
    ]


def test_retry_sleeps_use_full_jitter_within_the_backoff_bound() -> None:
    slept: list[float] = []
    fetch = _RecordingFetch({"UpstreamDrift": [OSError("gh: HTTP 502")]})
    config = PassConfig(
        live=False,
        fetch_attempts=2,
        fetch_backoff_sec=4.0,
        sleep=slept.append,
        rng=lambda: 0.5,
    )

    run_merge_shepherd_pass(config=config, fetch_graphql=fetch)

    assert slept == [2.0]  # rng() * backoff_sec * 2 ** (attempt - 1)


def test_full_jitter_never_sleeps_longer_than_the_documented_budget() -> None:
    slept: list[float] = []
    fetch = _RecordingFetch({"UpstreamDrift": [OSError("gh: HTTP 504")] * 4})
    config = PassConfig(
        live=False,
        fetch_attempts=4,
        fetch_backoff_sec=1.0,
        sleep=slept.append,
        rng=lambda: 1.0,
    )

    run_merge_shepherd_pass(config=config, fetch_graphql=fetch)

    # Exponential ceilings 1, 2, 4 summed: the pass must stay inside the job's
    # timeout-minutes budget even when every retry is taken.
    assert slept == [1.0, 2.0, 4.0]


def test_exhausted_retry_budget_keeps_the_error_fatal_and_textually_stable() -> None:
    fetch = _RecordingFetch({"UpstreamDrift": [OSError("gh: HTTP 502: Bad Gateway")] * 3})
    summary = run_merge_shepherd_pass(config=_config(fetch_attempts=3), fetch_graphql=fetch)

    assert fetch.count("UpstreamDrift") == 3
    assert summary.errors == ["D-sorganization/UpstreamDrift: gh: HTTP 502: Bad Gateway"]
    assert summary.inaccessible_repos == []
    assert summary.fetch_retries == [
        {
            "repo": "D-sorganization/UpstreamDrift",
            "attempts": 3,
            "errors": ["gh: HTTP 502: Bad Gateway"] * 3,
        }
    ]


def test_non_retryable_failure_is_not_retried() -> None:
    fetch = _RecordingFetch({"UpstreamDrift": [OSError("gh: HTTP 401: Bad credentials")] * 2})
    summary = run_merge_shepherd_pass(config=_config(fetch_attempts=3), fetch_graphql=fetch)

    assert fetch.count("UpstreamDrift") == 1
    assert summary.errors == ["D-sorganization/UpstreamDrift: gh: HTTP 401: Bad credentials"]
    assert summary.fetch_retries == []


def test_access_denial_stays_a_single_attempt_skip() -> None:
    """#4547's skip path is deliberately un-retried; retrying a permission answer hides it."""
    fetch = _RecordingFetch({"Repository_Management": [OSError(ACCESS_DENIED)] * 2})
    summary = run_merge_shepherd_pass(config=_config(fetch_attempts=3), fetch_graphql=fetch)

    assert fetch.count("Repository_Management") == 1
    assert summary.inaccessible_repos == [{"repo": "D-sorganization/Repository_Management", "reason": ACCESS_DENIED}]
    assert summary.errors == []
    assert summary.fetch_retries == []


def test_successful_repos_are_fetched_exactly_once() -> None:
    fetch = _RecordingFetch({})
    run_merge_shepherd_pass(config=_config(), fetch_graphql=fetch)

    assert fetch.calls == [repo.rsplit("/", 1)[-1] for repo in SHEPHERD_REPOS]


def test_default_budget_is_bounded_for_the_fifteen_minute_job() -> None:
    """UpstreamDrift/AffineDrift/Tools each cost ~50 s per 504; the retry budget must fit.

    Amended from two attempts to three under #4547: the sampled gateway events are two
    deep (``gh: HTTP 502`` then ``unexpected end of JSON input``), so a two-attempt
    budget spends itself on the blip and still reports the repo as fatal.
    """
    config = PassConfig()

    assert config.fetch_attempts == DEFAULT_FETCH_ATTEMPTS
    assert DEFAULT_FETCH_ATTEMPTS == 3
    assert 0.0 < config.fetch_backoff_sec <= 2.0


def test_fetch_retries_are_serialized_for_the_board() -> None:
    fetch = _RecordingFetch({"AffineDrift": [OSError("gh: HTTP 504")]})
    summary = run_merge_shepherd_pass(config=_config(fetch_attempts=2), fetch_graphql=fetch)

    payload = summary_to_json(summary)

    assert payload["fetch_retries"] == summary.fetch_retries
    assert payload["fetch_retries"][0]["repo"] == "D-sorganization/AffineDrift"


def test_retry_recovers_the_repo_without_changing_the_plan() -> None:
    """The fetch stage is read-only: retrying may add a repo, never an arm or disarm."""
    failing = _RecordingFetch({"UpstreamDrift": [OSError("gh: HTTP 502")]})
    retried = run_merge_shepherd_pass(config=_config(fetch_attempts=2), fetch_graphql=failing)
    clean = _RecordingFetch({})
    baseline = run_merge_shepherd_pass(config=_config(fetch_attempts=2), fetch_graphql=clean)

    assert retried.errors == []
    assert [row["repo"] for row in retried.repos] == [row["repo"] for row in baseline.repos]
    assert retried.armed == baseline.armed == []
    assert retried.disarmed == baseline.disarmed == []


def test_without_a_retry_budget_the_same_blip_still_fails_the_pass() -> None:
    """Contrast case that pins the regression: attempts=1 is today's failing behaviour."""
    fetch = _RecordingFetch({"UpstreamDrift": [OSError("gh: HTTP 502")]})
    summary = run_merge_shepherd_pass(config=_config(fetch_attempts=1), fetch_graphql=fetch)

    assert fetch.count("UpstreamDrift") == 1
    assert summary.errors == ["D-sorganization/UpstreamDrift: gh: HTTP 502"]
    assert "D-sorganization/UpstreamDrift" not in [row["repo"] for row in summary.repos]
