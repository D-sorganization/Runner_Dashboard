"""Started-at Shepherd timing and shared validator adoption (#5303).

Red-first evidence for the observable contract change: merge-group durations
reported to the queue-batching view are measured from ``run_started_at`` only
(a row that never started contributes no group time, so queue wait inferred
from ``created_at`` stops inflating the observed average), and every Shepherd
head check goes through one validator that yields a canonical lowercase form.
"""

from __future__ import annotations

from typing import Any

import pytest
from auto_arm_contract import ArmCandidate, AutoArmContractError
from coordination.ejection_events import parse_failure_delivery
from coordination.ejection_responder import ContractError, FailureEvent, FailureEvidence, validate_event
from coordination.queue_batching import compute_observed_group_metrics

EMPTY_METRICS = {
    "observed_group_count": 0,
    "observed_group_seconds": None,
    "observed_group_minutes": None,
    "estimated_groups_per_hour": None,
}
HEAD = "c9c48dd4d64d02a5f9887c385928c55daec65a9e"  # pragma: allowlist secret (public RD head SHA)


def _event_head(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "action": "destroyed",
        "repository": {"name": "Runner_Dashboard"},
        "merge_group": {
            "head_sha": HEAD,
            "head_ref": "refs/pull/1/merge",
            "head_commit": {"message": "x", "timestamp": "2026-12-23T10:00:00Z"},
        },
    }
    group = dict(payload["merge_group"], **overrides)
    return {**payload, "merge_group": group}


# --- started-at semantics ---------------------------------------------------


def test_run_without_started_at_contributes_no_group_time() -> None:
    """created_at is the queue-enqueue stamp; timing a group from it is not started-at."""
    runs = [
        {"id": 1, "head_sha": HEAD, "created_at": "2026-11-16T09:00:00Z", "updated_at": "2026-11-16T10:00:00Z"},
    ]
    assert compute_observed_group_metrics(runs) == EMPTY_METRICS


def test_queue_wait_is_excluded_from_observed_group_seconds() -> None:
    runs = [
        {
            "id": 1,
            "head_sha": HEAD,
            "created_at": "2026-11-16T08:00:00Z",
            "run_started_at": "2026-11-16T10:00:00Z",
            "updated_at": "2026-11-16T10:02:00Z",
        },
    ]
    assert compute_observed_group_metrics(runs)["observed_group_seconds"] == 120.0


# --- shared head validator at the queue-batching head check ------------------


def test_head_grouping_is_case_insensitive_and_trimmed() -> None:
    """The same head reported upper- and lowercase is one merge group, not two."""
    runs = [
        {
            "id": 1,
            "head_sha": HEAD.upper(),
            "run_started_at": "2026-11-16T10:00:00Z",
            "updated_at": "2026-11-16T10:01:00Z",
        },
        {
            "id": 2,
            "head_sha": f" {HEAD} ",
            "run_started_at": "2026-11-16T10:02:00Z",
            "updated_at": "2026-11-16T10:04:00Z",
        },
    ]
    metrics = compute_observed_group_metrics(runs)
    assert metrics["observed_group_count"] == 1
    assert metrics["observed_group_seconds"] == 240.0  # union 10:00 -> 10:04


def test_non_hex_head_cannot_join_the_real_group() -> None:
    """Garbage in the head field must not merge with (or pose as) a checked head."""
    runs = [
        {"id": 1, "head_sha": HEAD, "run_started_at": "2026-11-16T10:00:00Z", "updated_at": "2026-11-16T10:01:00Z"},
        {"id": 2, "head_sha": "main", "run_started_at": "2026-11-16T10:01:30Z", "updated_at": "2026-11-16T10:02:30Z"},
    ]
    metrics = compute_observed_group_metrics(runs)
    assert metrics["observed_group_count"] == 2
    assert metrics["observed_group_seconds"] == 60.0


# --- adoption at the other Shepherd head checks ------------------------------


def test_arm_candidate_rejects_non_string_head_with_contract_error() -> None:
    with pytest.raises(AutoArmContractError):
        ArmCandidate(
            event_id="e1",
            repo="D-sorganization/Runner_Dashboard",
            pr=1,
            head_sha=1234567890,  # type: ignore[arg-type]
        )


def test_responder_rejects_bool_head_with_contract_error() -> None:
    event = FailureEvent(
        event_id="github:merge_group:x",
        repo="Runner_Dashboard",
        source="merge_group",
        action="destroyed",
        head_oid=True,  # type: ignore[arg-type]
        branch="refs/pull/1/merge",
        conclusion="failure",
        evidence=(FailureEvidence("ci", "failure", "boom"),),
        occurred_at="2026-12-23T10:00:00Z",
    )
    with pytest.raises(ContractError):
        validate_event(event)


def test_ingest_normalizes_mixed_case_head_to_lowercase() -> None:
    ingested = parse_failure_delivery("merge_group", _event_head(head_sha=HEAD.upper()))
    assert ingested is not None
    assert ingested.event.head_oid == HEAD


@pytest.mark.parametrize("bad_head", ["main", "abc", "z" * 40])
def test_ingest_still_drops_invalid_heads(bad_head: str) -> None:
    assert parse_failure_delivery("merge_group", _event_head(head_sha=bad_head)) is None
