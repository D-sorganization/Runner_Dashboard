"""A head the guard refuses to re-queue must not turn the merge shepherd red (#5668)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import automerge_guard  # noqa: E402
import check_merge_shepherd_24h as chk  # noqa: E402
import merge_shepherd_pass as msp  # noqa: E402

from tests.unit.test_merge_shepherd_admission_4853 import _at, _install, _node, capjson  # noqa: E402, F401


def test_arm_via_guard_names_a_requeue_refusal(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setitem(sys.modules, "automerge_guard", automerge_guard)
    monkeypatch.setattr(automerge_guard, "main", lambda *_a, **_k: automerge_guard.EXIT_REQUEUE_SUPPRESSED)
    result = msp._arm_via_guard("o/r", 1, strategy="squash", head_sha="a" * 40, repo_root=tmp_path)
    assert result == {"exit_code": automerge_guard.EXIT_REQUEUE_SUPPRESSED, "armed": False, "refused": True}


def test_guard_cli_exits_with_the_refusal_code(monkeypatch: pytest.MonkeyPatch) -> None:
    detail = f"{automerge_guard.REQUEUE_SUPPRESSED_PREFIX} (#4678): manual_dequeue_without_authorization"
    verdict = automerge_guard.HoldVerdict(held=False, head_sha="a" * 40)
    monkeypatch.setattr(automerge_guard, "check_token_identity", lambda **_k: True)
    monkeypatch.setattr(
        automerge_guard, "arm_auto_merge", lambda *_a, **_k: automerge_guard.ArmResult(False, verdict, detail)
    )
    assert automerge_guard.main(["o/r", "1", "--arm"]) == 1
    argv = ["o/r", "1", "--arm", "--distinct-refusal-exit"]
    assert automerge_guard.main(argv) == automerge_guard.EXIT_REQUEUE_SUPPRESSED


def test_refused_head_is_not_a_failure_or_stalled_demand(monkeypatch, tmp_path, capjson) -> None:  # noqa: F811
    _install(monkeypatch, tmp_path, [_node(702)], arm_ok=False)
    monkeypatch.setattr(msp, "_arm_via_guard", lambda *_a, **_k: {"exit_code": 6, "armed": False, "refused": True})
    for minutes in (0, 20, 40, 60):
        _at(monkeypatch, minutes)
        code, payload = capjson(tmp_path)
        assert code == msp.EXIT_OK
        assert payload["admission_stall"] is None
        rows = [r for r in payload["admission"] if r["event"] == "eligibility_decision" and r["pr"] == 702]
        assert [(r["eligible"], r["reason"]) for r in rows] == [(False, "requeue_suppressed")]


def _run(conclusion: str) -> chk.RunAssessment:
    return chk.RunAssessment(
        run_id=1,
        created_at="2027-01-01T00:00:00Z",
        scan_complete={chk.UPSTREAMDRIFT: True},
        conclusion=conclusion,
    )


@pytest.mark.parametrize("conclusion", ["failure", "timed_out", "startup_failure"])
def test_checker_fails_a_red_run_with_complete_coverage(conclusion: str) -> None:
    verdict = chk.evaluate_runs([_run(conclusion)])
    assert verdict.failures == (f"run 1: concluded {conclusion}",)


def test_checker_accepts_a_successful_run() -> None:
    assert chk.evaluate_runs([_run("success")]).ok


def test_window_carries_the_run_conclusion(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [{"databaseId": 7, "createdAt": "2027-01-01T00:00:00Z", "status": "completed", "event": "schedule"}]
    rows[0]["conclusion"] = "failure"
    monkeypatch.setattr(chk, "_list_scheduled_runs", lambda **_k: rows)
    monkeypatch.setattr(chk, "_fetch_run_log", lambda *_a, **_k: "log")
    window = chk.assess_window(repo="o/r", workflow="w", hours=1, limit=10, now=chk._parse_ts("2027-01-01T00:10:00Z"))
    assert [a.conclusion for a in window.assessments] == ["failure"]
