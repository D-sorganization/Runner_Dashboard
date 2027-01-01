"""RD#5126: disarm stale auto-merge after a synchronize moves the head.

Observed on Gasification_Model#6094: an exact-head PASS armed the old head,
a push moved the PR to a new head with no approval, and the armed
auto-merge survived the synchronize because nothing treated the orphaned
PASS as a hold. The guard must disarm an armed/queued PR whose only
independent PASS is pinned to a previous head.
"""

from __future__ import annotations

import json
from collections.abc import Sequence

from tests.test_automerge_guard import FakeGh, _completed, _independent_pass_comment, automerge_guard

OLD_HEAD = "a" * 40
NEW_HEAD = "b" * 40
TYPO_HEAD = "c" * 40
LABELS = ["agent-model:codex-desk-001"]


class StaleGh(FakeGh):
    """FakeGh at NEW_HEAD whose history contains OLD_HEAD and TYPO_HEAD never."""

    def __init__(self, *, armed: bool = True, **kwargs: object) -> None:
        super().__init__(labels=LABELS, **kwargs)  # type: ignore[arg-type]
        self.pull["head"]["sha"] = NEW_HEAD
        if armed:
            self.pull["auto_merge"] = {"enabled_by": {"login": "fleet-operator"}}

    def __call__(self, cmd: Sequence[str]):  # type: ignore[override]
        argv = list(cmd)
        joined = " ".join(argv)
        if "/pulls/" in joined and "/commits" in joined and "/reviews" not in joined:
            self.calls.append(argv)
            payload = [
                {
                    "sha": OLD_HEAD,
                    "author": {"login": "d-sorgclaudeagent[bot]"},
                    "commit": {
                        "message": "feat: v1\n\nModel: claude-sonnet-4-6",
                        "committer": {"date": "2020-01-01T00:00:00Z"},
                        "tree": {"sha": "e" * 40},
                    },
                    "parents": [],
                },
                {
                    "sha": NEW_HEAD,
                    "author": {"login": "d-sorgclaudeagent[bot]"},
                    "commit": {
                        "message": "feat: v2\n\nModel: claude-sonnet-4-6",
                        "committer": {"date": "2020-01-01T00:00:00Z"},
                        "tree": {"sha": "f" * 40},
                    },
                    "parents": [{"sha": OLD_HEAD}],
                },
            ]
            return _completed(json.dumps(payload))
        return super().__call__(cmd)

    @property
    def disarm_calls(self) -> list[list[str]]:
        return [c for c in self.calls if "--disable-auto" in c or ("/ccr/auto_merge" in " ".join(c) and "DELETE" in c)]

    @property
    def posted_comments(self) -> list[str]:
        return [" ".join(c) for c in self.calls if "POST" in c and "/comments" in " ".join(c)]


def test_evaluate_hold_records_stale_pass_without_passing_new_head() -> None:
    fake = StaleGh(issue_comments=[_independent_pass_comment(OLD_HEAD)])
    verdict = automerge_guard.evaluate_hold("o/r", 7, runner=fake)
    # The review gate is active, so the unapproved new head is held; the
    # verdict still names the orphaned PASS as the stale evidence (#5126).
    assert verdict.held is True
    assert "no independent exact-head verdict" in verdict.describe()
    assert verdict.head_sha == NEW_HEAD
    assert verdict.pass_head_sha == ""
    assert verdict.stale_pass_head_sha == OLD_HEAD


def test_disarm_if_held_disarms_armed_pr_after_synchronize() -> None:
    fake = StaleGh(issue_comments=[_independent_pass_comment(OLD_HEAD)])
    verdict = automerge_guard.disarm_if_held("o/r", 7, runner=fake)
    assert verdict.held is True
    assert "stale" in verdict.describe()
    assert OLD_HEAD in verdict.describe()
    assert fake.disarm_calls, "stale arm must be revoked via the REST disarm route"
    assert any(automerge_guard.GUARD_DISARM_MARKER in c for c in fake.posted_comments)


def test_no_disarm_when_new_head_has_exact_head_pass() -> None:
    fake = StaleGh(
        issue_comments=[_independent_pass_comment(OLD_HEAD), _independent_pass_comment(NEW_HEAD)],
    )
    verdict = automerge_guard.disarm_if_held("o/r", 7, runner=fake)
    assert verdict.held is False
    assert verdict.pass_head_sha == NEW_HEAD
    assert fake.disarm_calls == []


def test_not_held_stale_verdict_disarms_only_when_armed(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """A not-held verdict carrying only a stale PASS must not churn an unarmed PR."""
    verdict = automerge_guard.HoldVerdict(False, head_sha=NEW_HEAD, stale_pass_head_sha=OLD_HEAD)
    monkeypatch.setattr(automerge_guard, "evaluate_hold", lambda *a, **k: verdict)
    unarmed = StaleGh(armed=False, issue_comments=[_independent_pass_comment(OLD_HEAD)])
    result = automerge_guard.disarm_if_held("o/r", 7, runner=unarmed)
    assert result.held is False
    assert unarmed.disarm_calls == []

    armed = StaleGh(issue_comments=[_independent_pass_comment(OLD_HEAD)])
    result = automerge_guard.disarm_if_held("o/r", 7, runner=armed)
    assert result.held is True
    assert "stale" in result.describe()
    assert armed.disarm_calls


def test_typo_pass_sha_is_not_a_stale_approval() -> None:
    fake = StaleGh(issue_comments=[_independent_pass_comment(TYPO_HEAD)])
    verdict = automerge_guard.evaluate_hold("o/r", 7, runner=fake)
    assert verdict.stale_pass_head_sha == ""
    assert "stale exact-head approval" not in verdict.describe()


def test_arm_refuses_and_disarms_stale_armed_pr() -> None:
    fake = StaleGh(issue_comments=[_independent_pass_comment(OLD_HEAD)])
    result = automerge_guard.arm_auto_merge("o/r", 7, runner=fake)
    assert result.armed is False
    assert fake.disarm_calls
    assert not fake.armed, "a stale head must never be (re)armed"


def test_cli_disarm_if_stale_head_exits_1_and_disarms(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    fake = StaleGh(issue_comments=[_independent_pass_comment(OLD_HEAD)])
    monkeypatch.setattr(automerge_guard, "_default_runner", fake)
    monkeypatch.setenv("GH_TOKEN", "ghs_" + "A" * 36)
    code = automerge_guard.main(["o/r", "7", "--disarm-if-stale-head"])
    assert code == 1
    assert fake.disarm_calls


def test_cli_disarm_if_stale_head_clean_exits_0(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    fake = StaleGh(issue_comments=[_independent_pass_comment(NEW_HEAD)])
    monkeypatch.setattr(automerge_guard, "_default_runner", fake)
    monkeypatch.setenv("GH_TOKEN", "ghs_" + "A" * 36)
    assert automerge_guard.main(["o/r", "7", "--disarm-if-stale-head"]) == 0
    assert fake.disarm_calls == []
