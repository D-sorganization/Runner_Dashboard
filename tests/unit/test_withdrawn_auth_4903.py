"""FC-021a (#4903): a WITHDRAWN retraction must be authenticated against its author login."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from coordination.merge_shepherd_exact_head import (
    collect_review_passes_from_comments,
    pass_at_head,
)
from coordination.merge_shepherd_pass import plan_repo_disarms

pytestmark = pytest.mark.unit

HEAD = "c" * 40
AUTHOR = "d-sorggeminiagent[bot]"
NOW = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)
T_VETO, T_PASS, T_WITHDRAW = "2026-12-04T09:00:00Z", "2026-12-04T10:00:00Z", "2026-12-04T11:00:00Z"
BANNER = "Independent Exact-Head Acceptance Review"


def _c(login: str, body: str, at: str) -> dict[str, object]:
    return {"author": {"login": login}, "body": body, "createdAt": at}


def _veto(login: str, model: str, at: str = T_VETO) -> dict[str, object]:
    return _c(login, f"### {BANNER} (x / `{model}`) - Verdict: FIX-NEEDED @{HEAD}", at)


def _withdraw(login: str, model: str, at: str = T_WITHDRAW) -> dict[str, object]:
    return _c(login, f"### {BANNER} (x / `{model}`) - Verdict: WITHDRAWN @{HEAD}", at)


def _pass(login: str, model: str, at: str = T_PASS) -> dict[str, object]:
    return _c(login, f"### {BANNER} (x / `{model}`) - Verdict: PASS @{HEAD}", at)


def _ok(comments: list[dict[str, object]]) -> bool:
    rows = collect_review_passes_from_comments(comments, pr=7, author_login=AUTHOR)
    return pass_at_head(rows, pr=7, head_sha=HEAD, now=NOW)[0]


def test_own_login_may_withdraw_its_veto() -> None:
    codex = "d-sorgcodexagent[bot]"
    assert _ok([_veto(codex, "gpt-x"), _pass(codex, "gpt-x"), _withdraw(codex, "gpt-x")])


def test_spoofed_model_header_cannot_retire_another_providers_veto() -> None:
    codex, claude = "d-sorgcodexagent[bot]", "d-sorgclaudeagent[bot]"
    comments = [_veto(codex, "gpt-x"), _pass(claude, "claude-y"), _withdraw(claude, "gpt-x")]
    assert not _ok(comments)


def test_human_login_cannot_retire_a_veto() -> None:
    codex = "d-sorgcodexagent[bot]"
    assert not _ok([_veto(codex, "gpt-x"), _pass("d-sorgclaudeagent[bot]", "c"), _withdraw("mallory", "gpt-x")])


def test_graphql_and_rest_login_forms_match() -> None:
    assert _ok(
        [
            _veto("d-sorgcodexagent[bot]", "gpt-x"),
            _pass("d-sorgclaudeagent[bot]", "c"),
            _withdraw("d-sorgcodexagent", "gpt-x"),
        ]
    )


def test_bannerless_fix_needed_comment_vetoes() -> None:
    body = f"Acceptance review (codex) FIX-NEEDED @{HEAD}\n- tests missing"
    comments = [_pass("d-sorgclaudeagent[bot]", "c"), _c("d-sorgcodexagent[bot]", body, T_WITHDRAW)]
    rows = collect_review_passes_from_comments(comments, pr=7, author_login=AUTHOR)
    assert [r.verdict for r in rows].count("reject") == 1
    assert not _ok(comments)


def test_bannerless_pass_is_not_an_approval() -> None:
    body = f"Acceptance review (codex) PASS @{HEAD}"
    assert collect_review_passes_from_comments([_c("d-sorgcodexagent[bot]", body, T_PASS)], pr=7) == ()


def _node(comments: list[dict[str, object]]) -> dict[str, object]:
    return {
        "number": 7,
        "isDraft": False,
        "headRefOid": HEAD,
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "author": {"login": AUTHOR},
        "autoMergeRequest": {},
        "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": "SUCCESS"}}}]},
        "labels": {"nodes": []},
        "files": {"pageInfo": {"hasNextPage": False}, "nodes": [{"path": "backend/x.py"}]},
        "reviews": {"nodes": []},
        "comments": {"nodes": comments},
    }


@pytest.mark.parametrize(
    "holds",
    [(), ({"active": True, "kind": "schedule", "applies_to": ["*"], "text": "leave PR #7 unarmed"},)],
)
def test_plan_repo_disarms_dequeues_a_vetoed_pr_regardless_of_holds(holds: tuple[dict[str, object], ...]) -> None:
    node = _node([_veto("d-sorgcodexagent[bot]", "gpt-x")])
    out = plan_repo_disarms("o/r", [node], skip_list=frozenset(), holds=holds, live=True)
    assert [a.kind for a in out] == ["disarm"]


def test_spoofed_withdrawal_does_not_defeat_disarm() -> None:
    node = _node([_veto("d-sorgcodexagent[bot]", "gpt-x"), _withdraw("mallory", "gpt-x")])
    out = plan_repo_disarms("o/r", [node], skip_list=frozenset(), holds=(), live=True)
    assert [a.kind for a in out] == ["disarm"]
