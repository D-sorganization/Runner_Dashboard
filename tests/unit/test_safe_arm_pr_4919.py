"""safe_arm_pr.py delegates to automerge_guard and refuses held or refused heads (#4919)."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[2] / "scripts" / "safe_arm_pr.py"
_SPEC = importlib.util.spec_from_file_location("safe_arm_pr", _PATH)
assert _SPEC is not None and _SPEC.loader is not None
safe_arm_pr = importlib.util.module_from_spec(_SPEC)
sys.modules["safe_arm_pr"] = safe_arm_pr
_SPEC.loader.exec_module(safe_arm_pr)

HEAD = "a" * 40
REPO = "D-sorganization/Runner_Dashboard"


def _guard() -> object:
    return safe_arm_pr._load_guard()


def test_arm_forwards_to_automerge_guard_without_admin(monkeypatch: pytest.MonkeyPatch) -> None:
    guard = _guard()
    seen: dict[str, list[str]] = {}

    def fake_main(argv: list[str], runner: object = None) -> int:
        seen["argv"] = list(argv)
        return 0

    monkeypatch.setattr(guard, "main", fake_main)
    code = safe_arm_pr.main([REPO, "7", "--arm", "--match-head-commit", HEAD, "--event-id", "evt"])
    assert code == 0
    assert seen["argv"].count("--arm") == 1
    assert "--require-pass" in seen["argv"]
    assert "--require-app-token" in seen["argv"]
    assert "--admin" not in seen["argv"]
    assert HEAD in seen["argv"]


def test_retoggle_disarms_then_arms_when_pass_is_outside_the_queue(monkeypatch: pytest.MonkeyPatch) -> None:
    guard = _guard()
    verdict = guard.HoldVerdict(False, (), head_sha=HEAD, pass_head_sha=HEAD)
    cleared = guard.MergeDisposition(False, False)
    calls: list[str] = []

    monkeypatch.setattr(guard, "check_token_identity", lambda **_kwargs: True)
    monkeypatch.setattr(guard, "evaluate_hold", lambda *_a, **_k: verdict)
    monkeypatch.setattr(guard, "read_merge_disposition", lambda *_a, **_k: guard.MergeDisposition(True, False))

    def disarm(*_args: object, **_kwargs: object) -> tuple[object, object, object]:
        calls.append("disarm")
        return guard.MergeDisposition(True, False), cleared, verdict

    def arm(*_args: object, **kwargs: object) -> object:
        calls.append("arm")
        assert kwargs["require_pass"] is True
        assert kwargs["match_head_commit"] == HEAD
        return guard.ArmResult(True, verdict, "armed")

    monkeypatch.setattr(guard, "disarm_for_shepherd", disarm)
    monkeypatch.setattr(guard, "arm_auto_merge", arm)
    code = safe_arm_pr.main([REPO, "7", "--retoggle", "--match-head-commit", HEAD, "--event-id", "evt"])
    assert code == 0
    assert calls == ["disarm", "arm"]


def test_held_pr_is_not_disarmed_or_rearmed(monkeypatch: pytest.MonkeyPatch) -> None:
    guard = _guard()
    verdict = guard.HoldVerdict(True, ("`do-not-merge` label",), head_sha=HEAD)
    calls: list[str] = []
    monkeypatch.setattr(guard, "check_token_identity", lambda **_kwargs: True)
    monkeypatch.setattr(guard, "evaluate_hold", lambda *_a, **_k: verdict)
    monkeypatch.setattr(guard, "disarm_for_shepherd", lambda *_a, **_k: calls.append("disarm"))
    monkeypatch.setattr(guard, "arm_auto_merge", lambda *_a, **_k: calls.append("arm"))
    code = safe_arm_pr.main([REPO, "7", "--retoggle", "--match-head-commit", HEAD])
    assert code == 1
    assert calls == []


def test_queued_pr_is_not_retoggled(monkeypatch: pytest.MonkeyPatch) -> None:
    guard = _guard()
    verdict = guard.HoldVerdict(False, (), head_sha=HEAD, pass_head_sha=HEAD)
    calls: list[str] = []
    monkeypatch.setattr(guard, "check_token_identity", lambda **_kwargs: True)
    monkeypatch.setattr(guard, "evaluate_hold", lambda *_a, **_k: verdict)
    monkeypatch.setattr(guard, "read_merge_disposition", lambda *_a, **_k: guard.MergeDisposition(True, True))
    monkeypatch.setattr(guard, "disarm_for_shepherd", lambda *_a, **_k: calls.append("disarm"))
    monkeypatch.setattr(guard, "arm_auto_merge", lambda *_a, **_k: calls.append("arm"))
    code = safe_arm_pr.main([REPO, "7", "--retoggle", "--match-head-commit", HEAD])
    assert code == 1
    assert calls == []


def test_refusal_file_skips_the_guard(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    guard = _guard()
    path = tmp_path / "arm-refusals.json"
    path.write_text(json.dumps({"refusals": [{"repo": REPO, "pr": 7, "head_sha": HEAD}]}), encoding="utf-8")
    monkeypatch.setattr(guard, "main", lambda *_a, **_k: pytest.fail("guard main must not run"))
    code = safe_arm_pr.main([REPO, "7", "--arm", "--match-head-commit", HEAD, "--refusals", str(path)])
    assert code == 1


def test_script_source_has_no_label_mutation() -> None:
    text = _PATH.read_text(encoding="utf-8")
    assert "remove-label" not in text
    assert "/labels" not in text
    assert "--admin" not in text
