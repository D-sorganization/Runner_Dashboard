"""Queue SLO surface: oldest queued PR age, 7-repo scan coverage and hold-read status (#5079).

A green aggregate queue number must never mask a fail-closed hold-read timeout or a
partial 7-repo sweep, so the payload carries each input explicitly, plus the reasons
the aggregate is not green.
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[2]
for _path in (_REPO_ROOT / "backend", _REPO_ROOT / "scripts"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from coordination.merge_shepherd_pass import (  # noqa: E402
    COVERAGE_COMPLETE,
    COVERAGE_PARTIAL,
    HOLD_READ_MISSING,
    HOLD_READ_OK,
    HOLD_READ_STALE,
    SCAN_FETCH_ERROR,
    SCAN_SCANNED,
    SHEPHERD_REPOS,
    PassSummary,
    fleet_scan_snapshot,
    hold_read_snapshot,
    holds_gate_failed_payload,
    oldest_queued_pr_age_minutes,
    queue_slo_snapshot,
    resolve_hub_holds_policy,
    scan_row,
    summary_to_json,
)

_NOW = datetime(2026, 12, 9, 18, 0, tzinfo=UTC)
_STAMP = "2026-12-09T18:00:00Z"


def _node(created: str, position: int | None, enqueued: str | None = None) -> dict[str, Any]:
    entry: dict[str, Any] | None = None
    if position is not None:
        entry = {"position": position, "state": "QUEUED"}
        if enqueued is not None:
            entry["enqueuedAt"] = enqueued
    return {"createdAt": created, "mergeQueueEntry": entry}


def _ledger(scanned: int, failed: int = 0) -> list[dict[str, Any]]:
    rows = [scan_row(repo, SCAN_SCANNED, _STAMP) for repo in SHEPHERD_REPOS[:scanned]]
    rows += [scan_row(repo, SCAN_FETCH_ERROR, _STAMP, "boom") for repo in SHEPHERD_REPOS[scanned : scanned + failed]]
    return rows


def _history(minutes_ago: int = 10) -> dict[str, str]:
    stamp = (_NOW - timedelta(minutes=minutes_ago)).isoformat().replace("+00:00", "Z")
    return {repo: stamp for repo in SHEPHERD_REPOS}


# --- oldest queued PR age ---------------------------------------------------------------


def test_oldest_queued_pr_age_ignores_prs_not_in_the_merge_queue() -> None:
    nodes = [
        _node("2026-12-09T17:55:00Z", position=1, enqueued="2026-12-09T17:55:00Z"),  # 5 minutes queued
        _node("2026-12-09T17:00:00Z", position=2, enqueued="2026-12-09T17:00:00Z"),  # 60 minutes - oldest
        _node("2026-12-09T16:00:00Z", None),  # oldest of all, but not queued
    ]
    assert oldest_queued_pr_age_minutes(nodes, now=_NOW) == 60.0


def test_oldest_queued_pr_age_uses_enqueued_at_not_created_at() -> None:
    # Long-lived PR newly enqueued: created 3 days ago, queued 5 minutes ago (#5096).
    nodes = [_node("2026-12-06T18:00:00Z", position=1, enqueued="2026-12-09T17:55:00Z")]
    assert oldest_queued_pr_age_minutes(nodes, now=_NOW) == 5.0


def test_oldest_queued_pr_age_is_none_when_enqueued_at_missing() -> None:
    nodes = [_node("2026-12-06T18:00:00Z", position=1)]
    assert oldest_queued_pr_age_minutes(nodes, now=_NOW) is None
    nodes_bad = [_node("2026-12-06T18:00:00Z", position=1, enqueued="not-a-date")]
    assert oldest_queued_pr_age_minutes(nodes_bad, now=_NOW) is None


def test_oldest_queued_pr_age_is_none_without_a_queue() -> None:
    assert oldest_queued_pr_age_minutes([_node("2026-12-09T16:00:00Z", None)], now=_NOW) is None
    assert oldest_queued_pr_age_minutes([], now=_NOW) is None


# --- hold-read availability -------------------------------------------------------------


def test_hold_read_ok_when_the_hub_answered() -> None:
    assert hold_read_snapshot(None, checked_at=_STAMP) == {
        "available": True,
        "status": HOLD_READ_OK,
        "state": "read",
        "transport": "ok",
        "reason": "",
        "checked_at": _STAMP,
    }


def test_hold_read_timeout_is_stale_not_ok() -> None:
    snap = hold_read_snapshot("holds_unavailable:unreachable:timeout", checked_at=_STAMP)
    assert snap["available"] is False
    assert snap["status"] == HOLD_READ_STALE
    assert snap["transport"] == "timeout"
    assert snap["reason"] == "holds_unavailable:unreachable:timeout"


def test_hold_read_never_configured_is_missing() -> None:
    snap = hold_read_snapshot("holds_unavailable:not_configured", checked_at=_STAMP)
    assert snap["available"] is False
    assert snap["status"] == HOLD_READ_MISSING


# --- 7-repo scan coverage ---------------------------------------------------------------


def test_scan_coverage_is_partial_and_names_repos_when_fewer_than_seven_completed() -> None:
    snap = fleet_scan_snapshot(_ledger(scanned=5, failed=2), {}, now=_NOW)
    assert snap["required_repos"] == 7
    assert snap["scanned_repos"] == 5
    assert snap["status"] == COVERAGE_PARTIAL
    assert snap["missing_repos"] == list(SHEPHERD_REPOS[5:])


def test_scan_coverage_complete_only_for_all_seven() -> None:
    snap = fleet_scan_snapshot(_ledger(scanned=7), _history(), now=_NOW)
    assert snap["status"] == COVERAGE_COMPLETE
    assert snap["scanned_repos"] == 7


def test_last_complete_fleet_scan_is_the_earliest_of_the_seven_last_complete_passes() -> None:
    history = _history(minutes_ago=10)
    oldest_repo = SHEPHERD_REPOS[3]
    history[oldest_repo] = (_NOW - timedelta(minutes=45)).isoformat().replace("+00:00", "Z")
    snap = fleet_scan_snapshot(_ledger(scanned=7), history, now=_NOW)
    assert snap["last_complete_fleet_scan_utc"] == history[oldest_repo]


def test_scan_freshness_is_missing_without_history_and_stale_when_old() -> None:
    assert fleet_scan_snapshot(_ledger(scanned=7), {}, now=_NOW)["freshness"] == "missing"
    stale = fleet_scan_snapshot(_ledger(scanned=7), _history(minutes_ago=180), now=_NOW)
    assert stale["freshness"] == "stale"
    fresh = fleet_scan_snapshot(_ledger(scanned=7), _history(minutes_ago=10), now=_NOW)
    assert fresh["freshness"] == "fresh"


# --- aggregate cannot mask a red input --------------------------------------------------


def test_aggregate_is_not_ok_when_hold_read_is_unavailable_even_with_full_scan() -> None:
    snap = queue_slo_snapshot(
        oldest_queued_pr_age_minutes=30.0,
        hold_read=hold_read_snapshot("holds_unavailable:unreachable:timeout", checked_at=_STAMP),
        scan_coverage=fleet_scan_snapshot(_ledger(scanned=7), _history(), now=_NOW),
    )
    assert snap["aggregate_ok"] is False
    assert "hold_read_stale" in snap["masked_reasons"]
    assert snap["oldest_queued_pr_age_minutes"] == 30.0


def test_aggregate_is_not_ok_when_scan_is_partial() -> None:
    snap = queue_slo_snapshot(
        oldest_queued_pr_age_minutes=None,
        hold_read=hold_read_snapshot(None, checked_at=_STAMP),
        scan_coverage=fleet_scan_snapshot(_ledger(scanned=4, failed=3), _history(), now=_NOW),
    )
    assert snap["aggregate_ok"] is False
    assert "scan_coverage_partial" in snap["masked_reasons"]


def test_aggregate_is_ok_only_when_every_input_is_green() -> None:
    snap = queue_slo_snapshot(
        oldest_queued_pr_age_minutes=None,
        hold_read=hold_read_snapshot(None, checked_at=_STAMP),
        scan_coverage=fleet_scan_snapshot(_ledger(scanned=7), _history(), now=_NOW),
    )
    assert snap["aggregate_ok"] is True
    assert snap["masked_reasons"] == []


# --- payload and step-summary wiring ----------------------------------------------------


def test_summary_payload_carries_queue_slo_with_oldest_age_and_hold_status() -> None:
    summary = PassSummary(
        scan_ledger=_ledger(scanned=7),
        completed_scans={repo: _STAMP for repo in SHEPHERD_REPOS},
        oldest_queued_pr_age_minutes=42.0,
        hold_read=hold_read_snapshot(None, checked_at=_STAMP),
    )
    payload = summary_to_json(summary, now=_NOW)
    assert payload["queue_slo"]["oldest_queued_pr_age_minutes"] == 42.0
    assert payload["queue_slo"]["hold_read"]["status"] == HOLD_READ_OK
    assert payload["queue_slo"]["scan_coverage"]["status"] == COVERAGE_COMPLETE


def test_holds_gate_failed_payload_surfaces_stale_hold_read() -> None:
    def _timeout(_url: str, _token: str) -> list[dict[str, Any]]:
        raise OSError("unreachable:timeout")

    guards: list[dict[str, Any]] = []
    _, reason = resolve_hub_holds_policy(
        mode="required",
        dashboard_url="https://hub.example",
        token="tok",
        fetch_holds=_timeout,
        max_attempts=1,
        sleep=lambda _seconds: None,
        guards=guards,
    )
    assert reason is not None
    payload = holds_gate_failed_payload(
        live=True,
        reason=reason,
        now=_NOW,
        guards=guards,
    )
    assert payload["status"] == "holds_unavailable"
    assert payload["queue_slo"]["hold_read"]["status"] == HOLD_READ_STALE
    assert payload["queue_slo"]["aggregate_ok"] is False


def test_step_summary_displays_queue_slo_inputs_and_masked_reasons() -> None:
    import merge_shepherd_pass as msp  # noqa: PLC0415

    payload = queue_slo_snapshot(
        oldest_queued_pr_age_minutes=60.0,
        hold_read=hold_read_snapshot("holds_unavailable:unreachable:timeout", checked_at=_STAMP),
        scan_coverage=fleet_scan_snapshot(_ledger(scanned=5, failed=2), _history(minutes_ago=180), now=_NOW),
    )
    markdown = msp._step_summary_markdown({"scan_ledger": [], "queue_slo": payload})
    assert "oldest queued PR age" in markdown
    assert "hold read" in markdown
    assert "last complete 7-repo scan" in markdown
    assert "scan_coverage_partial" in markdown
    assert "hold_read_stale" in markdown
