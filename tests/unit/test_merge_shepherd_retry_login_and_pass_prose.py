"""Two fleet-stalling requeue-suppression bugs in ``has_deterministic_failure_or_unauthorized_requeue``.

1. GraphQL reports an App bot login without the ``[bot]`` suffix that REST adds, so
   Barb's ``requeue authorized`` comment never matched ``_RETRY_AUTHORIZERS``.
2. A PASS verdict whose prose says "clearing prior manual dequeue" was read as a new
   manual-dequeue declaration, so the PASS disarmed its own PR (UD #16107, #16205).
"""

from __future__ import annotations

import pytest
from coordination.merge_shepherd import has_deterministic_failure_or_unauthorized_requeue

HEAD = "93780a5e6ae8752d112ae24191a4952de2bcdaee"  # pragma: allowlist secret
HEAD_AT = "2026-12-04T05:00:00Z"
DEQUEUED_AT = "2026-12-04T05:10:00Z"
AUTHORIZED_AT = "2026-12-04T05:20:00Z"
MANUAL_HOLD = (True, "manual_dequeue_without_authorization")

# Verbatim shape of the live UD #16107 comment (2026-12-04T05:38:07Z).
GEMINI_PASS = (
    "## Independent Exact-Head Acceptance Review (google / `gemini-4-neon`)\n\n"
    f"VERDICT: PASS @{HEAD}\n\n"
    "STAFF_RESULT: PASS\n\n"
    f"- **Scope audited:** Exact-head verification at `{HEAD}` (3 files, 172L; clean "
    "`origin/main` refresh commit `93780a5e6a` with 0 Gemini commits, clearing prior manual dequeue).\n"
    "- **Findings:** 0 High, 0 Medium defects."
)


def _comment(login: str, body: str, at: str) -> dict[str, object]:
    return {"createdAt": at, "body": body, "author": {"login": login}}


def _suppression(comments: list[dict[str, object]], *, dequeued: bool = False) -> tuple[bool, str]:
    timeline = [{"createdAt": DEQUEUED_AT, "reason": "manual"}] if dequeued else []
    return has_deterministic_failure_or_unauthorized_requeue(
        timeline, comments, head_sha=HEAD, head_committed_at=HEAD_AT
    )


@pytest.mark.parametrize(
    "login", ["d-sorggeneralagent", "d-sorggeneralagent[bot]", "D-SorgGeneralAgent", "dieterolson"]
)
def test_barb_or_owner_authorization_lifts_manual_dequeue(login: str) -> None:
    comments = [_comment(login, "Requeue authorized: transient runner loss.", AUTHORIZED_AT)]
    assert _suppression(comments, dequeued=True) == (False, "")


@pytest.mark.parametrize("login", ["d-sorggeminiagent", "d-sorgcodexagent[bot]", "d-sorggeneralagent-x", "[bot]", ""])
def test_other_logins_cannot_authorize_a_retry(login: str) -> None:
    comments = [_comment(login, "Requeue authorized: transient runner loss.", AUTHORIZED_AT)]
    assert _suppression(comments, dequeued=True) == MANUAL_HOLD


def test_authorization_older_than_the_dequeue_does_not_lift_it() -> None:
    comments = [_comment("d-sorggeneralagent", "Requeue authorized.", "2026-12-04T05:05:00Z")]
    assert _suppression(comments, dequeued=True) == MANUAL_HOLD


def test_pass_verdict_mentioning_a_prior_manual_dequeue_is_not_a_dequeue() -> None:
    comments = [_comment("d-sorggeminiagent", GEMINI_PASS, "2026-12-04T05:38:07Z")]
    assert _suppression(comments) == (False, "")


@pytest.mark.parametrize(
    "body",
    [
        "Manual dequeue: pulled from the queue pending owner review.",
        "PR dequeued and disarmed by the lane.",
        # A PASS for another commit is not this head's verdict.
        "VERDICT: PASS @" + "b" * 40 + "\n\nclearing prior manual dequeue",
        # Quoted or inline verdict text is not a verdict line.
        f"Manual dequeue. The earlier note said `VERDICT: PASS @{HEAD}`.",
        f"VERDICT: FIX-NEEDED @{HEAD}\n\nmanual dequeue stands.",
    ],
)
def test_real_manual_dequeue_comments_still_hold(body: str) -> None:
    assert _suppression([_comment("d-sorgcodexagent", body, "2026-12-04T05:38:07Z")]) == MANUAL_HOLD


def test_pass_verdict_does_not_excuse_an_unarmed_instruction() -> None:
    body = GEMINI_PASS + "\n\nDeliberately unarmed pending owner sign-off."
    comments = [_comment("d-sorggeminiagent", body, "2026-12-04T05:38:07Z")]
    assert _suppression(comments) == (True, "unarmed_owner_direction")


def test_pass_verdict_does_not_erase_a_timeline_dequeue() -> None:
    comments = [_comment("d-sorggeminiagent", GEMINI_PASS, "2026-12-04T05:38:07Z")]
    assert _suppression(comments, dequeued=True) == MANUAL_HOLD


# A pin that shares only the first seven characters of HEAD is a different commit.
_FOREIGN_LAST_NIBBLE = HEAD[:-1] + ("f" if HEAD[-1] != "f" else "e")
_FOREIGN_PADDED = HEAD[:7] + ("f" * 33)


@pytest.mark.parametrize(
    "body",
    [
        f"Manual dequeue: pulled from the queue.\n\n```\nVERDICT: PASS @{HEAD}\n```\n",
        f"Manual dequeue: pulled from the queue.\n\n```text\nVERDICT: PASS @{HEAD}\n```\n",
        f"Manual dequeue: pulled from the queue.\n\n~~~\nVERDICT: PASS @{HEAD}\n~~~\n",
        f"Manual dequeue: pulled from the queue.\n\n```\nVERDICT: PASS @{HEAD}\n",
        f"Manual dequeue: pulled from the queue.\n\n    VERDICT: PASS @{HEAD}\n",
        f"Manual dequeue.\n\nVERDICT: PASS @{_FOREIGN_LAST_NIBBLE}\n",
        f"Manual dequeue.\n\nVERDICT: PASS @{_FOREIGN_PADDED}\n",
        f"> VERDICT: PASS @{HEAD}\n\nmanual dequeue stands.\n",
    ],
)
def test_quoted_or_foreign_pass_does_not_excuse_a_dequeue(body: str) -> None:
    """A quoted PASS, or a PASS pinned to another commit, leaves the dequeue hold."""
    assert _suppression([_comment("d-sorgcodexagent", body, "2026-12-04T05:38:07Z")]) == MANUAL_HOLD


def test_short_prefix_of_this_head_still_counts_as_its_pass() -> None:
    """A 7-character pin matches only when it is a prefix of the full head."""
    body = f"VERDICT: PASS @{HEAD[:7]}\n\nclearing prior manual dequeue"
    comments = [_comment("d-sorggeminiagent", body, "2026-12-04T05:38:07Z")]
    assert _suppression(comments) == (False, "")
