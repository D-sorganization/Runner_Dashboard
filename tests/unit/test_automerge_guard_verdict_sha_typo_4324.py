"""Signal 5 binds verdict bodies to real heads: a typo'd FIX-NEEDED cannot be laundered away.

Replay of the BOB Rec #3 class (RD review gate / automerge_guard): a reviewer posts
``FIX-NEEDED@<sha>`` with one mistyped hex character, then (or elsewhere) a
``PASS@<head>`` lands on the same head. Today the typo'd objection matches no head,
is invisible to ``_conflicting_verdict_reasons`` and to the latest-verdict pick, and
the guard reports "no hold" — the PR arms over an unaddressed objection.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

pytestmark = pytest.mark.unit

_SHA = "aabbccddeeff001122334455667788990011aabb"  # pragma: allowlist secret
_CHAIN_1 = "1111111111111111111111111111111111111111"  # pragma: allowlist secret
_CHAIN_2 = "2222222222222222222222222222222222222222"  # pragma: allowlist secret
# _TYPO differs from _SHA inside the >=7 prefix window: no head of this PR matches it.
_TYPO = "aabbcc99eeff001122334455667788990011aabb"  # pragma: allowlist secret
_AUTHOR_MODEL = "gpt-99-luna"
_REVIEWER_MODEL = "fable-5-2"


def _raw_pr() -> dict:
    return {
        "number": 9,
        "draft": False,
        "labels": [{"name": f"agent-model:{_AUTHOR_MODEL}"}],
        "head": {"sha": _SHA, "ref": "feat/x", "repo": {"full_name": "D-sorg/RD"}},
        "base": {"ref": "main", "repo": {"full_name": "D-sorg/RD"}},
        "body": "",
        "node_id": "PR_x",
    }


def _verdict_comment(verdict: str, sha: str, created_at: str) -> dict:
    return {
        "user": {"login": "d-sorg-runner-dashboard[bot]"},
        "body": (
            f"Independent Exact-Head Acceptance Review (independent_review / `{_REVIEWER_MODEL}`)\n{verdict} @{sha}\n"
        ),
        "created_at": created_at,
        "html_url": f"https://github.com/D-sorganization/Runner_Dashboard/issues/9#issuecomment-{sha[:7]}",
    }


def _patch_reads(monkeypatch, comments: list[dict]) -> None:
    import scripts.automerge_guard as ag

    monkeypatch.setattr(ag, "_gh_json", lambda *a, **k: _raw_pr())
    monkeypatch.setattr(ag, "_disarm_reasons", lambda *a, **k: [])
    monkeypatch.setattr(ag, "_deletion_reasons", lambda *a, **k: [])
    monkeypatch.setattr(ag, "_closing_board_reasons", lambda *a, **k: [])
    monkeypatch.setattr(ag, "_issue_comments", lambda *a, **k: comments)
    monkeypatch.setattr(ag, "_pr_reviews", lambda *a, **k: [])
    monkeypatch.setattr(
        ag,
        "_commit_rows",
        lambda *a, **k: [
            {
                "sha": sha,
                "author": {"login": "d-sorgcodexagent[bot]"},
                "commit": {
                    "message": f"feat: {sha[:4]}\n\nModel: {_AUTHOR_MODEL}",
                    "committer": {"date": "2020-01-01T00:00:00Z"},
                    "tree": {"sha": "e" * 40},
                },
                "parents": [],
            }
            for sha in (_CHAIN_1, _CHAIN_2, _SHA)
        ],
    )
    monkeypatch.setattr(ag, "_commit_shas", lambda *a, **k: [_CHAIN_1, _CHAIN_2])


def test_typoed_fix_needed_behind_pass_holds_and_clears_pass_evidence(monkeypatch) -> None:
    import scripts.automerge_guard as ag

    _patch_reads(
        monkeypatch,
        [
            _verdict_comment("FIX-NEEDED", _TYPO, "2026-11-29T07:00:00Z"),
            _verdict_comment("PASS", _SHA, "2026-11-29T08:00:00Z"),
        ],
    )
    verdict = ag.evaluate_hold("D-sorg/RD", 9, runner=MagicMock(return_value=MagicMock(returncode=0)))
    assert verdict.held
    assert any(_TYPO in reason and "FIX-NEEDED" in reason for reason in verdict.reasons)
    assert verdict.pass_head_sha == ""
    assert verdict.approval_link == ""


def test_fix_needed_at_recorded_chain_commit_still_clears(monkeypatch) -> None:
    """_CHAIN_1 was a real head of this PR; a push to _SHA retires the objection as today."""
    import scripts.automerge_guard as ag

    _patch_reads(
        monkeypatch,
        [
            _verdict_comment("FIX-NEEDED", _CHAIN_1, "2026-11-29T07:00:00Z"),
            _verdict_comment("PASS", _SHA, "2026-11-29T08:00:00Z"),
        ],
    )
    verdict = ag.evaluate_hold("D-sorg/RD", 9, runner=MagicMock(return_value=MagicMock(returncode=0)))
    assert not verdict.held
    assert verdict.pass_head_sha == _SHA


def test_commit_history_unreadable_falls_back_to_existing_semantics(monkeypatch) -> None:
    """Without head history the guard cannot tell stale from typo; keep today's behaviour."""
    import scripts.automerge_guard as ag

    _patch_reads(
        monkeypatch,
        [
            _verdict_comment("FIX-NEEDED", _TYPO, "2026-11-29T07:00:00Z"),
            _verdict_comment("PASS", _SHA, "2026-11-29T08:00:00Z"),
        ],
    )

    def _boom(*_a: object, **_k: object) -> list[str]:
        raise RuntimeError("gh down")

    monkeypatch.setattr(ag, "_commit_shas", _boom)
    verdict = ag.evaluate_hold("D-sorg/RD", 9, runner=MagicMock(return_value=MagicMock(returncode=0)))
    assert not verdict.held  # pre-existing (unsafe) behaviour: the check is inert, never wrong-dir
