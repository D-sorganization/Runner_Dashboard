"""Bypasses of the shared-login PASS rule found in review of PR 5616 (#5615).

Each case was accepted by the first port. Every ambiguous post must refuse the PASS.
"""

from __future__ import annotations

from typing import Any

import pytest

from scripts import automerge_guard
from shared_scripts.independent_exact_head_review import (
    SharedLoginEvidence,
    parse_github_reviews,
    parse_issue_comments,
    shared_login_pass,
)
from shared_scripts.model_families import (
    UNMAPPED_FAMILY,
    author_families_or_refusal,
    every_commit_family,
    review_families,
)
from tests.unit.test_general_bot_exact_head_pass_5615 import (
    CLAUDE,
    CODEX,
    GENERAL,
    HEAD,
    MARKER,
    MUSE,
    OLD,
    STRICT,
    Gate,
    Item,
    _body,
    _commit,
    _on_comments,
    _on_reviews,
    _post,
    _verdict,
)

pytestmark = pytest.mark.unit

PLAIN = MARKER[3:]
UNKNOWN = MARKER.replace("grok-4.7-high", "mystery-9000")


@pytest.fixture(params=[_on_comments, _on_reviews], ids=["comments", "reviews"])
def gate(request: pytest.FixtureRequest) -> Gate:
    """Return True when the guard records an exact-head PASS."""
    return request.param  # type: ignore[no-any-return]


def _evidence(*posts: Item) -> SharedLoginEvidence:
    return SharedLoginEvidence(HEAD, [_commit()], posts)


# --- 1. The marker that is validated is the marker that is parsed ------------------


@pytest.mark.parametrize(
    "body",
    [
        f"I have not posted an {PLAIN.replace('`', '')}\nPASS @{HEAD}\n{UNKNOWN.lower()}\n",
        f"I have not posted an {PLAIN}\nPASS @{HEAD}\n{MARKER.lower()}\n",
        f"{MARKER.lower()}\nPASS @{HEAD}\n",
        f"{MARKER} and an {PLAIN.replace('`', '')}\nPASS @{HEAD}\n",
    ],
    ids=["unknown-last", "known-last", "lowercase-only", "two-on-one-line"],
)
def test_marker_in_another_case_or_place_never_vouches_for_the_parsed_one(gate: Gate, body: str) -> None:
    assert not gate([_commit()], _post(body))


@pytest.mark.parametrize(
    "fence", ["~~~\n{}\n~~~", "```\n{}", "````\n```\n{}\n```\n````"], ids=["tilde", "open", "four"]
)
def test_pass_in_a_fence_the_stripper_cannot_remove_is_refused(gate: Gate, fence: str) -> None:
    assert not gate([_commit()], _post(fence.format(_body())))


@pytest.mark.parametrize("wrap", ["> {}\n> PASS @{}", "```\n{}\nPASS @{}\n```"], ids=["quoted", "fenced"])
def test_row_describes_the_live_block_not_a_quoted_one(wrap: str) -> None:
    quoted = wrap.format(MARKER.replace("grok-4.7-high", "qwen3-coder"), HEAD[:7])
    post = _post(f"{_body()}\n{quoted}\n")
    (row,) = parse_issue_comments([post], author_login=CODEX, evidence=_evidence(post))
    assert (row.verdict, row.head_sha, row.reviewer_model) == ("PASS", HEAD, "grok-4.7-high")
    assert row.created_at == post["created_at"]
    assert row.reviewer_login == GENERAL


# --- 2. Every objection in a post counts, not only the first or the last -----------


def _fields(sha: str, verdict: str = "FIX-NEEDED") -> str:
    return f"- Commit: {sha}\n- Verdict: {verdict}\n"


@pytest.mark.parametrize("objector", [CODEX, "dieterolson"])
@pytest.mark.parametrize(
    "text",
    [
        f"{_fields(OLD)}\nThen the next head.\n\n{_fields(HEAD)}",
        f"{_fields(OLD)}{_fields(HEAD, 'BLOCKED')}",
        f"- Verdict: FIX-NEEDED\n- Commit: {OLD}\n- Verdict: BLOCKED\n- Commit: {HEAD}\n",
        f"STAFF_RESULT: review changes #7 @{HEAD}\nSTAFF_RESULT: review escalate #7 @{HEAD}",
        f"STAFF_RESULT: independent_review FIX-NEEDED #7 @{HEAD}\nSTAFF_RESULT: review changes #7 @{OLD}",
        f"STAFF_RESULT: review changes #7 @{HEAD} STAFF_RESULT: review approve #7 @{HEAD}",
    ],
    ids=["two-lists", "adjacent-lists", "verdict-first", "escalate-last", "older-last", "one-line"],
)
def test_no_objection_hides_behind_another(objector: str, text: str) -> None:
    objection = _post(text, objector, 7)
    assert not _verdict([_commit()], [objection, _post(_body())], []).pass_head_sha
    assert not _verdict([_commit()], [_post(_body())], [_post(text, objector, 7, "COMMENTED")]).pass_head_sha


