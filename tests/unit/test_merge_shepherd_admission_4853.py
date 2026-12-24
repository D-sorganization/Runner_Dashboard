"""Per-head admission logs and the two-sweep stall alert (#4853, panel th_72c8d05beb3c)."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
for _entry in (_REPO_ROOT / "backend", _REPO_ROOT / "scripts"):
    if str(_entry) not in sys.path:
        sys.path.insert(0, str(_entry))

import merge_shepherd_pass as msp  # noqa: E402
from coordination.merge_shepherd_admission import ELIGIBILITY_EVENT, spare_queue_capacity  # noqa: E402
from coordination.merge_shepherd_exact_head import HeadReviewPass  # noqa: E402

_REPO = "D-sorganization/Runner_Dashboard"
#: Anchored to the real clock, not a calendar date: the exact-head gate ages review
#: passes against the wall clock (72h TTL), so a hardcoded date silently expires and
#: every pass turns ``stale_unverified``. Sweeps advance from here via OBSERVED_AT.
_T0 = datetime.now(UTC).replace(microsecond=0)


def _node(number: int, **extra: object) -> dict:
    node = {
        "number": number,
        "title": f"pr {number}",
        "isDraft": False,
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "reviewDecision": "APPROVED",
        "headRefOid": f"{number:08x}",
        "additions": 12,
        "deletions": 3,
        "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": "SUCCESS"}}}]},
        "labels": {"nodes": []},
        "files": {"pageInfo": {"hasNextPage": False}, "nodes": [{"path": "docs/readme.md"}]},
        "mergeQueueEntry": None,
    }
    node.update(extra)
    return node


def _install(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    nodes: list[dict],
    *,
    arm_ok: bool,
    queue_depth: int = 0,
    live: bool = True,
) -> None:
    # Live execution is limited to the required holds mode (#5205), so this
    # admission test runs there and stubs the hub read it does not exercise.
    monkeypatch.setenv("MERGE_SHEPHERD_HUB_HOLDS", "required")
    monkeypatch.setattr(msp, "_resolve_hub_holds", lambda **_kwargs: ([], None))
    monkeypatch.setenv("MERGE_SHEPHERD_LIVE", "true" if live else "false")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "schedule")
    monkeypatch.setenv("MERGE_SHEPHERD_ADMISSION_STATE", str(tmp_path / "admission-state.json"))
    monkeypatch.setenv("MERGE_SHEPHERD_OBSERVED_AT", _T0.isoformat())
    # Eligibility needs a trusted clock (#5205); anchor it to the same sweep clock so a
    # test that advances OBSERVED_AT forward still reads as a young run.
    monkeypatch.setenv("MERGE_SHEPHERD_ENQUEUED_AT", (_T0 - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ"))
    monkeypatch.delenv("RUNNER_TOOL_CACHE", raising=False)

    def fetch(_owner: str, name: str, **_kwargs: object) -> dict:
        rows = nodes if name == "Runner_Dashboard" else []
        return {
            "repository": {
                "mergeQueue": {"entries": {"totalCount": queue_depth}},
                "armedPullRequests": {"totalCount": 0, "nodes": [], "pageInfo": {"hasNextPage": False}},
                "pullRequests": {"nodes": rows, "pageInfo": {"hasNextPage": False}},
            }
        }

    def passes(*_args: object, **kwargs: object) -> tuple[HeadReviewPass, ...]:
        repo = str(kwargs.get("repo") or (_args[1] if len(_args) > 1 else ""))
        if repo != "Runner_Dashboard":
            return ()
        return tuple(
            HeadReviewPass(
                pr=int(node["number"]), head_sha=node["headRefOid"], verdict="approve", recorded_at=_T0.isoformat()
            )
            for node in nodes
        )

    monkeypatch.setattr(msp, "_graphql", fetch)
    monkeypatch.setattr(msp, "_arm_via_guard", lambda *_a, **_k: {"exit_code": 0 if arm_ok else 1, "armed": arm_ok})
    monkeypatch.setattr("coordination.merge_shepherd_pass.collect_review_passes_from_store", passes)
    import automerge_guard

    monkeypatch.setattr(
        automerge_guard, "evaluate_hold", lambda *_a, **_k: SimpleNamespace(held=False, describe=lambda: "")
    )


def _at(monkeypatch: pytest.MonkeyPatch, minutes: int) -> None:
    moment = _T0 + timedelta(minutes=minutes)
    monkeypatch.setenv("MERGE_SHEPHERD_OBSERVED_AT", moment.isoformat())
    # The run clock advances with the sweep clock, so each sweep is a young run (#5205).
    monkeypatch.setenv("MERGE_SHEPHERD_ENQUEUED_AT", (moment - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ"))


@pytest.fixture
def capjson(capsys: pytest.CaptureFixture[str]):
    def run(tmp_path: Path) -> tuple[int, dict]:
        return msp.main(["--repo-root", str(tmp_path), "--json"]), json.loads(capsys.readouterr().out)

    return run


def test_main_separates_events_and_marks_incomplete_or_unknown_evidence(monkeypatch, tmp_path, capjson) -> None:
    truncated = _node(700, timelineItems={"pageInfo": {"hasPreviousPage": True, "hasNextPage": False}, "nodes": []})
    _install(monkeypatch, tmp_path, [truncated, _node(701, mergeable="UNKNOWN"), _node(702)], arm_ok=False)
    code, payload = capjson(tmp_path)
    events = payload["admission"]
    eligibility = [row for row in events if row["event"] == "eligibility_decision"]
    acks = [row for row in events if row["event"] == "enqueue_acknowledgement"]
    starts = [row for row in events if row["event"] == "merge_group_start"]
    assert eligibility and acks and starts
    assert all("acknowledged" not in row and "started" not in row for row in eligibility)
    assert all("eligible" not in row for row in acks)
    assert all({"event", "repo", "pr", "head_sha"} <= set(row) for row in events)
    by_pr = {row["pr"]: row for row in eligibility}
    assert (by_pr[700]["evidence"], by_pr[700]["eligible"]) == ("incomplete", False)
    assert (by_pr[701]["evidence"], by_pr[701]["eligible"]) == ("unknown", False)
    assert (by_pr[702]["evidence"], by_pr[702]["eligible"]) == ("complete", True)
    assert {row["pr"] for row in payload["armed"]} == {701, 702}
    assert len(acks) == 2
    ack = next(row for row in acks if row["pr"] == 701)
    assert ack["event"] == "enqueue_acknowledgement" and ack["repo"] == _REPO and ack["head_sha"] == "000002bd"
    assert ack["acknowledged"] is False and ack["exit_code"] == 1
    assert next(row for row in starts if row["pr"] == 702)["started"] is False
    assert payload["admission_stall"] is None
    assert code == 1


def test_stall_alert_fires_after_two_cron_intervals(monkeypatch, tmp_path, capjson) -> None:
    _install(monkeypatch, tmp_path, [_node(800)], arm_ok=False)
    for minutes in (0, 20):
        _at(monkeypatch, minutes)
        assert capjson(tmp_path)[1]["admission_stall"] is None
    _at(monkeypatch, 40)
    code, payload = capjson(tmp_path)
    stall = payload["admission_stall"]
    assert stall["event"] == "admission_stall"
    assert stall["window_minutes"] == 40
    assert stall["sweeps"] >= 2
    assert code == 2
    _at(monkeypatch, 60)
    assert capjson(tmp_path)[1]["admission_stall"] is not None  # re-alerts every sweep while stalled


def test_spare_capacity_fails_closed_without_queue_metrics() -> None:
    demand = [{"event": ELIGIBILITY_EVENT, "repo": _REPO, "eligible": True, "evidence": "complete"}]
    assert spare_queue_capacity(demand, [{"repo": _REPO}], [], threshold=5) is False
    assert spare_queue_capacity(demand, [{"repo": _REPO, "armed_count": 2}], [], threshold=5) is False
    assert spare_queue_capacity(demand, [{"repo": _REPO, "armed_count": 1, "queue_depth": 1}], [], threshold=5) is True


def test_stall_stays_closed_when_admission_makes_progress(monkeypatch, tmp_path, capjson) -> None:
    queued = _node(802, mergeQueueEntry={"position": 1, "state": "AWAITING_CHECKS"})
    _install(monkeypatch, tmp_path, [_node(801), queued], arm_ok=False)
    payload: dict = {}
    for minutes in (0, 20, 40):
        _at(monkeypatch, minutes)
        code, payload = capjson(tmp_path)
        assert payload["admission_stall"] is None
        assert code == 1
    start = next(row for row in payload["admission"] if row["event"] == "merge_group_start" and row["pr"] == 802)
    assert start["repo"] == _REPO and start["head_sha"] == "00000322"
    assert start["started"] is True and start["evidence"] == "complete" and start["state"] == "AWAITING_CHECKS"


def test_stall_stays_closed_without_spare_capacity_or_when_not_live(monkeypatch, tmp_path, capjson) -> None:
    _install(monkeypatch, tmp_path, [_node(810)], arm_ok=False, queue_depth=7)
    for minutes in (0, 20, 40):
        _at(monkeypatch, minutes)
        code, payload = capjson(tmp_path)
        assert payload["admission_stall"] is None and payload["armed"] == [] and _REPO in payload["backoff"]
        assert code == 0
    _install(monkeypatch, tmp_path, [_node(811)], arm_ok=False, live=False)
    for minutes in (0, 20, 40):
        _at(monkeypatch, minutes)
        _code, payload = capjson(tmp_path)
        assert payload["admission_stall"] is None and payload["live"] is False
