"""#4994: one merge-queue-bot ejection of an unchanged head stops every re-queuer.

The incident: UpstreamDrift#16375 head ``bfa8da01`` was ejected by
``github-merge-queue[bot]`` at 21:38:56Z (``failed_checks``) and the same head
was re-queued eight minutes later, so the queue ejected it a second time.
``is_stalled`` read any removal as "not queued", and no re-queue path consulted
the arm-refusals ledger or the ejecting actor.

These tests pin the two halves of the fix, failing first:

1. A single ``github-merge-queue[bot]`` ejection **on the current head** is
   enough to refuse an arm or a re-enqueue, until a new head commit is pushed.
2. Every observed ejection is written to ``arm-refusals.json`` atomically, so
   callers that only read the ledger (``safe_arm_pr.py``) block the same head
   even when the live timeline read is unavailable to them.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

import pytest

_MODULE_PATH = Path(__file__).resolve().parents[2] / "scripts" / "automerge_guard.py"
_SPEC = importlib.util.spec_from_file_location("automerge_guard", _MODULE_PATH)
assert _SPEC and _SPEC.loader
automerge_guard = importlib.util.module_from_spec(_SPEC)
sys.modules["automerge_guard"] = automerge_guard
_SPEC.loader.exec_module(automerge_guard)

pytestmark = pytest.mark.unit

FAKE_APP_TOKEN = "ghs_" + "A" * 36
RD_REPO = "D-sorganization/Runner_Dashboard"
HEAD_1 = "abc123def456abc123def456abc123def456abceff"  # pragma: allowlist secret
HEAD_2 = "def456abc123def456abc123def456abc123def4aa"  # pragma: allowlist secret
ARRIVED = "2026-12-07T08:00:00Z"
EJECTED_AT = "2026-12-07T09:00:00Z"
BOT = "github-merge-queue[bot]"
HUMAN = "dieterolson"
STOP = "ejection_cap_unchanged_head"


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GH_TOKEN", FAKE_APP_TOKEN)
    monkeypatch.delenv("AUTOMERGE_GUARD_REQUIRE_PASS", raising=False)
    monkeypatch.delenv("AUTO_ARM_REFUSALS_PATH", raising=False)


@pytest.fixture
def ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "arm-refusals.json"
    monkeypatch.setenv("AUTO_ARM_REFUSALS_PATH", str(path))
    return path


def _completed(stdout: str = "", returncode: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr="")


class FakeQueueGh:
    """Replays the reads of ``repo#7``: queue timeline rows carry the actor."""

    def __init__(
        self,
        *,
        head_sha: str = HEAD_1,
        arrived: str = ARRIVED,
        queue_rows: Sequence[tuple[str, str, str, str]] = (),
        comments: Sequence[dict[str, object]] = (),
        labels: Sequence[str] = (),
        base: str = "main",
    ) -> None:
        self.head_sha = head_sha
        self.arrived = arrived
        self.queue_rows = list(queue_rows)
        self.comments = list(comments)
        self.calls: list[list[str]] = []
        self.pull = {
            "draft": False,
            "labels": [{"name": label} for label in labels],
            "body": "",
            "user": {"login": "octocat"},
            "head": {"sha": head_sha, "ref": "feat/x", "repo": {"full_name": RD_REPO}},
            "base": {"ref": base, "repo": {"full_name": RD_REPO}},
            "node_id": "PR_node7",
            "comments": len(self.comments),
        }

    def __call__(self, cmd: Sequence[str]) -> subprocess.CompletedProcess[str]:
        argv = list(cmd)
        self.calls.append(argv)
        joined = " ".join(argv)
        if "graphql" in argv:
            return _completed('{"data": {}}')
        if "/rules/branches/" in joined:
            return _completed("merge_queue")
        if "/timeline" in joined and "head_ref_force_pushed" in joined:
            return _completed("")
        if "/timeline" in joined and "\\t" in joined:
            return _completed("\n".join("\t".join(row) for row in self.queue_rows))
        if "/timeline" in joined:
            return _completed("")
        if "/check-suites" in joined:
            return _completed(self.arrived)
        if "/files" in joined:
            return _completed("")
        if "/issues/" in joined and "/comments" in joined:
            return _completed(json.dumps(self.comments))
        if "/pulls/" in joined and "/commits" in joined:
            return _completed(
                json.dumps(
                    [
                        {
                            "sha": self.head_sha,
                            "author": {"login": "d-sorgclaudeagent[bot]"},
                            "commit": {
                                "message": "feat: x",
                                "committer": {"date": "2020-01-01T00:00:00Z"},
                                "tree": {"sha": "e" * 40},
                            },
                            "parents": [],
                        }
                    ]
                )
            )
        if "/pulls/" in joined and "/reviews" in joined:
            return _completed("[]")
        if "/pulls/" in joined and ".mergeable_state, .head.sha" in joined:
            return _completed(f"clean\n{self.head_sha}")
        if "/pulls/" in joined and ".head.sha" in joined:
            return _completed(self.head_sha)
        if "/pulls/" in joined and ".auto_merge != null" in joined:
            return _completed("false")
        if "/pulls/" in joined:
            return _completed(json.dumps(self.pull))
        raise AssertionError(f"unexpected gh call: {joined}")

    @property
    def enqueues(self) -> list[list[str]]:
        return [c for c in self.calls if "graphql" in c]

    def armed_heads(self) -> list[str]:
        return [
            next(arg for arg in call if arg.startswith("oid="))
            for call in self.enqueues
            if any(arg.startswith("oid=") for arg in call)
        ]


