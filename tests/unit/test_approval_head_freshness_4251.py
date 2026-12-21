"""RD #4251 slice: an approval only counts for a head it could have seen.

Replays the UpstreamDrift #16967 shape, where GitHub re-bound a review filed at
``2026-12-21T13:48:07Z`` to head ``073d1202``, a commit that did not exist until
``2026-12-21T14:52:26Z``. The gate must refuse that arm, and must still accept an
older approval when the advance commit added no content: the reviewed commit is an
ancestor of the head and the head's tree equals that commit's tree.

Pure unit tests: no network and no ``gh``. The git facts are the rows GitHub's
``/pulls/{pr}/commits`` route returns, so the rule is exercised on the payload shape
the guard will actually read.
"""

from __future__ import annotations

import pytest

from shared_scripts import approval_head_freshness as freshness

pytestmark = pytest.mark.unit


def _oid(prefix: str) -> str:
    """A 40-character object id: a real #16967 prefix plus obvious padding.

    Built rather than literal so the fixture is visibly synthetic — a bare 40-hex
    string is flagged by ``detect-secrets`` as a high-entropy secret.
    """
    return (prefix + "0" * 40)[:40]


GRANDPARENT = _oid("ab2e19f9")
REVIEWED = _oid("85b88e53")
MAIN_SIDE = _oid("fcb0aacf")
HEAD = _oid("073d1202")
UNRELATED = _oid("deadbeef")
GRANDPARENT_TREE = _oid("4d6c8e42")
REVIEWED_TREE = _oid("adf6f33b")
HEAD_TREE = _oid("b47327b9")
GRANDPARENT_AT = "2026-12-21T11:43:07Z"
REVIEWED_AT = "2026-12-21T13:27:43Z"
HEAD_AT = "2026-12-21T14:52:26Z"
#: The approval's own stamp, one hour before the head commit existed.
APPROVED_AT = "2026-12-21T13:48:07Z"


def _row(sha: str, at: str, tree: str, parents: tuple[str, ...] = ()) -> dict[str, object]:
    """One ``/pulls/{pr}/commits`` row: git objects only, never the message."""
    return {
        "sha": sha,
        "commit": {"committer": {"date": at}, "tree": {"sha": tree}, "message": "Merge origin/main into bot/x"},
        "parents": [{"sha": parent} for parent in parents],
    }


def _history(*, head_tree: str = HEAD_TREE) -> dict[str, freshness.CommitFact]:
    """The real #16967 chain: ``GRANDPARENT -> REVIEWED -> HEAD``, HEAD also merges ``MAIN_SIDE``."""
    return freshness.commit_facts(
        [
            _row(GRANDPARENT, GRANDPARENT_AT, GRANDPARENT_TREE),
            _row(REVIEWED, REVIEWED_AT, REVIEWED_TREE, (GRANDPARENT,)),
            _row(MAIN_SIDE, "2026-12-21T14:10:00Z", HEAD_TREE),
            _row(HEAD, HEAD_AT, head_tree, (REVIEWED, MAIN_SIDE)),
        ]
    )


# ---------------------------------------------------------------------------
# commit_facts: the git-object reader
# ---------------------------------------------------------------------------


def test_commit_facts_reads_sha_date_tree_and_parents() -> None:
    facts = _history()
    assert sorted(facts) == sorted([GRANDPARENT, REVIEWED, MAIN_SIDE, HEAD])
    head = facts[HEAD]
    assert head.committed_at == HEAD_AT
    assert head.tree_sha == HEAD_TREE
    assert head.parents == (REVIEWED, MAIN_SIDE)


def test_commit_facts_carries_no_commit_message() -> None:
    """The rule must not be able to read prose: only git objects are kept."""
    assert not hasattr(freshness.CommitFact, "message")
    assert "message" not in freshness.CommitFact.__dataclass_fields__


@pytest.mark.parametrize("junk", [{}, {"sha": "abc"}, {"sha": "abc", "commit": "nope"}, {"commit": {}}])
def test_commit_facts_skips_rows_it_cannot_read(junk: dict[str, object]) -> None:
    facts = freshness.commit_facts([junk, _row(HEAD, HEAD_AT, HEAD_TREE)])
    assert list(facts) == [HEAD]


def test_commit_facts_is_empty_for_a_history_that_was_never_read() -> None:
    assert freshness.commit_facts([]) == {}


# ---------------------------------------------------------------------------
# Rule 1 — the approval has to postdate the head commit
# ---------------------------------------------------------------------------


