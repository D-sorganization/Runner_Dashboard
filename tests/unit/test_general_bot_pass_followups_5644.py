"""Issue 5644: follow-ups to the strict general-bot PASS form, on main (#5616 untouched).

Covers the fail-closed pieces that apply to the guard copy on main:

3. ``glm-5.3-flash:cloud`` is configured in ``staff_model_tiers.json`` but named no
   known family in the guard's author-family vocabulary, so it could never satisfy
   a family rule. The other configured tier ids (``opus``/``sonnet``/``haiku``/
   ``composer-2.5``) get their families too. Recognition cuts both ways: a
   proven cross-family PASS now counts for a newly familied author (pinned by
   ``test_newly_familied_author_accepts_cross_family_model_less_pass``), while a
   same-family PASS that previously slipped the fallback now refuses (pinned by
   ``test_newly_familied_author_refuses_same_family_named_pass``).
4. A later PASS from another provider App displaced the dequeuer's own
   reapproval: Claude dequeues, Claude reapproves, then a Gemini PASS makes the
   arm refuse the head anyway. The dequeuer's own PASS must still release it,
   while a head nobody-but-the-dequeuer approved stays refused — and a PASS the
   dequeuer filed *before* dequeuing was withdrawn by that dequeue and answers
   nothing (#5653 review) — and a dequeuer PASS past the 72h TTL answers
   nothing either, even when a third App PASSed freshly afterwards
   (``test_expired_reapproval_is_not_revived_by_another_apps_pass``).
5. The refusal wording separates "a PASS at this head does not count" from
   "no PASS at this head", instead of reporting both as one opaque verdict.
2. ``REVIEW.md`` asks reviewers for the strict form (one ``Reviewer model:`` line).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from scripts import automerge_guard
from shared_scripts.independent_exact_head_review import (
    IndependentHeadReview,
    author_provider_family,
    independent_review_hold_reason,
    parse_github_reviews,
    parse_issue_comments,
)
from tests.test_automerge_guard import HEAD_SHA
from tests.unit.test_automerge_guard_queue_hygiene_4784 import _QueueTimelineGh

pytestmark = pytest.mark.unit

CLAUDE_BOT = "d-sorgclaudeagent[bot]"
GEMINI_BOT = "d-sorggeminiagent[bot]"
CODEX_BOT = "d-sorgcodexagent[bot]"
AUTHOR_LABEL = "agent-model:gpt-5-codex"
STAMP = "%Y-%m-%dT%H:%M:%SZ"


def _ago(hours: float) -> str:
    return (datetime.now(UTC) - timedelta(hours=hours)).strftime(STAMP)


def _pass_review(login: str, at: str) -> dict[str, Any]:
    return {
        "state": "APPROVED",
        "submitted_at": at,
        "user": {"login": login},
        "commit_id": HEAD_SHA,
        "body": (
            "## Independent Exact-Head Acceptance Review (`review-5644` / `gemini-4-neon`)\n\n"
            f"**Head verified:** {HEAD_SHA}\n\n---\n\nPASS @{HEAD_SHA}\n"
        ),
        "html_url": f"https://github.com/o/r/pull/1#pullrequestreview-{at[-6:]}",
    }


def _fake(*, pass_logins: list[tuple[str, str]]) -> _QueueTimelineGh:
    """Claude manually dequeued this unchanged head 3h ago; PASSes follow in order."""
    return _QueueTimelineGh(
        queue_events=[(_ago(3), "removed_from_merge_queue", "manual", CLAUDE_BOT)],
        reviews=[_pass_review(login, at) for login, at in pass_logins],
        labels=[AUTHOR_LABEL],
        head_date=_ago(150),
    )


# --- 3. configured tier ids name a known family in the guard vocabulary --------


@pytest.mark.parametrize(
    ("model", "family"),
    [
        ("glm-5.3-flash:cloud", "zhipu"),
        ("ollama/glm-5.3-flash:cloud", "zhipu"),
        ("zhipu", "zhipu"),
        ("opus", "anthropic"),
        ("sonnet", "anthropic"),
        ("haiku", "anthropic"),
        ("composer-2.5", "cursor"),
        ("muse-ember-1.1", "muse"),
        ("muse/muse-ember-1.1", "muse"),
    ],
)
def test_configured_tier_ids_name_their_family(model: str, family: str) -> None:
    assert author_provider_family(model) == family


def test_glm_author_is_not_confused_with_another_family() -> None:
    """A GLM author's family is zhipu, never anthropic/openai/google (fail-closed identity)."""
    assert author_provider_family("glm-5.3-flash:cloud") != "anthropic"
    assert author_provider_family("glm-5.3-flash:cloud") != "openai"
    assert author_provider_family("") == ""