def _row(at: str, event: str, reason: str, actor: str) -> tuple[str, str, str, str]:
    return (at, event, reason, actor)


AUTHOR_LABEL = "agent-model:gpt-5-codex"


def _pass_comment(sha: str) -> dict[str, object]:
    """A certified independent exact-head PASS at ``sha`` (#4249/#4976)."""
    return {
        "body": (
            f"### Independent Exact-Head Acceptance Review (`seat` / `antigravity-Brick`) — Verdict: `PASS @{sha}`"
        ),
        "created_at": "2026-11-10T08:00:00Z",
        "user": {"login": "d-sorg-runner-dashboard[bot]"},
    }


# --------------------------------------------------------------------------
# queue_ejection_stop: cap 1, bot ejections only, current head only
# --------------------------------------------------------------------------


def _events(*rows: tuple[str, str, str, str]) -> list[dict[str, str]]:
    return [{"createdAt": at, "event": event, "reason": reason, "actor": actor} for at, event, reason, actor in rows]


def test_one_bot_ejection_on_the_current_head_stops_the_requeue() -> None:
    events = _events(_row(EJECTED_AT, "removed_from_merge_queue", "failed_checks", BOT))
    assert automerge_guard.queue_ejection_stop(events, [], head_committed_at=ARRIVED) == STOP


def test_one_human_ejection_does_not_spend_the_bot_cap() -> None:
    events = _events(_row(EJECTED_AT, "removed_from_merge_queue", "failed_checks", HUMAN))
    assert automerge_guard.queue_ejection_stop(events, [], head_committed_at=ARRIVED) == ""


def test_bot_ejection_before_the_current_head_does_not_stop_it() -> None:
    events = _events(_row("2026-12-07T07:00:00Z", "removed_from_merge_queue", "failed_checks", BOT))
    assert automerge_guard.queue_ejection_stop(events, [], head_committed_at=ARRIVED) == ""


def test_bot_manual_or_merged_removals_do_not_stop() -> None:
    for reason in ("MANUAL", "dequeued", "merged", "queue_cleared"):
        events = _events(_row(EJECTED_AT, "removed_from_merge_queue", reason, BOT))
        assert automerge_guard.queue_ejection_stop(events, [], head_committed_at=ARRIVED) == "", reason


def test_bot_add_events_and_missing_reasons_do_not_stop() -> None:
    events = _events(
        _row(EJECTED_AT, "added_to_merge_queue", "", BOT),
        _row(EJECTED_AT, "removed_from_merge_queue", "", BOT),
    )
    assert automerge_guard.queue_ejection_stop(events, [], head_committed_at=ARRIVED) == ""


def test_owner_retry_after_the_bot_ejection_still_lifts_the_stop() -> None:
    events = _events(_row(EJECTED_AT, "removed_from_merge_queue", "failed_checks", BOT))
    comments = [
        {
            "createdAt": "2026-12-07T10:00:00Z",
            "body": "re-queue authorized after the infra flake",
            "author": {"login": HUMAN},
        }
    ]
    assert automerge_guard.queue_ejection_stop(events, comments, head_committed_at=ARRIVED) == ""