@pytest.mark.parametrize("commit_id", ["", None], ids=["empty", "null"])
def test_changes_requested_without_a_commit_id_may_be_about_this_head(commit_id: Any) -> None:
    objection = _post("Needs work.", "dieterolson", 7, "CHANGES_REQUESTED") | {"commit_id": commit_id}
    assert not _verdict([_commit()], [_post(_body())], [objection]).pass_head_sha


def test_objections_at_older_heads_only_do_not_hold() -> None:
    older = "77e30373" * 5
    text = f"{_fields(OLD)}\nNext.\n\n{_fields(older)}\nSTAFF_RESULT: review changes #7 @{OLD}"
    commits = [_commit(sha=older), _commit(sha=OLD), _commit()]
    assert _verdict(commits, [_post(text, CODEX, 7), _post(_body())], []).pass_head_sha


# --- 3. A review counts only when GitHub binds it to the full head -----------------


@pytest.mark.parametrize("state", ["APPROVED", "COMMENTED"])
@pytest.mark.parametrize("commit_id", ["", None, HEAD[:7], HEAD[:39], OLD], ids=["empty", "null", "7", "39", "old"])
def test_review_without_the_full_head_commit_id_is_refused(state: str, commit_id: Any) -> None:
    review = _post(_body(), state=state)
    assert _verdict([_commit()], [], [review]).pass_head_sha
    assert not _verdict([_commit()], [], [review | {"commit_id": commit_id}]).pass_head_sha


@pytest.mark.parametrize("missing", ["commit_id", "submitted_at"])
def test_review_object_missing_a_key_is_not_read_as_a_comment(missing: str) -> None:
    review = {key: value for key, value in _post(_body(), state="APPROVED").items() if key != missing}
    counted = parse_github_reviews([review], author_login=CODEX, evidence=_evidence(review))
    assert bool(counted) is (missing != "commit_id")


def test_review_fields_without_a_state_are_refused() -> None:
    post = _post(_body()) | {"commit_id": HEAD}
    assert parse_issue_comments([post], author_login=CODEX, evidence=_evidence(post)) == []


# --- 4. Every commit trailer that names a family counts ----------------------------


@pytest.mark.parametrize(
    "trailer",
    [
        "Co-Authored-By: Grok <grok@x.ai>",
        "co-authored-by:\n  Grok <noreply@example.com>",
        "Agent-Id: grok-desk-001",
        "Agent-Id:\n  grok-desk-001",
        "Model:\n  cursor/grok-4.7",
        "Model: agy/\n  grok-4.7",
        "Model : grok-4.7",
    ],
)
def test_reviewer_family_named_by_any_trailer_is_refused(gate: Gate, trailer: str) -> None:
    earlier = _commit(f"{trailer}\nModel: gpt-6" if "Model" not in trailer else trailer, sha=OLD)
    assert not gate([earlier, _commit()], _post(_body()))


@pytest.mark.parametrize(
    ("trailer", "family"),
    [
        ("Co-Authored-By: Gemini <gemini@google.com>", "google"),
        ("Co-Authored-By: Opus 5.6 <noreply@example.com>", "anthropic"),
        ("Co-Authored-By: Pair <noreply@anthropic.com>", "anthropic"),
        ("Agent-Id: muse-desk-001", "meta"),
        ("Model:\r\n  qwen3-coder", "qwen"),
    ],
)
def test_trailer_family_is_an_author(trailer: str, family: str) -> None:
    families, refusal = author_families_or_refusal([_commit(trailer, sha=OLD), _commit("Model: gpt-6")])
    assert refusal == ""
    assert family in families