def test_muse_author_is_not_confused_with_another_family() -> None:
    """Item 1: a Muse author's family is muse, never anthropic/openai/google."""
    assert author_provider_family("muse-ember-1.1") != "anthropic"
    assert author_provider_family("muse-ember-1.1") != "openai"
    assert author_provider_family("muse-ember-1.1") != "google"
    assert author_provider_family("unknown-model-x") == ""


def test_muse_family_agrees_in_backend_vocabulary() -> None:
    """Item 1: the backend copies name the same muse family (no drift).

    A conflicting provider/model pair fails closed to no family, exactly like
    every other vendor pair in ``_model_family``.
    """
    from coordination.merge_shepherd_exact_head import _model_family, resolve_author_family

    assert _model_family("muse-ember-1.1") == "muse"
    assert _model_family("muse/muse-ember-1.1") == "muse"
    assert _model_family("muse/claude-opus-5-6") == ""
    assert resolve_author_family("muse", "muse-ember-1.1") == "muse"
    assert resolve_author_family("claude", "muse-ember-1.1") == ""


# --- 4. the dequeuer's own reapproval is not displaced by a later PASS ----------


def test_arm_releases_when_dequeuer_reapproved_before_another_apps_later_pass() -> None:
    fake = _fake(pass_logins=[(CLAUDE_BOT, _ago(2)), (GEMINI_BOT, _ago(1))])
    result = automerge_guard.arm_auto_merge("o/r", 1, runner=fake)
    assert result.armed is True, result.detail
    assert "manual_dequeue_without_authorization" not in result.detail


def test_arm_refused_when_dequeuers_only_pass_predates_the_dequeue() -> None:
    """A PASS filed before the dequeue was withdrawn by that same dequeue (#5653 review).

    Claude PASSed 4h ago, Claude dequeued the unchanged head 3h ago, Gemini
    PASSed 1h ago. Claude never reapproved after withdrawing, so the head
    stays refused even though a Claude PASS exists at the head.
    """
    fake = _fake(pass_logins=[(CLAUDE_BOT, _ago(4)), (GEMINI_BOT, _ago(1))])
    result = automerge_guard.arm_auto_merge("o/r", 1, runner=fake)
    assert result.armed is False, result.detail
    assert "manual_dequeue_without_authorization" in result.detail


def test_expired_reapproval_is_not_revived_by_another_apps_pass() -> None:
    """#5653 review 6577428871: an expired dequeuer PASS answers no dequeue.

    Claude dequeued 100h ago and reapproved 90h ago (past the 72h TTL);
    Gemini PASSed 1h ago. The fresh third-App PASS must not revive the
    expired reapproval: ``main`` refuses this head.
    """
    fake = _QueueTimelineGh(
        queue_events=[(_ago(100), "removed_from_merge_queue", "manual", CLAUDE_BOT)],
        reviews=[_pass_review(CLAUDE_BOT, _ago(90)), _pass_review(GEMINI_BOT, _ago(1))],
        labels=[AUTHOR_LABEL],
        head_date=_ago(150),
    )
    result = automerge_guard.arm_auto_merge("o/r", 1, runner=fake)
    assert result.armed is False, result.detail
    assert "manual_dequeue_without_authorization" in result.detail