# --------------------------------------------------------------------------
# recording: atomic, keyed ledger entry with the ejection stamp
# --------------------------------------------------------------------------


def test_recording_writes_the_keyed_entry_with_the_ejection_fields(ledger: Path) -> None:
    assert automerge_guard.record_queue_ejection(
        RD_REPO, 7, head_sha=HEAD_1, ejected_at=EJECTED_AT, reason="failed_checks", path=ledger
    )
    payload = json.loads(ledger.read_text(encoding="utf-8"))
    key = f"{RD_REPO}#7@{HEAD_1[:12]}"
    assert payload[key]["repo"] == RD_REPO
    assert payload[key]["pr"] == 7
    assert payload[key]["head_sha"] == HEAD_1
    assert payload[key]["reason"] == "failed_checks"
    assert payload[key]["ejected_at"] == EJECTED_AT
    assert payload[key]["recorded_at"]
    # The suite's isolation fixture puts ``gh-config`` in this same directory.
    assert sorted(p.name for p in ledger.parent.iterdir() if p.name.startswith("arm-refusals")) == [ledger.name]


def test_recording_appends_to_the_flat_refusals_list_shape(tmp_path: Path) -> None:
    path = tmp_path / "arm-refusals.json"
    earlier = {"repo": RD_REPO, "pr": 8, "head_sha": HEAD_2, "reason": "other"}
    path.write_text(json.dumps({"refusals": [earlier]}), encoding="utf-8")
    assert automerge_guard.record_queue_ejection(
        RD_REPO, 7, head_sha=HEAD_1, ejected_at=EJECTED_AT, reason="failed_checks", path=path
    )
    rows = json.loads(path.read_text(encoding="utf-8"))["refusals"]
    assert rows[0] == earlier
    assert rows[-1]["repo"] == RD_REPO
    assert rows[-1]["pr"] == 7
    assert rows[-1]["head_sha"] == HEAD_1
    assert rows[-1]["ejected_at"] == EJECTED_AT


def test_recording_an_existing_key_leaves_the_file_untouched(tmp_path: Path) -> None:
    path = tmp_path / "arm-refusals.json"
    key = f"{RD_REPO}#7@{HEAD_1[:12]}"
    existing = {key: {"repo": RD_REPO, "pr": 7, "head_sha": HEAD_1, "reason": "earlier"}}
    path.write_text(json.dumps(existing), encoding="utf-8")
    assert not automerge_guard.record_queue_ejection(
        RD_REPO, 7, head_sha=HEAD_1, ejected_at=EJECTED_AT, reason="failed_checks", path=path
    )
    assert json.loads(path.read_text(encoding="utf-8")) == existing


def test_recording_without_a_configured_ledger_writes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    assert (
        automerge_guard.record_queue_ejection(
            RD_REPO, 7, head_sha=HEAD_1, ejected_at=EJECTED_AT, reason="failed_checks"
        )
        is False
    )
    assert [p for p in tmp_path.iterdir() if p.name.startswith("arm-refusals")] == []


def test_ledger_refusal_matches_the_recorded_head(tmp_path: Path) -> None:
    path = tmp_path / "arm-refusals.json"
    automerge_guard.record_queue_ejection(
        RD_REPO, 7, head_sha=HEAD_1, ejected_at=EJECTED_AT, reason="failed_checks", path=path
    )
    assert automerge_guard.ledger_refusal_reason(RD_REPO, 7, HEAD_1, path=path) == STOP
    assert automerge_guard.ledger_refusal_reason(RD_REPO, 7, HEAD_2, path=path) == ""
    assert automerge_guard.ledger_refusal_reason(RD_REPO, 8, HEAD_1, path=path) == ""


