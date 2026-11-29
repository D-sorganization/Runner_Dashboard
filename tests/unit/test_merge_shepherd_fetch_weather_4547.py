"""#4547: a gateway-truncated response body is weather, and the retry budget must fit it.

Live evidence (Runner_Dashboard, 2026-11-29, 14 scheduled ``Merge shepherd`` runs on
main heads ``ed75a80d``/``9f32dbce`` — 9 red, 3 green):

    run 46302445791 19:43Z  fetch_retries=[{repo: UpstreamDrift, attempts: 2,
                              errors: ["gh: HTTP 502", "unexpected end of JSON input"]}]
                          errors=["D-sorganization/UpstreamDrift: unexpected end of JSON input"]
    run 46295171469 18:25Z  identical signature

``gh: HTTP 502``/``gh: HTTP 504`` are the only messages the #4767 classifier treats as
transport noise (5 retries across the sampled runs). When GitHub's gateway instead cuts
the response body mid-stream, ``gh`` reports Go's ``encoding/json`` truncation error,
``unexpected end of JSON input``. That message is unclassified, so it is a verdict: the
repo's read is abandoned and one continuing gateway event reddens main. Both sampled red
runs consumed *both* default attempts on the same event — attempt 1 on the 502, attempt 2
on the truncation — so classifying the message without also fitting the budget to the
observed blip length would change nothing.

Fail-loud is deliberately preserved: a repo whose fetch fails on every attempt still
produces the same ``summary.errors`` text, an ``fetch_error`` scan-ledger row and a
``partial`` coverage status. An access denial is still never retried.
"""

from __future__ import annotations

import importlib.util
import sys
from unittest.mock import MagicMock

if "fcntl" not in sys.modules and importlib.util.find_spec("fcntl") is None:
    sys.modules["fcntl"] = MagicMock()

import pytest
from coordination.merge_shepherd_pass import (
    COVERAGE_COMPLETE,
    COVERAGE_PARTIAL,
    DEFAULT_FETCH_ATTEMPTS,
    SCAN_FETCH_ERROR,
    SCAN_RETRIED_OK,
    PassConfig,
    is_repo_access_error,
    is_retryable_fetch_error,
    run_merge_shepherd_pass,
    summary_to_json,
)

from tests.unit.test_merge_shepherd_fetch_retry_4547 import _config, _RecordingFetch

ACCESS_DENIED = "Resource not accessible by integration"
#: gh's verbatim message when the API gateway truncates the response body.
TRUNCATED = "unexpected end of JSON input"


@pytest.mark.parametrize(
    "message",
    [
        TRUNCATED,
        f"gh: {TRUNCATED}",
        "gh: Unexpected End Of JSON Input",
        f"gh: HTTP 502: Bad Gateway\n{TRUNCATED}",
    ],
)
def test_gateway_truncated_body_is_transport_weather(message: str) -> None:
    """A cut-off body says nothing about permissions or the fleet's queue state."""
    assert is_retryable_fetch_error(message) is True


def test_truncation_never_collides_with_the_access_denial_class() -> None:
    """The two classes must stay disjoint: one is retryable weather, the other a verdict."""
    for message in (TRUNCATED, f"gh: {TRUNCATED}"):
        assert is_repo_access_error(message) is False
    assert is_repo_access_error(ACCESS_DENIED) is True
    assert is_retryable_fetch_error(ACCESS_DENIED) is False


def test_live_run_46302445791_sequence_recovers_on_the_default_budget() -> None:
    """Replay of the observed 502 -> truncated-body pair: the third read succeeds."""
    fetch = _RecordingFetch({"UpstreamDrift": [OSError("gh: HTTP 502"), OSError(TRUNCATED)]})
    config = PassConfig(live=False, sleep=lambda seconds: None, rng=lambda: 1.0)

    summary = run_merge_shepherd_pass(config=config, fetch_graphql=fetch)

    assert fetch.count("UpstreamDrift") == 3
    assert summary.errors == []
    assert summary.fetch_retries == [
        {
            "repo": "D-sorganization/UpstreamDrift",
            "attempts": 3,
            "errors": ["gh: HTTP 502", TRUNCATED],
        }
    ]
    assert summary_to_json(summary)["coverage_status"] == COVERAGE_COMPLETE


def test_retry_recovered_repo_is_ledgered_as_retried_ok() -> None:
    """A repo cleared by the retry must not be indistinguishable from a clean read."""
    fetch = _RecordingFetch({"UpstreamDrift": [OSError(TRUNCATED)]})

    summary = run_merge_shepherd_pass(config=_config(), fetch_graphql=fetch)

    row = next(r for r in summary.scan_ledger if r["repo"] == "D-sorganization/UpstreamDrift")
    assert row["outcome"] == SCAN_RETRIED_OK


