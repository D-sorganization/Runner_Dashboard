"""A review that died before a verdict holds the head; only a later same-head PASS clears it (#4992)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from staff.review import maybe_finalize_code_reviewer_run

from scripts import automerge_guard
from shared_scripts.independent_exact_head_review import (
    INDEPENDENT_REVIEW_MARKER,
    RUNNER_DASHBOARD_BOT_LOGIN,
    independent_review_hold_reason,
    parse_issue_comments,
)
from staff import independent_exact_head_verdict as verdict_mod

pytestmark = pytest.mark.unit

HEAD = "e" * 40
REPO, PR, AUTHOR_MODEL = "Runner_Dashboard", 5, "claude-opus-5-5"


def _comment(body: str, *, created_at: str, login: str) -> dict[str, object]:
    return {"body": body, "created_at": created_at, "user": {"login": login}}


def _abort() -> dict[str, object]:
    body = (
        f"### {INDEPENDENT_REVIEW_MARKER} -- review aborted before a verdict\n\n"
        f"- **Verdict:** **`REVIEW-ABORTED @{HEAD}`**\n- **Failure class:** `submodule_init`\n"
    )
    return _comment(body, created_at="2026-12-08T12:00:00Z", login=RUNNER_DASHBOARD_BOT_LOGIN)


def _pass(*, created_at: str = "2026-12-08T12:30:00Z") -> dict[str, object]:
    body = (
        f"### {INDEPENDENT_REVIEW_MARKER} (`seat` / `claude-opus-5-5`) -- "
        f"Verdict: `PASS @{HEAD}`\n"
    )
    return _comment(body, created_at=created_at, login="d-sorgclaudeagent[bot]")


# Signal 5 / #4746: a barrier is a hold, never a "conflicting verdict" that outlives a PASS.
def test_the_barrier_is_not_a_conflict_but_a_real_veto_still_is() -> None:
    barrier_and_pass = parse_issue_comments([_abort(), _pass()])
    assert automerge_guard._conflicting_verdict_reasons(barrier_and_pass, HEAD) == []
    veto = _comment(
        f"### {INDEPENDENT_REVIEW_MARKER} (`seat` / `qwen3.8-flash`) -- "
        f"Verdict: `FIX-NEEDED @{HEAD}`\n",
        created_at="2026-12-08T11:00:00Z",
        login=RUNNER_DASHBOARD_BOT_LOGIN,
    )
    assert automerge_guard._conflicting_verdict_reasons(parse_issue_comments([veto, _pass()]), HEAD)
    assert "REVIEW-ABORTED" in independent_review_hold_reason(
        barrier_and_pass[:1], head_sha=HEAD, author_model=AUTHOR_MODEL
    )[0]


# Publisher: posted *and* read back before it counts (#4249); best effort, never raises.
def _publish(*, pr_number: int | None = PR, error: str = "") -> bool:
    return verdict_mod.publish_review_aborted_barrier(
        repo=REPO, pr_number=pr_number, failure_class="submodule_init", error=error
    )


def test_publish_posts_and_reads_back_a_parseable_barrier() -> None:
    captured: dict[str, Any] = {}

    def _post(*, full_repo: str, pr_number: int, body: str, token: str) -> int:
        captured.update(pr_number=pr_number, body=body)
        return 9001

    with patch.object(verdict_mod, "fetch_pull_head_sha", return_value=HEAD), \
            patch.object(verdict_mod, "mint_runner_dashboard_verdict_token",
                         return_value=SimpleNamespace(token="t0ken")), \
            patch.object(verdict_mod, "post_pr_comment", side_effect=_post), \
            patch.object(verdict_mod, "confirm_verdict_comment_published") as confirm:
        assert _publish(error="fatal: submodule") is True
    assert captured["pr_number"] == PR
    confirm.assert_called_once()
    rows = parse_issue_comments([_comment(captured["body"], created_at="2026-12-08T12:00:00Z",
                                          login=RUNNER_DASHBOARD_BOT_LOGIN)])
    assert [(row.verdict, row.head_sha) for row in rows] == [("REVIEW-ABORTED", HEAD)]


def test_publish_returns_false_on_a_failed_read_back_or_without_a_pr() -> None:
    with patch.object(verdict_mod, "fetch_pull_head_sha", return_value=HEAD), \
            patch.object(verdict_mod, "mint_runner_dashboard_verdict_token",
                         return_value=SimpleNamespace(token="t0ken")), \
            patch.object(verdict_mod, "post_pr_comment", return_value=9002), \
            patch.object(verdict_mod, "confirm_verdict_comment_published",
                         side_effect=verdict_mod.VerdictPostError("no barrier read back")):
        assert _publish() is False
    with patch.object(verdict_mod, "fetch_pull_head_sha") as head:
        assert _publish(pr_number=None) is False
    head.assert_not_called()


# Wiring seam: a dead review publishes the barrier; a pass or a non-PR run does not.
class _Store:
    def __init__(self) -> None:
        self.events: list[tuple[Any, ...]] = []

    def append_event(self, *args: Any) -> None:
        self.events.append(args)


def _run(**overrides: Any) -> tuple[str, str, bool, str, str]:
    kwargs: dict[str, Any] = {
        "role": "code-reviewer", "rc": 0, "store": _Store(), "run_id": "run-4992",
        "status": "succeeded", "failure_class": "", "retryable": False, "error": "",
        "remediation": "", "result_line": "", "same_provider": False, "repo": REPO,
        "reviewer_model": "gpt-test", "expected_pr_number": PR,
    }
    kwargs.update(overrides)
    return maybe_finalize_code_reviewer_run(**kwargs)


@pytest.mark.parametrize(
    ("overrides", "failure_class", "status"),
    [
        ({"rc": 1, "status": "failed", "failure_class": "submodule_init",
          "error": "fatal: unable to init submodule"}, "submodule_init", "failed"),
        ({"result_line": "Reviewed foo.py; no STAFF_RESULT line."}, "needs_input", "needs_input"),
        ({"result_line": f"STAFF_RESULT: review maybe #{PR} @abc1234"}, "invalid_output", "failed"),
    ],
)
def test_an_aborted_or_verdictless_review_publishes_the_barrier(
    overrides: dict[str, Any], failure_class: str, status: str
) -> None:
    with patch.object(verdict_mod, "publish_review_aborted_barrier") as barrier:
        reported_status, *_ = _run(**overrides)
    barrier.assert_called_once()
    assert barrier.call_args.kwargs["failure_class"] == failure_class
    assert barrier.call_args.kwargs["pr_number"] == PR
    assert reported_status == status


@pytest.mark.parametrize(
    "overrides",
    [
        {"result_line": f"STAFF_RESULT: independent_review PASS #{PR} @{HEAD}"},
        {"rc": 1, "status": "failed", "failure_class": "submodule_init",
         "expected_pr_number": None},
    ],
)
def test_a_published_pass_or_a_non_pr_run_publishes_no_barrier(overrides: dict[str, Any]) -> None:
    with patch.object(verdict_mod, "publish_independent_exact_head_verdict"), \
            patch.object(verdict_mod, "publish_review_aborted_barrier") as barrier:
        _run(**overrides)
    barrier.assert_not_called()
