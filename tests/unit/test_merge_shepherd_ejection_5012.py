"""#5012: the shepherd refuses a same-head merge-queue eviction and records it."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from coordination.merge_shepherd import same_head_bot_ejection_stop
from coordination.merge_shepherd_pass import OPEN_PRS_QUERY, plan_repo_pass

from tests.unit.test_merge_shepherd_pass import _open_pr_node, _review_pass

REPO = "D-sorganization/Runner_Dashboard"
HEAD_AT = "2026-11-14T21:35:50Z"
EARLIER = "2026-11-14T20:00:00Z"
LATER = "2026-11-15T01:12:40Z"
STOP = "ejection_cap_unchanged_head"
ENV = "AUTO_ARM_REFUSALS_PATH"


def _removal(at: str, *, reason: str = "failed_checks", login: str = "github-merge-queue") -> dict[str, Any]:
    return {"createdAt": at, "reason": reason, "actor": {"login": login}}


def _proven_removal(at: str) -> dict[str, Any]:
    """A bot removal whose merge-group checks were read and all passed.

    It is not ``unknown`` (#5271), so the ejection stop is what decides it.
    """
    removal = _removal(at)
    removal["beforeCommit"] = {
        "oid": "m" * 40,
        "checkSuites": {
            "nodes": [
                {
                    "conclusion": "SUCCESS",
                    "workflowRun": {"event": "merge_group", "databaseId": 1},
                    "checkRuns": {"nodes": [{"name": "queue check", "conclusion": "SUCCESS"}]},
                }
            ]
        },
    }
    return removal


def _node(number: int, removals: list[dict[str, Any]], *, head_at: str = HEAD_AT) -> dict[str, Any]:
    node = _open_pr_node(number)
    node["commits"]["nodes"][0]["commit"]["committedDate"] = head_at
    node["timelineItems"] = {"nodes": removals}
    return node


def _plan(nodes: list[dict[str, Any]]) -> tuple[list[Any], list[dict[str, Any]]]:
    passes = [_review_pass(node["number"], node["headRefOid"]) for node in nodes]
    actions, skips, backoff = plan_repo_pass(
        REPO,
        nodes,
        skip_list=frozenset(),
        holds=(),
        armed_count=0,
        queue_depth=0,
        live=False,
        review_passes=passes,
    )
    assert backoff is False
    return actions, skips


def _ledger_rows(path: Path) -> list[dict[str, Any]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return data if isinstance(data, list) else list(data.values())


def test_open_pr_query_asks_who_removed_the_pr() -> None:
    assert "actor { login }" in OPEN_PRS_QUERY


def test_one_bot_ejection_of_the_unchanged_head_is_the_stop() -> None:
    assert same_head_bot_ejection_stop([_removal(LATER)], [], head_committed_at=HEAD_AT) == STOP


def test_a_human_dequeue_is_not_a_bot_ejection() -> None:
    events = [_removal(LATER, reason="manual", login="dieterolson")]
    assert same_head_bot_ejection_stop(events, [], head_committed_at=HEAD_AT) == ""


def test_an_ejection_of_an_older_head_is_not_the_stop() -> None:
    assert same_head_bot_ejection_stop([_removal(EARLIER)], [], head_committed_at=HEAD_AT) == ""


def test_a_bot_ejection_blocks_the_auto_arm_action() -> None:
    actions, skips = _plan([_node(100, [_proven_removal(LATER)])])
    assert actions == []
    assert {"repo": REPO, "pr": 100, "reason": STOP} in skips


def test_a_human_dequeue_still_arms() -> None:
    actions, _ = _plan([_node(101, [_removal(LATER, reason="manual", login="dieterolson")])])
    assert [action.pr_number for action in actions] == [101]


def test_a_bot_ejection_of_an_older_head_still_arms() -> None:
    actions, _ = _plan([_node(102, [_removal(EARLIER)])])
    assert [action.pr_number for action in actions] == [102]


def test_a_ledger_entry_for_this_head_blocks_the_auto_arm_action(tmp_path: Path, monkeypatch) -> None:
    ledger = tmp_path / "arm-refusals.json"
    ledger.write_text(
        json.dumps(
            {
                "refusals": [
                    {
                        "repo": REPO,
                        "pr": 103,
                        "head_sha": "00000067",
                        "reason": "failed_checks",
                        "ejected_at": LATER,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv(ENV, str(ledger))

    actions, skips = _plan([_node(103, [])])
    assert actions == []
    assert {"repo": REPO, "pr": 103, "reason": STOP} in skips


def test_a_detected_bot_ejection_is_recorded_for_every_armer(tmp_path: Path, monkeypatch) -> None:
    ledger = tmp_path / "arm-refusals.json"
    monkeypatch.setenv(ENV, str(ledger))

    actions, _ = _plan([_node(104, [_proven_removal(LATER)])])
    assert actions == []
    rows = _ledger_rows(ledger)
    assert len(rows) == 1
    assert (rows[0]["repo"], rows[0]["pr"], rows[0]["head_sha"]) == (REPO, 104, "00000068")
    assert rows[0]["reason"] == "failed_checks"
