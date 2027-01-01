"""#4976: exact-head PASS gate and the 2-ejection same-head stop in the arm path.

Two enforcement gaps, both replayed by these failing-first tests:

1. ``arm_auto_merge`` armed unreviewed heads on the protected fleet mains
   (UpstreamDrift / Runner_Dashboard / Repository_Management) whenever the
   caller omitted ``require_pass`` — and the status check still reported exit
   0 for such a head, so callers read it as "safe to arm" (#4976).
2. The merge-queue planner honours ``BOUNCE_LIMIT`` but the guard's arm gate
   never counted queue ejections, so an unchanged head that merge-group
   failed twice was re-armed after every event until it finally merged or
   the loop was noticed (#4976, structurally blocking the re-queue loop).
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

import pytest
from coordination.merge_shepherd import BOUNCE_LIMIT, same_head_ejection_stop

# scripts/ is not a package: load by path and register before exec_module or
# the module's dataclasses cannot resolve their own namespace.
_MODULE_PATH = Path(__file__).resolve().parents[2] / "scripts" / "automerge_guard.py"
_SPEC = importlib.util.spec_from_file_location("automerge_guard", _MODULE_PATH)
assert _SPEC and _SPEC.loader
automerge_guard = importlib.util.module_from_spec(_SPEC)
sys.modules["automerge_guard"] = automerge_guard
_SPEC.loader.exec_module(automerge_guard)

FAKE_APP_TOKEN = "ghs_" + "A" * 36

RD_REPO = "D-sorganization/Runner_Dashboard"
UD_REPO = "D-sorganization/UpstreamDrift"
RM_REPO = "D-sorganization/Repository_Management"
HEAD_SHA = "abc123def456abc123def456abc123def456abceff"  # pragma: allowlist secret
ARRIVED = "2026-12-05T08:00:00Z"
PASS_AT = "2026-12-05T09:00:00Z"
EJECT_1 = "2026-12-05T10:00:00Z"
EJECT_2 = "2026-12-05T11:00:00Z"


@pytest.fixture(autouse=True)
def _app_token_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GH_TOKEN", FAKE_APP_TOKEN)
    monkeypatch.delenv("AUTOMERGE_GUARD_REQUIRE_PASS", raising=False)


def _completed(stdout: str = "", returncode: int = 0, stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


def _pass_comment() -> dict[str, object]:
    return {
        "body": (
            f"### Independent Exact-Head Acceptance Review (`seat` / `antigravity-Brick`) — Verdict: `PASS @{HEAD_SHA}`"
        ),
        "created_at": PASS_AT,
        "user": {"login": "d-sorg-runner-dashboard[bot]"},
    }


def _retry_comment(at: str = "2026-12-05T12:00:00Z") -> dict[str, object]:
    return {
        "body": "owner direction: re-queue authorized for this head",
        "created_at": at,
        "user": {"login": "dieterolson"},
    }


class FakeGh4976:
    """Replays the gh reads one arm of ``repo#7`` performs, pinning the head."""

    def __init__(
        self,
        *,
        repo: str = "o/r",
        labels: Sequence[str] = ("agent-model:codex-desk-001",),
        issue_comments: Sequence[dict[str, object]] = (),
        queue_events: Sequence[tuple[str, str]] = (),
        head_arrived: str = ARRIVED,
        merge_returncode: int = 0,
    ) -> None:
        self.repo = repo
        self.pull = {
            "draft": False,
            "labels": [{"name": name} for name in labels],
            "body": "",
            "user": {"login": "octocat"},
            "head": {"sha": HEAD_SHA, "ref": "feat/x", "repo": {"full_name": repo}},
            "base": {"ref": "main", "repo": {"full_name": repo}},
            "node_id": "PR_node7",
            "comments": len(list(issue_comments)),
        }
        self.issue_comments = list(issue_comments)
        self.queue_events = list(queue_events)
        self.head_arrived = head_arrived
        self.merge_returncode = merge_returncode
        self.calls: list[list[str]] = []

    def __call__(self, cmd: Sequence[str]) -> subprocess.CompletedProcess[str]:
        argv = list(cmd)
        self.calls.append(argv)
        joined = " ".join(argv)
        if "pr" in argv and "merge" in argv:
            return _completed(
                returncode=self.merge_returncode,
                stderr="merge boom" if self.merge_returncode else "",
            )
        if "/timeline" in joined and "head_ref_force_pushed" in joined:
            return _completed("")
        if "/timeline" in joined and "added_to_merge_queue" in joined:
            return _completed(
                "\n".join(f"{at}\tremoved_from_merge_queue\t{reason}" for at, reason in self.queue_events)
            )
        if "/timeline" in joined:
            return _completed("")
        if "/check-suites" in joined:
            return _completed(self.head_arrived)
        if "/files" in joined:
            return _completed("")
        if "/issues/" in joined and "/comments" in joined:
            return _completed(json.dumps(self.issue_comments))
        if "/pulls/" in joined and "/commits" in joined:
            row = {
                "sha": HEAD_SHA,
                "author": {"login": "d-sorgclaudeagent[bot]"},
                "commit": {
                    "message": "feat: gate",
                    "committer": {"date": "2020-01-01T00:00:00Z"},
                    "tree": {"sha": "e" * 40},
                },
                "parents": [],
            }
            return _completed(json.dumps([row]))
        if "/pulls/" in joined and "/reviews" in joined:
            return _completed("[]")
        if "/pulls/" in joined and ".head.sha" in joined:
            return _completed(HEAD_SHA)
        if "/pulls/" in joined and ".auto_merge != null" in joined:
            return _completed("false")
        if "/pulls/" in joined:
            return _completed(json.dumps(self.pull))
        raise AssertionError(f"unexpected gh call: {joined}")

    @property
    def merge_calls(self) -> list[list[str]]:
        return [c for c in self.calls if "merge" in c and "--auto" in c]


