"""#4990: subq-snap-1.3 log-only PR triage / hold-conflict shadow.

The shadow never changes a decision, mutates the node, raises into the pass,
or takes anywhere near a second.
"""

from __future__ import annotations

import copy
import logging
import time
from typing import Any

import pytest
from coordination.merge_shepherd_pass import plan_repo_pass
from coordination.subq_snap_shadow import (
    ENV_MODE,
    SHADOW_VERSION,
    SnapVerdict,
    agrees,
    enabled,
    from_node,
    observe_pr,
    snap,
)

from tests.unit.test_merge_shepherd_pass import _open_pr_node, _review_pass

REPO = "D-sorganization/Runner_Dashboard"
SHADOW_LOGGER = "dashboard.coordination.subq_snap_shadow"


def _node(number: int = 400, **overrides: Any) -> dict[str, Any]:
    node = _open_pr_node(number)
    node.update(overrides)
    return node


def _labels(*names: str) -> dict[str, Any]:
    return {"nodes": [{"name": name} for name in names]}


def _checks(state: str) -> dict[str, Any]:
    return {"nodes": [{"commit": {"statusCheckRollup": {"state": state}}}]}


@pytest.mark.parametrize("raw", [None, "1", "true", "YES", " on ", "shadow"])
def test_shadow_mode_is_on_for_rollout_tokens(monkeypatch: pytest.MonkeyPatch, raw: str | None) -> None:
    if raw is None:
        monkeypatch.delenv(ENV_MODE, raising=False)
    else:
        monkeypatch.setenv(ENV_MODE, raw)
    assert enabled() is True