def test_exhausted_truncation_budget_stays_fatal_and_partial() -> None:
    """Fail-loud is not weakened: a persistent truncation still reddens the pass."""
    fetch = _RecordingFetch({"UpstreamDrift": [OSError(TRUNCATED)] * DEFAULT_FETCH_ATTEMPTS})

    summary = run_merge_shepherd_pass(config=_config(), fetch_graphql=fetch)

    assert fetch.count("UpstreamDrift") == DEFAULT_FETCH_ATTEMPTS
    assert summary.errors == [f"D-sorganization/UpstreamDrift: {TRUNCATED}"]
    assert summary.inaccessible_repos == []
    row = next(r for r in summary.scan_ledger if r["repo"] == "D-sorganization/UpstreamDrift")
    assert row["outcome"] == SCAN_FETCH_ERROR
    assert row["reason"] == TRUNCATED
    assert summary_to_json(summary)["coverage_status"] == COVERAGE_PARTIAL


def test_widening_the_budget_does_not_start_retrying_denials() -> None:
    """Guard on the budget change itself: more attempts must not mean retrying a 403."""
    fetch = _RecordingFetch({"Repository_Management": [OSError(ACCESS_DENIED)] * DEFAULT_FETCH_ATTEMPTS})

    summary = run_merge_shepherd_pass(config=_config(), fetch_graphql=fetch)

    assert fetch.count("Repository_Management") == 1
    assert summary.fetch_retries == []
    assert summary.inaccessible_repos == [{"repo": "D-sorganization/Repository_Management", "reason": ACCESS_DENIED}]


def test_default_budget_fits_the_six_hundred_ninety_second_job_cap() -> None:
    """Budget proof for the widened default, from today's measurements.

    Worst measured per-repo read when GitHub 504s a large query: 50 s. Worst measured
    whole pass step across 14 runs on 2026-11-29: 316 s, against ``merge-shepherd.yml``'s
    ``timeout-minutes: 15`` (900 s). Every repo burning every attempt must still fit.
    """
    worst_query_seconds = 50.0
    job_cap_seconds = 15 * 60.0
    config = PassConfig(live=False)

    worst_backoff = sum(1.0 * config.fetch_backoff_sec * 2 ** (n - 1) for n in range(1, DEFAULT_FETCH_ATTEMPTS))
    worst_per_repo = DEFAULT_FETCH_ATTEMPTS * worst_query_seconds + worst_backoff

    assert DEFAULT_FETCH_ATTEMPTS == 3
    assert worst_per_repo < job_cap_seconds


def test_single_blip_still_costs_one_retry_only() -> None:
    """The extra attempt is headroom, not an extra call when the first retry clears it."""
    fetch = _RecordingFetch({"AffineDrift": [OSError(TRUNCATED)]})
    slept: list[float] = []

    run_merge_shepherd_pass(config=_config(sleep=slept.append), fetch_graphql=fetch)

    assert fetch.count("AffineDrift") == 2
    assert len(slept) == 1


def test_other_repos_are_unaffected_by_one_repo_truncating() -> None:
    """Isolation: a fatal read failure stays scoped to the repo that hit it."""
    failing = _RecordingFetch({"UpstreamDrift": [OSError(TRUNCATED)] * DEFAULT_FETCH_ATTEMPTS})
    clean = _RecordingFetch({})

    broken = run_merge_shepherd_pass(config=_config(), fetch_graphql=failing)
    baseline = run_merge_shepherd_pass(config=_config(), fetch_graphql=clean)

    assert [r["repo"] for r in broken.repos if r["repo"] != "D-sorganization/UpstreamDrift"] == [
        r["repo"] for r in baseline.repos if r["repo"] != "D-sorganization/UpstreamDrift"
    ]
    assert broken.errors == [f"D-sorganization/UpstreamDrift: {TRUNCATED}"]
    assert set(broken.armed) == set(baseline.armed) == set()


@pytest.mark.parametrize("attempts", [1, 2, 3, 4])
def test_truncation_respects_an_explicit_attempt_budget(attempts: int) -> None:
    """Contract on ``fetch_attempts``: exactly ``attempts`` calls, whatever the message."""
    fetch = _RecordingFetch({"UpstreamDrift": [OSError(TRUNCATED)] * 8})

    run_merge_shepherd_pass(config=_config(fetch_attempts=attempts), fetch_graphql=fetch)

    assert fetch.count("UpstreamDrift") == max(1, attempts)


def test_empty_truncation_like_message_stays_non_retryable() -> None:
    """The classifier fails closed: only the known message text is weather."""
    assert is_retryable_fetch_error("") is False
    assert is_retryable_fetch_error("unexpected end of") is False
    assert is_retryable_fetch_error("malformed payload from repository cache") is False