def test_approval_recorded_after_the_head_commit_counts() -> None:
    assert freshness.pre_head_approval_reason(_history(), HEAD, "2026-12-21T15:30:00Z") == ""


def test_approval_recorded_exactly_at_the_head_commit_counts() -> None:
    """Rule 1 is "at or after", so an equal stamp binds the head."""
    assert freshness.pre_head_approval_reason(_history(), HEAD, HEAD_AT) == ""


def test_approval_recorded_before_a_content_changing_head_is_refused() -> None:
    """Shape (a) from the brief: filed earlier and the head tree differs -> REFUSE."""
    reason = freshness.pre_head_approval_reason(_history(), HEAD, APPROVED_AT)
    assert reason.startswith("REFUSED pre_head_approval:")
    assert APPROVED_AT in reason
    assert HEAD_AT in reason
    assert "head tree differs from reviewed tree" in reason


def test_live_replay_of_upstreamdrift_16967_is_refused() -> None:
    """The gate must not arm 073d1202 on the review that predates it."""
    assert freshness.reviewed_commit_sha(_history(), HEAD, APPROVED_AT) == REVIEWED
    assert freshness.pre_head_approval_reason(_history(), HEAD, APPROVED_AT) != ""


# ---------------------------------------------------------------------------
# Rule 2 — ancestor plus identical tree still counts
# ---------------------------------------------------------------------------


def test_ancestor_with_an_identical_tree_still_counts() -> None:
    """Shape (b): the *actual* reviewed commit is an ancestor with an identical tree -> ALLOW."""
    facts = _history(head_tree=REVIEWED_TREE)
    assert freshness.reviewed_commit_sha(facts, HEAD, APPROVED_AT) == REVIEWED
    assert freshness.content_free_advance(facts, HEAD, REVIEWED) is True
    assert freshness.pre_head_approval_reason(facts, HEAD, APPROVED_AT, reviewed_sha=REVIEWED) == ""


def test_identical_tree_without_the_actual_reviewed_sha_is_refused() -> None:
    """Timestamp inference must not clear an approval: without the actual reviewed
    revision, an identical-tree ancestor proves nothing about what was judged."""
    facts = _history(head_tree=REVIEWED_TREE)
    reason = freshness.pre_head_approval_reason(facts, HEAD, APPROVED_AT)
    assert reason.startswith("REFUSED pre_head_approval:")


def test_dropped_reviewed_commit_is_refused_even_if_an_older_ancestor_matches() -> None:
    """Force-push shape: the approved commit left the ancestry, but an older ancestor
    carries the head's tree. Only the actual reviewed SHA may clear the gate."""
    dropped = _oid("11111111")
    facts = freshness.commit_facts(
        [
            _row(GRANDPARENT, "2026-12-21T10:00:00Z", HEAD_TREE),
            _row(_oid("22222222"), "2026-12-21T11:00:00Z", HEAD_TREE, (GRANDPARENT,)),
            _row(HEAD, HEAD_AT, HEAD_TREE, (_oid("22222222"),)),
        ]
    )
    reason = freshness.pre_head_approval_reason(facts, HEAD, APPROVED_AT, reviewed_sha=dropped)
    assert reason.startswith("REFUSED pre_head_approval:")


def test_reviewed_sha_naming_the_head_itself_does_not_clear_a_pre_head_approval() -> None:
    facts = _history(head_tree=HEAD_TREE)
    reason = freshness.pre_head_approval_reason(facts, HEAD, APPROVED_AT, reviewed_sha=HEAD)
    assert reason.startswith("REFUSED pre_head_approval:")


def test_reviewed_sha_committed_after_the_approval_does_not_clear_it() -> None:
    """The named reviewed commit must itself predate the approval."""
    facts = _history(head_tree=REVIEWED_TREE)
    late = _oid("33333333")
    facts = freshness.commit_facts(
        [
            _row(REVIEWED, REVIEWED_AT, REVIEWED_TREE),
            _row(late, "2026-12-21T14:00:00Z", REVIEWED_TREE, (REVIEWED,)),
            _row(HEAD, HEAD_AT, REVIEWED_TREE, (late,)),
        ]
    )
    reason = freshness.pre_head_approval_reason(facts, HEAD, APPROVED_AT, reviewed_sha=late)
    assert reason.startswith("REFUSED pre_head_approval:")


def test_reviewed_commit_is_the_newest_ancestor_at_or_before_the_approval() -> None:
    facts = _history()
    assert freshness.reviewed_commit_sha(facts, HEAD, REVIEWED_AT) == REVIEWED
    assert freshness.reviewed_commit_sha(facts, HEAD, "2026-12-21T12:00:00Z") == GRANDPARENT


