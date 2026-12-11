"""FC-021 (#5147): fail closed on fleet independence and owner-hold clearing.

A shared fleet App bot (``d-sorggeneralagent``) may veto, but it names no vendor
family, so it can never count as an independent approver. The same shared bots, and
``openbotgit`` pending its allowlist disposition, cannot lift an explicit owner
"leave unarmed" hold.
"""

from __future__ import annotations

import pytest
from coordination.merge_shepherd_exact_head import (
    _independent,
    collect_review_passes_from_comments,
)
from coordination.merge_shepherd_requeue import (
    _authorized_retry_author,
    _owner_unarmed_active,
)

HEAD = "a" * 40
_OWNER_HOLD = (
    "2026-12-01T00:00:00Z",
    "pr-description",
    "Owner: leave unarmed until I say otherwise.",
)


def _retry(at: str, login: str) -> tuple[str, str, str]:
    return (at, login, "retry authorized")


@pytest.mark.unit
@pytest.mark.parametrize(
    ("reviewer", "author"),
    [("fleet", "codex"), ("codex", "fleet"), ("fleet", "fleet"), ("fleet", "")],
)
def test_fleet_family_is_never_independent(reviewer: str, author: str) -> None:
    assert _independent(reviewer, author) is False


@pytest.mark.unit
def test_distinct_vendor_families_stay_independent() -> None:
    assert _independent("anthropic", "openai") is True


@pytest.mark.unit
def test_fleet_app_pass_is_not_an_independent_approval() -> None:
    comment = {
        "body": f"STAFF_RESULT: review approve #42 @{HEAD}",
        "author": {"login": "d-sorggeneralagent[bot]"},
        "createdAt": "2026-12-02T00:00:00Z",
    }
    assert collect_review_passes_from_comments([comment], 42, author_login="d-sorgcodexagent[bot]") == ()


@pytest.mark.unit
def test_fleet_app_veto_still_counts() -> None:
    comment = {
        "body": f"STAFF_RESULT: review changes #42 @{HEAD}",
        "author": {"login": "d-sorggeneralagent[bot]"},
        "createdAt": "2026-12-02T00:00:00Z",
    }
    rows = collect_review_passes_from_comments([comment], 42, author_login="d-sorgcodexagent[bot]")
    assert [row.verdict for row in rows] == ["reject"]


@pytest.mark.unit
@pytest.mark.parametrize("login", ["d-sorggeneralagent[bot]", "d-sorggeminiagent[bot]", "openbotgit[bot]"])
def test_shared_bots_cannot_clear_an_owner_unarmed_hold(login: str) -> None:
    assert _owner_unarmed_active([_OWNER_HOLD, _retry("2026-12-02T00:00:00Z", login)]) is True
    assert _authorized_retry_author(login) is False


@pytest.mark.unit
@pytest.mark.parametrize("login", ["dieterolson", "openbot-barb"])
def test_owner_and_barb_can_clear_an_owner_unarmed_hold(login: str) -> None:
    assert _owner_unarmed_active([_OWNER_HOLD, _retry("2026-12-02T00:00:00Z", login)]) is False