@pytest.mark.parametrize("raw", ["0", "false", "off", "live", "maybe"])
def test_shadow_mode_is_off_for_every_other_token(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    monkeypatch.setenv(ENV_MODE, raw)
    assert enabled() is False


def test_from_node_reads_the_shepherd_graphql_shape() -> None:
    node = _node(
        401,
        title="feat: x",
        labels=_labels("do-not-merge"),
        mergeQueueEntry={"position": 3, "state": "QUEUED"},
        autoMergeRequest={"enabledAt": "2026-12-07T00:00:00Z"},
        commits=_checks("FAILURE"),
    )

    snapshot = from_node(node, repo=REPO)

    assert snapshot.repo == REPO
    assert snapshot.pr == 401
    assert snapshot.title == "feat: x"
    assert snapshot.labels == ("do-not-merge",)
    assert snapshot.in_merge_queue is True
    assert snapshot.has_auto_merge is True
    assert snapshot.checks_state == "FAILURE"
    assert snapshot.is_draft is False


def test_a_hold_label_wins_over_red_checks_and_names_the_label() -> None:
    signal = snap(_node(402, labels=_labels("do-not-merge"), commits=_checks("FAILURE")), repo=REPO)

    assert signal.verdict is SnapVerdict.HELD
    assert signal.reason == "label_do_not_merge"


def test_hold_labels_are_matched_case_insensitively() -> None:
    signal = snap(_node(403, labels=_labels("Needs-Owner")), repo=REPO)

    assert signal.verdict is SnapVerdict.HELD
    assert signal.reason == "label_needs_owner"


def test_a_title_hold_is_detected_even_without_a_label() -> None:
    signal = snap(_node(404, title="HOLD: do not merge"), repo=REPO)

    assert signal.verdict is SnapVerdict.HELD
    assert signal.reason == "title_hold"


def test_changes_requested_is_red() -> None:
    signal = snap(_node(405, reviewDecision="CHANGES_REQUESTED"), repo=REPO)

    assert signal.verdict is SnapVerdict.RED
    assert signal.reason == "changes_requested"


def test_a_non_clean_merge_state_is_red() -> None:
    signal = snap(_node(406, mergeStateStatus="DIRTY"), repo=REPO)

    assert signal.verdict is SnapVerdict.RED
    assert signal.reason == "merge_state_dirty"


@pytest.mark.parametrize(("state", "reason"), [("FAILURE", "checks_failed"), ("ERROR", "checks_error")])
def test_failing_or_errored_checks_are_red(state: str, reason: str) -> None:
    signal = snap(_node(407, commits=_checks(state)), repo=REPO)

    assert signal.verdict is SnapVerdict.RED
    assert signal.reason == reason


def test_a_draft_is_a_shadow_skip() -> None:
    signal = snap(_node(408, isDraft=True), repo=REPO)

    assert signal.verdict is SnapVerdict.DRAFT
    assert signal.reason == "draft"


def test_a_queued_or_auto_merged_pr_is_queued_not_skipped() -> None:
    signal = snap(_node(409, autoMergeRequest={"enabledAt": "2026-12-07T00:00:00Z"}), repo=REPO)

    assert signal.verdict is SnapVerdict.QUEUED
    assert signal.reason == ""


def test_a_clean_pr_falls_through_to_triage() -> None:
    signal = snap(_node(410), repo=REPO)

    assert signal.verdict is SnapVerdict.TRIAGE
    assert signal.reason == ""


def test_agrees_compares_only_skip_versus_no_skip() -> None:
    hold = snap(_node(411, labels=_labels("do-not-merge")), repo=REPO)
    clean = snap(_node(412), repo=REPO)

    assert agrees(hold, "label_do_not_merge") is True
    assert agrees(hold, "hub_hold") is True
    assert agrees(hold, "") is False
    assert agrees(clean, "") is True
    assert agrees(clean, "checks_failed") is False


def test_observe_pr_is_silent_when_the_shadow_is_off(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv(ENV_MODE, "off")
    caplog.set_level(logging.DEBUG, logger=SHADOW_LOGGER)

    assert observe_pr(repo=REPO, node=_node(413), authoritative_reason="") is None
    assert not [record for record in caplog.records if record.name == SHADOW_LOGGER]


def test_observe_pr_logs_one_structured_shadow_line(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger=SHADOW_LOGGER)

    signal = observe_pr(repo=REPO, node=_node(414), authoritative_reason="")

    assert signal is not None
    assert signal.verdict is SnapVerdict.TRIAGE
    lines = [record.getMessage() for record in caplog.records if record.name == SHADOW_LOGGER]
    assert len(lines) == 1
    line = lines[0]
    assert line.startswith("subq_snap ")
    assert f"version={SHADOW_VERSION}" in line
    assert "pr=414" in line
    assert "verdict=triage" in line
    assert "agree=true" in line
    assert "hold_conflict=false" in line
    assert "fail_open=false" in line


def test_observe_pr_flags_a_hold_the_authoritative_filter_missed(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger=SHADOW_LOGGER)

    observe_pr(repo=REPO, node=_node(415, title="HOLD: do not merge"), authoritative_reason="")

    line = next(r.getMessage() for r in caplog.records if r.name == SHADOW_LOGGER)
    assert "verdict=hold" in line
    assert "agree=false" in line
    assert "hold_conflict=true" in line


def test_observe_pr_never_mutates_the_node() -> None:
    node = _node(416, labels=_labels("do-not-merge"), commits=_checks("FAILURE"))
    before = copy.deepcopy(node)

    observe_pr(repo=REPO, node=node, authoritative_reason="label_do_not_merge")

    assert node == before


def test_observe_pr_fails_open_on_a_malformed_node(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger=SHADOW_LOGGER)

    assert observe_pr(repo=REPO, node={"number": "not-a-number"}, authoritative_reason="") is None
    line = next(r.getMessage() for r in caplog.records if r.name == SHADOW_LOGGER)
    assert "fail_open=true" in line


def test_snap_is_sub_second_for_a_realistic_batch() -> None:
    node = _node(417, labels=_labels("do-not-merge"))

    started = time.perf_counter()
    for _ in range(2_000):
        snap(node, repo=REPO)
    elapsed = time.perf_counter() - started

    assert elapsed < 1.0


def test_plan_repo_pass_decisions_are_unchanged_with_the_shadow_on(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    nodes = [
        _node(418, labels=_labels("do-not-merge")),
        _node(419, title="HOLD: do not merge"),
        _node(420),
        _node(421, isDraft=True),
    ]

    def _plan() -> tuple[list[Any], list[dict[str, Any]]]:
        actions, skips, backoff = plan_repo_pass(
            REPO,
            copy.deepcopy(nodes),
            skip_list=frozenset(),
            holds=(),
            armed_count=0,
            queue_depth=0,
            live=False,
            review_passes=[_review_pass(int(n["number"]), str(n["headRefOid"])) for n in nodes],
        )
        assert backoff is False
        return actions, skips

    monkeypatch.setenv(ENV_MODE, "off")
    off_actions, off_skips = _plan()

    caplog.set_level(logging.INFO, logger=SHADOW_LOGGER)
    monkeypatch.setenv(ENV_MODE, "shadow")
    on_actions, on_skips = _plan()

    assert on_actions == off_actions
    assert on_skips == off_skips
    assert len([r for r in caplog.records if r.name == SHADOW_LOGGER]) == len(nodes)
