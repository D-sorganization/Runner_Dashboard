"""Issue 5644: follow-ups to the strict general-bot PASS form, on main (#5616 untouched).

Covers the fail-closed pieces that apply to the guard copy on main:

3. ``glm-5.3-flash:cloud`` is configured in ``staff_model_tiers.json`` but named no
   known family in the guard's author-family vocabulary, so it could never satisfy
   a family rule. The other configured tier ids (``opus``/``sonnet``/``haiku``/
   ``composer-2.5``) get their families too — recognition only ever refuses more.
4. A later PASS from another provider App displaced the dequeuer's own
   reapproval: Claude dequeues, Claude reapproves, then a Gemini PASS makes the
   arm refuse the head anyway. The dequeuer's own PASS must still release it,
   while a head nobody-but-the-dequeuer approved stays refused.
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
    author_provider_family,
    independent_review_hold_reason,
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
    ],
)
def test_configured_tier_ids_name_their_family(model: str, family: str) -> None:
    assert author_provider_family(model) == family


def test_glm_author_is_not_confused_with_another_family() -> None:
    """A GLM author's family is zhipu, never anthropic/openai/google (fail-closed identity)."""
    assert author_provider_family("glm-5.3-flash:cloud") != "anthropic"
    assert author_provider_family("glm-5.3-flash:cloud") != "openai"
    assert author_provider_family("") == ""


# --- 4. the dequeuer's own reapproval is not displaced by a later PASS ----------


def test_arm_releases_when_dequeuer_reapproved_before_another_apps_later_pass() -> None:
    fake = _fake(pass_logins=[(CLAUDE_BOT, _ago(2)), (GEMINI_BOT, _ago(1))])
    result = automerge_guard.arm_auto_merge("o/r", 1, runner=fake)
    assert result.armed is True, result.detail
    assert "manual_dequeue_without_authorization" not in result.detail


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


# --- 2. REVIEW.md asks for the strict form --------------------------------------


def test_review_md_asks_for_the_strict_model_form() -> None:
    text = (Path(__file__).resolve().parents[2] / "REVIEW.md").read_text(encoding="utf-8")
    assert "Reviewer model:" in text
    assert "Model:" in text
