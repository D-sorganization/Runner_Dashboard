"""Issue #5685: blocked share + tokens per completed item, before/after baseline."""

from __future__ import annotations

import pytest
from staff.fleet_measurement import BASELINE_24H, compare_to_baseline, measure_window, validate_baseline


def _rec(status: str, tokens: int, *, completed: bool | None = None) -> dict:
    return {"status": status, "tokens": tokens, "completed": completed}


def test_baseline_matches_issue_5685():
    # 391 of 789 runs blocked, 22.5M of 39.3M recorded tokens (24h to 2027-01-01 11:30 PT).
    assert BASELINE_24H["total_runs"] == 789
    assert BASELINE_24H["blocked_runs"] == 391
    assert BASELINE_24H["blocked_tokens"] == 22_500_000
    assert BASELINE_24H["total_tokens"] == 39_300_000
    assert validate_baseline(BASELINE_24H) is BASELINE_24H


def test_measure_window_blocked_share_and_tokens_per_completed():
    m = measure_window(
        [
            _rec("blocked", 300),
            _rec("blocked", 100),
            _rec("succeeded", 600, completed=True),
            _rec("failed", 0, completed=False),
        ]
    )
    assert m["total_runs"] == 4
    assert m["blocked_runs"] == 2
    assert m["blocked_share"] == pytest.approx(0.5)
    assert m["total_tokens"] == 1000
    assert m["blocked_tokens"] == 400
    assert m["blocked_token_share"] == pytest.approx(0.4)
    assert m["completed_items"] == 1
    assert m["tokens_per_completed_item"] == pytest.approx(1000.0)


def test_measure_window_empty_and_no_completed():
    m = measure_window([])
    assert m["total_runs"] == 0 and m["blocked_share"] is None
    assert m["tokens_per_completed_item"] is None
    m2 = measure_window([_rec("blocked", 10)])
    assert m2["tokens_per_completed_item"] is None and m2["blocked_share"] == 1.0


def test_measure_window_rejects_bad_contract():
    for bad in (
        [_rec("blocked", True)],
        [_rec("blocked", float("nan"))],
        [_rec("blocked", float("inf"))],
        [_rec("blocked", -1)],
        [_rec("blocked", 1.5)],
        [{"status": 1, "tokens": 1}],
        [{"tokens": 1}],
        [{"status": "blocked", "tokens": 1, "completed": "yes"}],
        ["not-a-record"],
    ):
        with pytest.raises((TypeError, ValueError)):
            measure_window(bad)  # type: ignore[arg-type]


def test_validate_baseline_rejects_out_of_range_and_wrong_types():
    for bad in (
        {**BASELINE_24H, "blocked_runs": 790},
        {**BASELINE_24H, "blocked_tokens": 39_300_001},
        {**BASELINE_24H, "total_runs": True},
        {**BASELINE_24H, "total_tokens": float("nan")},
        {**BASELINE_24H, "total_runs": -1},
        {"total_runs": 1},
    ):
        with pytest.raises((TypeError, ValueError)):
            validate_baseline(bad)  # type: ignore[arg-type]


def test_compare_to_baseline_deltas():
    current = measure_window(
        [_rec("blocked", 100), _rec("succeeded", 900, completed=True), _rec("succeeded", 0, completed=True)]
    )
    # current: blocked_share 1/3 vs baseline 391/789; tokens/completed = 1000/2=500
    # baseline has no completed count, so tokens-per-completed delta must be None.
    d = compare_to_baseline(current)
    assert d["baseline_blocked_share"] == pytest.approx(391 / 789)
    assert d["current_blocked_share"] == pytest.approx(1 / 3)
    assert d["blocked_share_delta_pp"] == pytest.approx(100 * (1 / 3 - 391 / 789), abs=1e-3)
    assert d["tokens_per_completed_item_delta"] is None
    assert d["baseline"] == BASELINE_24H


def test_report_cards_expose_fleet_measurement():
    from staff.report_cards import build_report_cards
    from staff.store import RunRecord

    def run(run_id: str, status: str, tokens: int) -> RunRecord:
        return RunRecord(
            id=run_id,
            role="issue-remediator",
            provider="claude",
            model="m",
            machine="hub-a",
            repo="Runner_Dashboard",
            target_kind="issue",
            target_ref="5685",
            prompt="x",
            status=status,
            input_tokens=tokens,
            output_tokens=0,
            verification="verified",
        )

    cards = build_report_cards([run("b", "blocked", 300), run("s", "succeeded", 700)])
    fm = cards["fleet_measurement"]
    assert fm["current_blocked_share"] == pytest.approx(0.5)
    assert fm["current_tokens_per_completed_item"] == pytest.approx(1000.0)


def test_compare_rejects_bad_current():
    with pytest.raises((TypeError, ValueError)):
        compare_to_baseline({"total_runs": 1})  # type: ignore[arg-type]
    with pytest.raises((TypeError, ValueError)):
        compare_to_baseline(measure_window([]), baseline={**BASELINE_24H, "blocked_runs": 9999})  # type: ignore[arg-type]