def test_ledger_refusal_is_empty_for_a_missing_or_corrupt_file(tmp_path: Path) -> None:
    missing = tmp_path / "none.json"
    assert automerge_guard.ledger_refusal_reason(RD_REPO, 7, HEAD_1, path=missing) == ""
    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{not json", encoding="utf-8")
    assert automerge_guard.ledger_refusal_reason(RD_REPO, 7, HEAD_1, path=corrupt) == ""


# --------------------------------------------------------------------------
# requeue_suppression_reason: the shared arm/re-enqueue gate
# --------------------------------------------------------------------------


def test_suppression_gate_refuses_one_bot_ejection_at_the_head(ledger: Path) -> None:
    fake = FakeQueueGh(queue_rows=[_row(EJECTED_AT, "removed_from_merge_queue", "failed_checks", BOT)])
    reason = automerge_guard.requeue_suppression_reason(RD_REPO, 7, head_sha=HEAD_1, runner=fake)
    assert reason == STOP
    payload = json.loads(ledger.read_text(encoding="utf-8"))
    assert payload[f"{RD_REPO}#7@{HEAD_1[:12]}"]["ejected_at"] == EJECTED_AT


def test_suppression_gate_allows_a_single_human_ejection(ledger: Path) -> None:
    fake = FakeQueueGh(queue_rows=[_row(EJECTED_AT, "removed_from_merge_queue", "failed_checks", HUMAN)])
    assert automerge_guard.requeue_suppression_reason(RD_REPO, 7, head_sha=HEAD_1, runner=fake) == ""


def test_suppression_gate_allows_a_new_head_after_the_ejection(ledger: Path) -> None:
    fake = FakeQueueGh(
        head_sha=HEAD_2,
        arrived="2026-12-07T09:30:00Z",
        queue_rows=[_row(EJECTED_AT, "removed_from_merge_queue", "failed_checks", BOT)],
    )
    assert automerge_guard.requeue_suppression_reason(RD_REPO, 7, head_sha=HEAD_2, runner=fake) == ""


def test_suppression_gate_blocks_from_the_ledger_alone(ledger: Path) -> None:
    automerge_guard.record_queue_ejection(
        RD_REPO, 7, head_sha=HEAD_1, ejected_at=EJECTED_AT, reason="failed_checks", path=ledger
    )
    fake = FakeQueueGh()
    assert automerge_guard.requeue_suppression_reason(RD_REPO, 7, head_sha=HEAD_1, runner=fake) == STOP


# --------------------------------------------------------------------------
# enqueue_stalled_pr: no GraphQL enqueue for the ejected unchanged head
# --------------------------------------------------------------------------


def test_enqueue_refuses_one_bot_ejection_and_records_it(ledger: Path) -> None:
    fake = FakeQueueGh(queue_rows=[_row(EJECTED_AT, "removed_from_merge_queue", "failed_checks", BOT)])
    result = automerge_guard.enqueue_stalled_pr(RD_REPO, 7, runner=fake)
    assert result.armed is False
    assert STOP in result.detail
    assert fake.enqueues == []
    assert f"{RD_REPO}#7@{HEAD_1[:12]}" in json.loads(ledger.read_text(encoding="utf-8"))


def test_enqueue_blocks_the_same_head_from_the_ledger_without_live_events(ledger: Path) -> None:
    automerge_guard.record_queue_ejection(
        RD_REPO, 7, head_sha=HEAD_1, ejected_at=EJECTED_AT, reason="failed_checks", path=ledger
    )
    fake = FakeQueueGh()
    result = automerge_guard.enqueue_stalled_pr(RD_REPO, 7, runner=fake)
    assert result.armed is False
    assert STOP in result.detail
    assert fake.enqueues == []


def test_enqueue_allows_requeue_once_a_new_head_is_pushed(ledger: Path) -> None:
    automerge_guard.record_queue_ejection(
        RD_REPO, 7, head_sha=HEAD_1, ejected_at=EJECTED_AT, reason="failed_checks", path=ledger
    )
    # Since #5064 admission itself needs the #4976 exact-head PASS, so the new
    # head carries the certified verdict a reviewer would have posted.
    fake = FakeQueueGh(
        head_sha=HEAD_2,
        arrived="2026-12-07T09:30:00Z",
        queue_rows=[_row(EJECTED_AT, "removed_from_merge_queue", "failed_checks", BOT)],
        comments=[_pass_comment(HEAD_2)],
        labels=[AUTHOR_LABEL],
    )
    result = automerge_guard.enqueue_stalled_pr(RD_REPO, 7, runner=fake)
    assert result.armed is True
    assert fake.armed_heads() == [f"oid={HEAD_2}"]
