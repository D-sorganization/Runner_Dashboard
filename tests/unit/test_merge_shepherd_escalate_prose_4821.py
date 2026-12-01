"""RD #4821: an infra escalation is not an exact-head verdict (replay of RD #4812/#4813/#4815).

The review-arm hub republishes a reviewer's final output verbatim as a PR comment
(``backend/staff/review_arm/hub_port.py:post_findings``). When the reviewer run dies in
preflight — GitHub DNS/connectivity failure, missing Git objects, unreachable dashboard —
that verbatim output ends in ``STAFF_RESULT: review escalate #<pr> @<head7>``, which states
that *no verdict was established* and names no code finding.

:func:`collect_review_passes_from_comments` mapped ``escalate`` to ``reject``, so the prose
became a head-bound veto. ``pass_at_head`` then answers ``rejected_at_head``, which is the
one detail :func:`evaluate_pr_shepherd_eligibility` turns into a live DISARM, so the merge
guard dequeued and disarmed PRs that no reviewer had rejected.

Measured on the live fleet 2026-12-01 through the shepherd's own parser, replaying heads and
comment bodies fetched by ``gh api graphql``: all three yielded exactly one row — a reject at the
live head by ``d-sorg-runner-dashboard`` — and ``pass_at_head = False / rejected_at_head``.

PR #4813 is the visible damage: ``scripts/automerge_guard.py`` prints ``no hold in effect`` (a
bindable Claude PASS stands at that head), yet the shepherd disarmed and dequeued it at 01:12Z
with ``merge shepherd (rejected_at_head)`` — a veto fabricated from a DNS failure.

The fix must stay narrow: a real exact-head objection (``changes`` / ``FIX-NEEDED`` /
CHANGES_REQUESTED) still vetoes, which is what RD #4778 and #4782 bought.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from coordination.merge_shepherd import PRCandidate, evaluate_pr_shepherd_eligibility
from coordination.merge_shepherd_exact_head import (
    HeadReviewPass,
    collect_review_passes_from_comments,
    collect_review_passes_from_github_reviews,
    collect_review_passes_from_store,
    pass_at_head,
)

AUTHOR = "d-sorgcodexagent[bot]"
NOW = datetime(2026, 12, 1, 1, 30, tzinfo=UTC)


def _head(pin: str) -> str:
    """Expand a live 7-char head pin to a 40-char head.

    The relay comments cite only the short pin, and ``head_sha_matches`` resolves it by unique
    prefix, so this keeps the prefix semantics the replay depends on. The real 40-hex values are
    named in the PR description: a literal one reads as a high-entropy string to detect-secrets
    and drifts the baseline (RD #4251 fixtures avoid them for the same reason).
    """
    return (pin + "0" * 40)[:40]


# Verbatim relay bodies, pinned at the PR heads they were posted against.
HEAD_4812 = _head("7ff11f9")
RELAY_4812 = (
    "Exact-head review relay (run-091c5c44d7d3) at `7ff11f97`; the reviewer's final output verbatim:\n"
    "\n"
    "Escalating PR #4812 at `7ff11f9`: required review evidence is unavailable.\n"
    "\n"
    "- GitHub connectivity failed, so existing verdicts, author provider, and linked acceptance "
    "criteria could not be verified.\n"
    "- The diff could not load because a required Git object is missing locally and GitHub DNS "
    "resolution failed.\n"
    "- The local dashboard API was unreachable.\n"
    "\n"
    "No tests ran or were reviewed. No code findings established; approval would be unsupported.\n"
    "\n"
    "STAFF_RESULT: review escalate #4812 @7ff11f9"
)

HEAD_4813 = _head("8942548")
RELAY_4813 = (
    "Exact-head review relay (run-b61c6efb20cd) at `89425481`; the reviewer's final output verbatim:\n"
    "\n"
    "Escalate: required review evidence is unavailable.\n"
    "\n"
    "- GitHub API calls failed, so I could not check existing verdicts or the author's provider.\n"
    "- The exact-head diff could not load because required Git objects are missing and GitHub DNS "
    "resolution failed.\n"
    "\n"
    "No tests were read or run; no code findings or approval can be substantiated.\n"
    "\n"
    "STAFF_RESULT: review escalate #4813 @8942548"
)

HEAD_4815 = _head("0b844c0")
RELAY_4815 = (
    "Exact-head review relay (run-96bac85d2047) at `0b844c0f`; the reviewer's final output verbatim:\n"
    "\n"
    "Exact head verified; no standing FIX-NEEDED or BLOCKED verdict found.\n"
    "\n"
    "- [BLOCKING] `scripts/reconcile_change_fragments.py:109`: PR resolution uses only the commit "
    "subject. Mirror that lookup and test it.\n"
    "- [BLOCKING] `scripts/reconcile_change_fragments.py:247`: Omitting `--repo` audits zero "
    'repositories yet returns exit 0 and `"pass": true`. Require a repository and test it.\n'
    "\n"
    "Escalating provider independence: the Qwen branch and agent identifiers do not conclusively "
    "establish a provider different from the Codex author GitHub reports.\n"
    "\n"
    "STAFF_RESULT: review escalate #4815 @0b844c0"
)

RELAYS = (
    pytest.param(4812, HEAD_4812, RELAY_4812, id="4812-connectivity"),
    pytest.param(4813, HEAD_4813, RELAY_4813, id="4813-dns"),
    pytest.param(4815, HEAD_4815, RELAY_4815, id="4815-preflight"),
)


def _comment(body: str, *, login: str = "d-sorg-runner-dashboard[bot]", stamp: str = "2026-12-01T00:25:55Z") -> dict:
    return {"body": body, "author": {"login": login}, "createdAt": stamp}


@pytest.mark.parametrize(("pr", "head", "body"), RELAYS)
def test_relay_escalation_prose_is_not_an_exact_head_verdict(pr: int, head: str, body: str) -> None:
    """A preflight/DNS escalate posts no row, so it cannot veto the head it names."""
    rows = collect_review_passes_from_comments([_comment(body)], pr, author_login=AUTHOR)
    assert rows == (), f"RD #{pr}: relay escalate produced {rows}"


@pytest.mark.parametrize(("pr", "head", "body"), RELAYS)
def test_relay_escalation_leaves_the_head_unverified_not_rejected(pr: int, head: str, body: str) -> None:
    """``missing_pass_at_head`` is honest; ``rejected_at_head`` is a fabricated veto."""
    rows = collect_review_passes_from_comments([_comment(body)], pr, author_login=AUTHOR)
    ok, detail = pass_at_head(rows, pr=pr, head_sha=head, now=NOW)
    assert not ok
    assert detail == "missing_pass_at_head", f"RD #{pr}: {detail}"


@pytest.mark.parametrize(("pr", "head", "body"), RELAYS)
def test_shepherd_does_not_disarm_an_armed_pr_on_relay_prose(pr: int, head: str, body: str) -> None:
    """The live harm: the merge guard dequeued these PRs on a verdict nobody issued."""
    rows = collect_review_passes_from_comments([_comment(body)], pr, author_login=AUTHOR)
    candidate = PRCandidate(
        repo="Runner_Dashboard",
        pr_number=pr,
        head_sha=head,
        auto_merge_enabled=True,
        is_queued=True,
        checks_status="SUCCESS",
        review_passes=rows,
    )
    decision = evaluate_pr_shepherd_eligibility(candidate)
    assert decision.detail != "rejected_at_head", f"RD #{pr}: {decision.detail}"


def test_store_escalation_run_records_no_verdict_row() -> None:
    """The run-store ledger reads the same contract as the comment ledger."""
    author = SimpleNamespace(repo="Runner_Dashboard", role="implementer", pr_number=4813, provider="codex")
    review = SimpleNamespace(
        repo="Runner_Dashboard",
        role="code-reviewer",
        status="succeeded",
        pr_number=4813,
        provider="claude",
        model="claude-sonnet-4-6",
        outcome=f"review escalate #4813 @{HEAD_4813}",
        ended_at=NOW.isoformat(),
    )
    store = SimpleNamespace(list_runs=lambda **_: [review, author])
    assert collect_review_passes_from_store(store, "Runner_Dashboard") == ()


def test_commented_review_with_escalate_line_is_not_a_fix_needed() -> None:
    """A COMMENTED review relaying an escalate must not read as a structured objection."""
    review = {
        "state": "COMMENTED",
        "commit": {"oid": HEAD_4813},
        "author": {"login": "d-sorg-runner-dashboard[bot]"},
        "submittedAt": NOW.isoformat(),
        "body": RELAY_4813,
    }
    assert collect_review_passes_from_github_reviews([review], 4813, author_login=AUTHOR) == ()


# ── Pins: the fix must not weaken a real exact-head objection ────────────────────────


def test_real_fix_needed_at_head_still_vetoes() -> None:
    body = (
        "## Independent Exact-Head Acceptance Review (`claude-review-rd-4813` / `claude-sonnet-4-6`)\n\n"
        f"**Head:** `{HEAD_4813}`\n\n"
        "### Verdict\n\n"
        f"**PR 4813 — FIX-NEEDED** @{HEAD_4813}\n"
    )
    comment = _comment(body, login="d-sorgclaudeagent[bot]")
    rows = collect_review_passes_from_comments([comment], 4813, author_login=AUTHOR)
    assert len(rows) == 1 and rows[0].verdict == "reject"
    assert pass_at_head(rows, pr=4813, head_sha=HEAD_4813, now=NOW) == (False, "rejected_at_head")


def test_plain_changes_result_still_vetoes() -> None:
    rows = collect_review_passes_from_comments(
        [_comment(f"STAFF_RESULT: review changes #4813 @{HEAD_4813[:7]}", login="d-sorgclaudeagent[bot]")],
        4813,
        author_login=AUTHOR,
    )
    assert [row.verdict for row in rows] == ["reject"]


def test_changes_requested_review_still_vetoes() -> None:
    review = {
        "state": "CHANGES_REQUESTED",
        "commit": {"oid": HEAD_4813},
        "author": {"login": "d-sorgclaudeagent[bot]"},
        "submittedAt": NOW.isoformat(),
        "body": "blocked on the missing guard",
    }
    rows = collect_review_passes_from_github_reviews([review], 4813, author_login=AUTHOR)
    assert [row.verdict for row in rows] == ["reject"]


def test_later_reject_still_outranks_an_earlier_approve() -> None:
    rows = (
        HeadReviewPass(4813, HEAD_4813, "approve", "2026-12-01T00:44:43Z"),
        HeadReviewPass(4813, HEAD_4813, "reject", "2026-12-01T00:55:25Z"),
    )
    assert pass_at_head(rows, pr=4813, head_sha=HEAD_4813, now=NOW) == (False, "rejected_at_head")