@pytest.mark.parametrize("gap", ["\n  ", "\r\n\t", "\n", "\n\n"], ids=["folded", "crlf", "next-line", "blank-line"])
def test_unmapped_model_on_a_later_line_holds(gap: str) -> None:
    commits = [_commit(f"Model:{gap}mystery-9000", sha=OLD), _commit()]
    assert "unmapped_author_family" in author_families_or_refusal(commits)[1]
    body = _body(MARKER.replace("grok-4.7-high", "claude-opus-5-6")).replace("model: grok-4.7-high", "model: opus")
    assert _verdict(commits, [_post(body, CLAUDE)], []).held


def test_human_co_author_changes_nothing(gate: Gate) -> None:
    assert gate([_commit(f"Co-Authored-By: Sam Lee <sam@example.com>\n{STRICT}")], _post(_body()))


def test_lane_id_of_no_known_family_needs_a_model_trailer() -> None:
    assert every_commit_family([_commit("Agent-Id: desk-001")]) == frozenset()
    assert every_commit_family([_commit(f"Agent-Id: desk-001\n{MUSE}")]) == {"meta", "openai"}


@pytest.mark.parametrize("line", ["Model:\n  mystery-9000", "Reviewer model:\nmuse-ember-1.1"])
def test_review_model_on_the_next_line_counts(gate: Gate, line: str) -> None:
    assert not gate([_commit()], _post(_body(extra=line)))
    assert review_families(CLAUDE, line) & {UNMAPPED_FAMILY, "meta"}


# --- Shared login in either API shape ----------------------------------------------


def test_shared_login_without_the_bot_suffix_supersedes_no_dequeue(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordination import merge_shepherd_exact_head  # noqa: PLC0415

    monkeypatch.setattr(merge_shepherd_exact_head, "utc_stamp", lambda _stamp: "2999-01-01T00:00:00Z")
    assert automerge_guard._superseding_pass_at("x", pass_author_login="d-sorgclaudeagent")
    assert automerge_guard._superseding_pass_at("x", pass_author_login="D-sorgGeneralAgent") == ""


# --- 5. Only CRLF, CR and LF end a line --------------------------------------------

#: What ``str.splitlines`` also splits at, then other control characters.
SEPARATORS = ["\v", "\f", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029", "\x00", "\x08", "\x1b", "\x1f", "\x7f"]


@pytest.mark.parametrize("separator", SEPARATORS, ids=ascii)
@pytest.mark.parametrize(
    "template",
    [
        _body(verdict=f"PASS @{HEAD}{{}}is withheld"),
        _body(verdict=f"NOT{{}}PASS @{HEAD}"),
        _body().replace("Verdict: ", "NOT{}"),
        _body().replace("Verdict: ", "NOT{0}{0}"),
        _body(extra="See the notes{}below."),
        _body(extra="Notes{}Model: muse-ember-1.1"),
    ],
    ids=["trailing-words", "negated", "negated-unlabelled", "negated-paragraph", "elsewhere", "model-line"],
)
def test_other_separator_or_control_character_is_refused(gate: Gate, template: str, separator: str) -> None:
    body = template.format(separator, separator)
    post = _post(body)
    review = _post(body, state="APPROVED")
    assert not gate([_commit()], post)
    assert parse_issue_comments([post], author_login=CODEX, evidence=_evidence(post)) == []
    assert parse_github_reviews([review], author_login=CODEX, evidence=_evidence(review)) == []
    assert shared_login_pass(post, author_login=CODEX, evidence=_evidence(post)) is None


@pytest.mark.parametrize("ending", ["\r\n", "\n", "\r"], ids=["crlf", "lf", "cr"])
def test_every_real_line_ending_reads_the_same(gate: Gate, ending: str) -> None:
    def ended(body: str) -> Item:
        return _post(body.replace("\r\n", "\n").replace("\n", ending))

    assert gate([_commit()], ended(_body(extra="\n\tindented by a tab\n")))
    assert not gate([_commit()], ended(_body(extra="Model: muse-ember-1.1")))
    assert not gate([_commit()], ended(_body(extra=f"\n> quoted\n\nFIX-NEEDED @{HEAD}")))
    assert not gate([_commit()], ended(_body(verdict=f"NOT PASS @{HEAD}")))


def test_quoted_line_ended_by_cr_does_not_hide_another_posts_objection(gate: Gate) -> None:
    objection = _post(f"> quoted\r\rFIX-NEEDED @{HEAD}", "dieterolson", 7)
    assert not gate([_commit()], objection, _post(_body()))