def _ev(at: str, reason: str) -> dict[str, str]:
    return {"createdAt": at, "reason": reason}


def _comment(author: str, body: str, at: str) -> dict[str, object]:
    return {"createdAt": at, "body": body, "author": {"login": author}}


# --------------------------------------------------------------------------
# canonical same-head ejection stop (#4976)
# --------------------------------------------------------------------------


def test_two_same_head_ejections_stop_the_requeue() -> None:
    assert (
        same_head_ejection_stop(
            [_ev(EJECT_1, "failed_checks"), _ev(EJECT_2, "merge_conflict")],
            [],
            head_committed_at=ARRIVED,
        )
        == "ejection_cap_unchanged_head"
    )


def test_one_ejection_is_still_requeueable() -> None:
    assert same_head_ejection_stop([_ev(EJECT_1, "failed_checks")], [], head_committed_at=ARRIVED) == ""


def test_unknown_ejection_reason_counts_like_the_bounce_budget() -> None:
    assert same_head_ejection_stop([_ev(EJECT_1, "something_new")] * BOUNCE_LIMIT, [], head_committed_at=ARRIVED)


def test_manual_dequeues_never_spend_the_ejection_cap() -> None:
    events = [_ev(EJECT_1, "MANUAL"), _ev(EJECT_2, "dequeued")]
    assert same_head_ejection_stop(events, [], head_committed_at=ARRIVED) == ""


@pytest.mark.parametrize("reason", ["merged", "already_merged", "queue_cleared", "roll_back"])
def test_neutral_removals_never_spend_the_ejection_cap(reason: str) -> None:
    assert same_head_ejection_stop([_ev(EJECT_1, reason), _ev(EJECT_2, reason)], [], head_committed_at=ARRIVED) == ""


def test_ejections_before_the_current_head_do_not_count() -> None:
    events = [_ev("2026-12-05T06:00:00Z", "failed_checks"), _ev("2026-12-05T07:00:00Z", "failed_checks")]
    assert same_head_ejection_stop(events, [], head_committed_at=ARRIVED) == ""


def test_added_events_and_missing_stamps_are_not_ejections() -> None:
    events = [{"createdAt": EJECT_1, "reason": ""}, {"reason": "failed_checks"}, _ev("", "failed_checks")] * 2
    assert same_head_ejection_stop(events, [], head_committed_at=ARRIVED) == ""


def test_authorized_retry_after_the_last_ejection_lifts_the_stop() -> None:
    comments = [_comment("dieterolson", "re-queue authorized after the infra flake", "2026-12-05T12:00:00Z")]
    events = [_ev(EJECT_1, "failed_checks"), _ev(EJECT_2, "failed_checks")]
    assert same_head_ejection_stop(events, comments, head_committed_at=ARRIVED) == ""


def test_authorized_retry_before_the_last_ejection_does_not_lift() -> None:
    comments = [_comment("dieterolson", "re-queue authorized", "2026-12-05T10:30:00Z")]
    events = [_ev(EJECT_1, "failed_checks"), _ev(EJECT_2, "failed_checks")]
    assert same_head_ejection_stop(events, comments, head_committed_at=ARRIVED)


def test_other_logins_cannot_lift_the_ejection_stop() -> None:
    comments = [_comment("d-sorgqwenagent[bot]", "re-queue authorized", "2026-12-05T12:00:00Z")]
    events = [_ev(EJECT_1, "failed_checks"), _ev(EJECT_2, "failed_checks")]
    assert same_head_ejection_stop(events, comments, head_committed_at=ARRIVED)


