"""#4827: ``_pr_reviews`` must never pass ``&`` to gh on Windows hosts.

The fleet-gh wrapper (``C:/Users/<user>/.claude/fleet-gh/bin``) is a batch script.
When ``gh api`` is handed a URL carrying an inline query with an ``&`` separator —
``reviews?per_page=100&page=2`` — cmd.exe re-splits the joined command line at
``&`` and runs ``page=2`` as a separate command, so the guard receives a
truncated URL (or a spurious shell error) instead of page two. On the desk
hosts this made the Reviews-surface read (#4802/#4825) unusable for arming.

The pinned contract is the gh-safe form: query parameters as separate ``-F``
argv tokens under an explicit ``-X GET``. The explicit method is load-bearing,
not decoration: ``gh api`` flips to POST when fields are supplied without it,
and POST to ``/pulls/{pr}/reviews`` *creates a review* — a read path must never
carry that risk.
"""

from __future__ import annotations

from tests.test_automerge_guard import HEAD_SHA, CleanGh, automerge_guard


def _page(rows: int) -> list[dict[str, object]]:
    return [{"state": "COMMENTED", "body": "", "commit_id": HEAD_SHA, "user": {"login": "x"}} for _ in range(rows)]


def _review_calls(fake: CleanGh) -> list[list[str]]:
    return [call for call in fake.calls if any("/reviews" in part for part in call)]


def test_no_argv_token_for_the_reviews_read_contains_an_ampersand() -> None:
    """Post: every token of every reviews argv is free of the cmd.exe separator."""
    fake = CleanGh(review_pages=[_page(100), _page(3)])
    rows = automerge_guard._pr_reviews(fake, "o/r", 7)
    calls = _review_calls(fake)
    assert len(calls) == 2, "pagination must still walk to the short page"
    assert len(rows) == 103
    for call in calls:
        for part in call:
            assert "&" not in part, f"cmd.exe would split this argv: {call}"


def test_pagination_parameters_travel_as_separate_field_tokens() -> None:
    fake = CleanGh(review_pages=[_page(100), _page(0)])
    automerge_guard._pr_reviews(fake, "o/r", 7)
    for page, call in enumerate(_review_calls(fake), start=1):
        assert "-F" in call
        assert "per_page=100" in call
        assert f"page={page}" in call
        assert not any(part.startswith("repos/") and "?" in part for part in call)


def test_the_field_carrying_call_pins_the_get_method() -> None:
    """Without ``-X GET`` the -F fields would silently POST and create a review."""
    fake = CleanGh(review_pages=[_page(0)])
    automerge_guard._pr_reviews(fake, "o/r", 7)
    (call,) = _review_calls(fake)
    method = call[call.index("-X") + 1] if "-X" in call else None
    assert method == "GET", call