def test_an_older_identical_tree_does_not_clear_the_approval() -> None:
    """The reviewer judged the head of their moment, not any ancestor that happens to match."""
    facts = freshness.commit_facts(
        [
            _row(GRANDPARENT, REVIEWED_AT, HEAD_TREE),
            _row(REVIEWED, "2026-12-21T13:40:00Z", REVIEWED_TREE, (GRANDPARENT,)),
            _row(HEAD, HEAD_AT, HEAD_TREE, (REVIEWED,)),
        ]
    )
    assert freshness.reviewed_commit_sha(facts, HEAD, APPROVED_AT) == REVIEWED
    assert freshness.pre_head_approval_reason(facts, HEAD, APPROVED_AT).startswith("REFUSED pre_head_approval:")


def test_identical_tree_outside_the_head_ancestry_does_not_clear_the_approval() -> None:
    """Rule 2 needs ancestry *and* tree identity."""
    facts = freshness.commit_facts(
        [
            _row(UNRELATED, REVIEWED_AT, HEAD_TREE),
            _row(REVIEWED, REVIEWED_AT, REVIEWED_TREE),
            _row(HEAD, HEAD_AT, HEAD_TREE, (REVIEWED,)),
        ]
    )
    assert freshness.ancestors_of(HEAD, facts) == frozenset({REVIEWED})
    assert freshness.content_free_advance(facts, HEAD, UNRELATED) is False
    assert freshness.pre_head_approval_reason(facts, HEAD, APPROVED_AT).startswith("REFUSED pre_head_approval:")


def test_advance_with_no_ancestor_that_predates_the_approval_is_refused() -> None:
    """Nothing in the known history existed when the approval was filed."""
    facts = freshness.commit_facts(
        [
            _row(MAIN_SIDE, "2026-12-21T14:30:00Z", HEAD_TREE),
            _row(HEAD, HEAD_AT, HEAD_TREE, (MAIN_SIDE,)),
        ]
    )
    reason = freshness.pre_head_approval_reason(facts, HEAD, APPROVED_AT)
    assert reason.startswith("REFUSED pre_head_approval:")
    assert "no commit in the head's ancestry predates the approval" in reason


# ---------------------------------------------------------------------------
# Rule 4 — fail closed on unreadable history or stamps (Barb matrix (a))
# ---------------------------------------------------------------------------


def test_missing_history_is_refused() -> None:
    """Unavailable history must refuse, not silently allow the arm."""
    assert freshness.pre_head_approval_reason({}, HEAD, APPROVED_AT).startswith("REFUSED pre_head_approval:")


def test_head_missing_from_the_history_is_refused() -> None:
    facts = freshness.commit_facts([_row(REVIEWED, REVIEWED_AT, REVIEWED_TREE)])
    assert freshness.pre_head_approval_reason(facts, HEAD, APPROVED_AT).startswith("REFUSED pre_head_approval:")


def test_head_without_a_committer_date_is_refused() -> None:
    facts = freshness.commit_facts(
        [
            _row(REVIEWED, REVIEWED_AT, REVIEWED_TREE),
            _row(HEAD, "", HEAD_TREE, (REVIEWED,)),
        ]
    )
    assert freshness.pre_head_approval_reason(facts, HEAD, APPROVED_AT).startswith("REFUSED pre_head_approval:")


@pytest.mark.parametrize("stamp", ["", "   ", "not-a-timestamp", "2026-13-45T99:99:99Z", "2026-12-21"])
def test_unusable_approval_stamp_is_refused(stamp: str) -> None:
    assert freshness.pre_head_approval_reason(_history(), HEAD, stamp).startswith("REFUSED pre_head_approval:")


def test_offsets_and_fractional_seconds_compare_as_instants() -> None:
    """GitHub stamps are ``Z``, but a sibling format must not invert the order."""
    assert freshness.pre_head_approval_reason(_history(), HEAD, "2026-12-21T14:52:26.500000+00:00") == ""
    assert freshness.pre_head_approval_reason(_history(), HEAD, "2026-12-21T13:48:07.000000Z") != ""


def test_shas_resolve_case_insensitively_and_by_unique_prefix() -> None:
    facts = _history()
    assert freshness.head_commit_date(facts, HEAD.upper()) == HEAD_AT
    assert freshness.head_commit_date(facts, HEAD[:10]) == HEAD_AT
    assert freshness.head_commit_date(facts, "0000000") == ""
    assert freshness.ancestors_of(HEAD[:10], facts) == frozenset({REVIEWED, MAIN_SIDE, GRANDPARENT})