# --------------------------------------------------------------------------
# gate wiring: fleet mains require the exact-head PASS (#4976)
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("repo", "base", "expected"),
    [
        (RD_REPO, "main", True),
        (UD_REPO, "main", True),
        (RM_REPO, "main", True),
        ("d-sorganization/runner-dashboard", "main", True),
        ("D-sorganization/Runner_Dashboard", "release", False),
        ("D-sorganization/Gasification_Model", "main", False),
        ("o/r", "main", False),
    ],
)
def test_pass_gate_repo_matrix(repo: str, base: str, expected: bool) -> None:
    assert automerge_guard.pass_gate_required(repo, base) is expected


def test_arm_fleet_main_without_pass_refused_even_without_the_flag() -> None:
    fake = FakeGh4976(repo=RD_REPO, labels=())
    result = automerge_guard.arm_auto_merge(RD_REPO, 7, runner=fake)
    assert result.armed is False
    assert "no independent PASS recorded at head" in result.detail
    assert fake.merge_calls == []


def test_arm_unprotected_repo_keeps_the_opt_in_semantics() -> None:
    fake = FakeGh4976(labels=())
    result = automerge_guard.arm_auto_merge("o/r", 7, runner=fake)
    assert result.armed is True
    assert result.pass_missing is True


def test_two_same_head_ejections_refuse_arm_at_the_passed_head() -> None:
    fake = FakeGh4976(
        repo=RD_REPO,
        issue_comments=[_pass_comment()],
        queue_events=[(EJECT_1, "failed_checks"), (EJECT_2, "failed_checks")],
    )
    result = automerge_guard.arm_auto_merge(RD_REPO, 7, require_pass=True, runner=fake)
    assert result.armed is False
    assert "re-queue suppressed" in result.detail
    assert "ejection_cap_unchanged_head" in result.detail
    assert fake.merge_calls == []


def test_single_ejection_still_arms_once() -> None:
    fake = FakeGh4976(repo=RD_REPO, issue_comments=[_pass_comment()], queue_events=[(EJECT_1, "failed_checks")])
    result = automerge_guard.arm_auto_merge(RD_REPO, 7, require_pass=True, runner=fake)
    assert result.armed is True
    assert len(fake.merge_calls) == 1


def test_owner_retry_authorization_lifts_the_ejection_stop_for_arm() -> None:
    fake = FakeGh4976(
        repo=RD_REPO,
        issue_comments=[_pass_comment(), _retry_comment()],
        queue_events=[(EJECT_1, "failed_checks"), (EJECT_2, "failed_checks")],
    )
    result = automerge_guard.arm_auto_merge(RD_REPO, 7, require_pass=True, runner=fake)
    assert result.armed is True


def test_new_push_clears_the_ejection_stop_for_arm() -> None:
    fake = FakeGh4976(
        repo=RD_REPO,
        issue_comments=[_pass_comment()],
        queue_events=[(EJECT_1, "failed_checks"), (EJECT_2, "failed_checks")],
        head_arrived="2026-12-05T11:30:00Z",
    )
    result = automerge_guard.arm_auto_merge(RD_REPO, 7, require_pass=True, runner=fake)
    assert result.armed is True


# --------------------------------------------------------------------------
# status check: exit 0 must really mean safe to arm (#4976)
# --------------------------------------------------------------------------


@pytest.mark.parametrize("repo", [RD_REPO, UD_REPO, RM_REPO])
def test_cli_status_blocks_unreviewed_fleet_main(repo: str, capsys: pytest.CaptureFixture[str]) -> None:
    fake = FakeGh4976(repo=repo, labels=())
    assert automerge_guard.main([repo, "7"], runner=fake) == 1
    assert "no independent PASS recorded at head" in capsys.readouterr().out


def test_cli_status_still_open_for_unreviewed_other_repo(capsys: pytest.CaptureFixture[str]) -> None:
    assert automerge_guard.main(["o/r", "7"], runner=FakeGh4976(labels=())) == 0
    assert "no hold in effect" in capsys.readouterr().out


def test_cli_status_allows_fleet_main_with_pass_at_head(capsys: pytest.CaptureFixture[str]) -> None:
    fake = FakeGh4976(repo=RD_REPO, issue_comments=[_pass_comment()])
    assert automerge_guard.main([RD_REPO, "7"], runner=fake) == 0
    assert "no hold in effect" in capsys.readouterr().out


def test_cli_status_keeps_holding_heads_reported_as_held(capsys: pytest.CaptureFixture[str]) -> None:
    fake = FakeGh4976(repo=RD_REPO, labels=("do-not-merge",))
    assert automerge_guard.main([RD_REPO, "7"], runner=fake) == 1
    assert "do-not-merge" in capsys.readouterr().out