def test_malformed_pass_stamp_answers_no_dequeue() -> None:
    """#5653 review item 3: stamps are parsed, not compared as raw strings.

    A malformed PASS stamp (dequeue stamp plus a suffix) must not answer the
    dequeue even though it sorts after it lexically.
    """
    dequeued_at = _ago(3)
    events = [{"createdAt": dequeued_at, "event": "removed_from_merge_queue", "reason": "manual", "actor": CLAUDE_BOT}]
    assert (
        automerge_guard._passes_answer_named_dequeues(events, [CLAUDE_BOT], [(CLAUDE_BOT, f"{dequeued_at}x")]) is False
    )


def test_arm_still_refused_when_dequeuer_never_reapproved() -> None:
    """Fail-closed guard: two other Apps' PASSes still do not answer Claude's dequeue."""
    fake = _fake(pass_logins=[(GEMINI_BOT, _ago(2)), (CODEX_BOT, _ago(1))])
    result = automerge_guard.arm_auto_merge("o/r", 1, runner=fake)
    assert result.armed is False, result.detail
    assert "manual_dequeue_without_authorization" in result.detail


def test_verdict_carries_every_eligible_pass_login() -> None:
    fake = _fake(pass_logins=[(CLAUDE_BOT, _ago(2)), (GEMINI_BOT, _ago(1))])
    verdict = automerge_guard.evaluate_hold("o/r", 1, runner=fake)
    assert verdict.held is False, verdict.describe()
    assert verdict.pass_author_login == GEMINI_BOT
    assert set(verdict.pass_author_logins) == {CLAUDE_BOT, GEMINI_BOT}


# --- 5. clearer refusal when a PASS at the head does not count ------------------


def _comment(verdict: str, sha: str, *, reviewer: str, at: str = "2026-11-10T07:31:36Z") -> dict[str, Any]:
    return {
        "body": (
            f"### Independent Exact-Head Acceptance Review (`seat` / `{reviewer}`) — Verdict: `{verdict} @{sha}`\n"
        ),
        "created_at": at,
        "user": {"login": "d-sorg-runner-dashboard[bot]"},
    }


def test_refusal_says_a_pass_at_head_did_not_count() -> None:
    """Same-model PASS at the head: the wording must not claim no verdict exists."""
    head = "a" * 40
    reviews = parse_issue_comments([_comment("PASS", head, reviewer="gpt-5-codex")])
    reasons = independent_review_hold_reason(reviews, head_sha=head, author_model="gpt-5-codex")
    assert reasons, "a same-model PASS must still hold the head (fail-closed)"
    assert "not counted" in reasons[0], reasons


def test_refusal_keeps_existing_wording_when_no_pass_at_head() -> None:
    head = "a" * 40
    reviews = parse_issue_comments([_comment("PASS", "b" * 40, reviewer="gemini-4-neon")])
    reasons = independent_review_hold_reason(reviews, head_sha=head, author_model="gpt-5-codex")
    assert reasons == ["no independent exact-head verdict at current head (no_independent_verdict_at_head)"]


def _model_less_claude_pass(head: str) -> Any:
    """A Claude App PASS naming no model: independence falls back to login family."""
    return parse_github_reviews(
        [
            {
                "state": "APPROVED",
                "submitted_at": "2026-11-10T07:31:36Z",
                "user": {"login": CLAUDE_BOT},
                "commit_id": head,
                "body": f"## Independent Exact-Head Acceptance Review\n\nPASS @{head}\n",
                "html_url": "https://github.com/o/r/pull/1#pullrequestreview-1",
            }
        ]
    )


@pytest.mark.parametrize("author_model", ["sonnet", "opus", "haiku"])
def test_newly_familied_author_refuses_same_family_named_pass(author_model: str) -> None:
    """#5653 review 6577428871 item 2: the new refusal direction, pinned.

    ``sonnet``/``opus``/``haiku`` named no family on ``main``, so a Claude App
    PASS naming a different Claude model id slipped the fallback and counted.
    Now that the author is familied anthropic, that same-family PASS refuses.
    (The anthropic-author half of the cross-family test below uses
    ``claude-sonnet-5``, which already had a family on ``main`` and so pins
    nothing new.)
    """
    head = "d" * 40
    reviews = parse_github_reviews(
        [
            {
                "state": "APPROVED",
                "submitted_at": "2026-11-10T07:31:36Z",
                "user": {"login": CLAUDE_BOT},
                "commit_id": head,
                "body": (
                    "## Independent Exact-Head Acceptance Review (`seat` / `claude-opus-4-5`)\n\n"
                    f"**Head verified:** {head}\n\nPASS @{head}\n"
                ),
                "html_url": "https://github.com/o/r/pull/1#pullrequestreview-9",
            }
        ]
    )
    held = independent_review_hold_reason(reviews, head_sha=head, author_model=author_model)
    assert held, f"a same-family PASS must refuse a newly familied {author_model!r} author"


@pytest.mark.parametrize("author_model", ["glm-5.3-flash:cloud", "composer-2.5", "muse-ember-1.1"])
def test_newly_familied_author_accepts_cross_family_model_less_pass(author_model: str) -> None:
    """Pin #5653 review item 2: naming the author family lets a proven cross-family PASS count.

    Before the family tokens landed, an unrecognised author family could never
    satisfy the fallback, so the head held. Now a Claude (anthropic) PASS for a
    zhipu/cursor author is independent, while the same PASS for an anthropic
    author still holds — recognition cuts both ways, it does not only refuse more.
    """
    head = "c" * 40
    reviews = _model_less_claude_pass(head)
    assert independent_review_hold_reason(reviews, head_sha=head, author_model=author_model) == []
    held = independent_review_hold_reason(reviews, head_sha=head, author_model="claude-sonnet-5")
    assert held, "a same-family (anthropic) author must still refuse the Claude PASS"


# --- 2. REVIEW.md asks for the strict form --------------------------------------


def test_review_md_asks_for_the_strict_model_form() -> None:
    text = (Path(__file__).resolve().parents[2] / "REVIEW.md").read_text(encoding="utf-8")
    assert "Reviewer model:" in text
    assert "Model:" in text


def test_verdict_pass_evidence_leaves_out_the_shared_login() -> None:
    """#5615 with #5644: a shared-login PASS proves no reviewer, so it answers no dequeue."""
    rows = [
        _row(CLAUDE_BOT, _ago(2)),
        _row("d-sorggeneralagent[bot]", _ago(1)),
    ]
    _stale, logins, stamps = automerge_guard._pass_evidence(
        rows,
        accepted=True,
        head_sha="a" * 40,
        author_model="gpt-5-codex",
        author_login="someone",
        known_shas=(),
    )
    assert logins == (CLAUDE_BOT,)
    assert [login for login, _at in stamps] == [CLAUDE_BOT]


def test_verdict_pass_evidence_leaves_out_an_author_family() -> None:
    """#5615: a family that wrote a commit cannot answer a dequeue with its PASS."""
    _stale, logins, _stamps = automerge_guard._pass_evidence(
        [_row(CLAUDE_BOT, _ago(1))],
        accepted=True,
        head_sha="a" * 40,
        author_model="gpt-5-codex",
        author_login="someone",
        known_shas=(),
        author_families=frozenset({"anthropic", "openai"}),
    )
    assert logins == ()


def _row(login: str, at: str) -> Any:
    model = "claude-opus-5-6" if login == CLAUDE_BOT else "grok-4.7-high"
    return IndependentHeadReview(
        verdict="PASS",
        head_sha="a" * 40,
        reviewer_login=login,
        reviewer_model=model,
        created_at=at,
        reviewer_families=frozenset({"anthropic" if login == CLAUDE_BOT else "xai"}),
    )
