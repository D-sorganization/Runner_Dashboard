"""An unmapped or oddly written model declaration never clears the arm gate (#5615).

Review 6571909563 of PR 5616 found three ways past the first rule: an ineligible PASS
retired a standing objection, a ``+`` bullet hid a ``Model:`` line, and CR line endings
hid one from every publisher but the shared login.
"""

from __future__ import annotations

import time

import pytest

from shared_scripts.independent_exact_head_review import parse_issue_comments, unresolved_veto_at_head
from shared_scripts.model_families import (
    UNMAPPED_FAMILY,
    author_families_or_refusal,
    declared_review_families,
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
    Gate,
    Item,
    _body,
    _commit,
    _on_comments,
    _on_reviews,
    _post,
)

pytestmark = pytest.mark.unit

GEMINI = "d-sorggeminiagent[bot]"
MYSTERY = "Model: mystery-9000"
ENDINGS = pytest.mark.parametrize("ending", ["\r\n", "\n", "\r"], ids=["crlf", "lf", "cr"])


@pytest.fixture(params=[_on_comments, _on_reviews], ids=["comments", "reviews"])
def gate(request: pytest.FixtureRequest) -> Gate:
    """Return True when the guard records an exact-head PASS."""
    return request.param  # type: ignore[no-any-return]


def _signed(model: str, login: str, hour: int, verdict: str = "PASS", extra: str = "") -> Item:
    body = _body(MARKER.replace("grok-4.7-high", model), f"{verdict} @{HEAD}", extra)
    return _post(body.replace("model: grok-4.7-high", f"model: {model}"), login, hour)


def _claude(hour: int, verdict: str = "PASS", extra: str = "", model: str = "claude-opus-5-6") -> Item:
    return _signed(model, CLAUDE, hour, verdict, extra)


def _ended(post: Item, ending: str) -> Item:
    return post | {"body": post["body"].replace("\r\n", "\n").replace("\n", ending)}


# --- 1. A post that cannot approve cannot retire an objection either ----------------


@pytest.mark.parametrize("verdict", ["PASS", "WITHDRAWN"])
@pytest.mark.parametrize("extra", [MYSTERY, f"+ {MYSTERY}", f"\r{MYSTERY}"], ids=["plain", "plus", "cr"])
def test_unmapped_answer_never_retires_the_reviewers_objection(gate: Gate, verdict: str, extra: str) -> None:
    objection, other_pass = _claude(7, "FIX-NEEDED"), _signed("gemini-4", GEMINI, 8)
    assert not gate([_commit()], objection, other_pass)
    assert not gate([_commit()], objection, other_pass, _claude(9, verdict, extra))
    assert gate([_commit()], objection, other_pass, _claude(9, verdict))


def test_answer_under_an_unmapped_marker_model_never_retires_an_objection(gate: Gate) -> None:
    posts = [_claude(7, "FIX-NEEDED"), _signed("gemini-4", GEMINI, 8), _claude(9, model="mystery-9000")]
    assert not gate([_commit()], *posts)


def test_later_valid_review_by_the_objector_still_clears(gate: Gate) -> None:
    objection, unmapped = _claude(7, "FIX-NEEDED"), _claude(8, extra=MYSTERY)
    assert not gate([_commit()], objection, unmapped)
    assert gate([_commit()], objection, unmapped, _claude(9))
    assert gate([_commit()], objection, _claude(8), _claude(9, extra=MYSTERY))


def test_unmapped_pass_never_wins_selection(gate: Gate) -> None:
    assert not gate([_commit()], _claude(9, extra=MYSTERY))


def test_unnamed_withdrawal_by_the_shared_login_still_answers_its_own_objection() -> None:
    """The login filed in place of a missing model is not a declared, unmapped model."""
    bare = "Independent Exact-Head Acceptance Review\n\n{} @" + HEAD
    posts = [_post(bare.format("FIX-NEEDED"), GENERAL, 7), _post(bare.format("WITHDRAWN"), GENERAL, 8)]
    assert unresolved_veto_at_head(parse_issue_comments(posts[:1]), head_sha=HEAD)
    assert unresolved_veto_at_head(parse_issue_comments(posts), head_sha=HEAD) is None


# --- 2. Every list marker reads the same --------------------------------------------

LEADS = pytest.mark.parametrize(
    "lead",
    [
        "- ",
        "* ",
        "+ ",
        "1. ",
        "1) ",
        "123456789. ",
        "  + ",
        "- + ",
        "+ 2. ",
        "+ **",
        "- [ ] ",
        "+ [x] ",
        "1. [X] ",
        "## ",
    ],
)


@LEADS
@pytest.mark.parametrize("model", ["mystery-9000", "muse-ember-1.1"], ids=["unmapped", "author-family"])
def test_listed_review_model_is_refused(gate: Gate, lead: str, model: str) -> None:
    assert not gate([_commit()], _post(_body(extra=f"{lead}Model: {model}")))
    assert not gate([_commit()], _claude(8, extra=f"{lead}Reviewer model: {model}"))


@LEADS
def test_listed_model_of_the_reviewers_family_holds(gate: Gate, lead: str) -> None:
    assert not gate([_commit()], _post(_body(extra=f"{lead}Model: grok-4.7")))


@LEADS
def test_listed_commit_trailer_is_read(lead: str) -> None:
    assert "unmapped_author_family" in author_families_or_refusal([_commit(f"{lead}{MYSTERY}")])[1]
    for name in ("Model", "Agent-Id", "Co-Authored-By"):
        assert "xai" in author_families_or_refusal([_commit(f"{lead}{name}: grok-4.7")])[0]
    assert every_commit_family([_commit(f"{lead}Agent-Id: desk-001")]) == frozenset()


@pytest.mark.parametrize("lead", ["> ", "+ > ", "1. > ", "The + ", "v1. ", "a) "])
def test_quoted_or_prose_mention_is_still_not_a_declaration(lead: str) -> None:
    assert review_families(CLAUDE, f"{lead}{MYSTERY}") == {"anthropic"}


# --- 3. CRLF, CR and LF read the same for every publisher ---------------------------


@ENDINGS
@pytest.mark.parametrize("model", ["mystery-9000", "muse-ember-1.1"], ids=["unmapped", "author-family"])
@pytest.mark.parametrize("name", ["claude", "gemini", "general"])
def test_declared_model_is_read_at_every_line_ending(gate: Gate, name: str, model: str, ending: str) -> None:
    signed = {
        "claude": ("claude-opus-5-6", CLAUDE),
        "gemini": ("gemini-4", GEMINI),
        "general": ("grok-4.7-high", GENERAL),
    }
    assert gate([_commit()], _ended(_signed(*signed[name], 8), ending))
    assert not gate([_commit()], _ended(_signed(*signed[name], 8, extra=f"Model: {model}"), ending))


@ENDINGS
def test_markerless_approval_reads_its_model_line_at_every_line_ending(ending: str) -> None:
    post = _post(f"Verdict: PASS @{HEAD}\n", CLAUDE)
    assert _on_reviews([_commit()], _ended(post, ending))
    assert not _on_reviews([_commit()], _ended(post | {"body": f"{post['body']}{MYSTERY}\n"}, ending))


@ENDINGS
def test_quoted_line_never_hides_a_trusted_objection(ending: str) -> None:
    text = f"> quoted\n\nSTAFF_RESULT: review changes #7 @{HEAD}"
    objection = _ended(_post(text, GEMINI, 9), ending)
    assert not _on_comments([_commit()], _claude(8), objection)


@ENDINGS
def test_family_readers_accept_every_line_ending(ending: str) -> None:
    body = ending.join(["Reviewed.", "", MYSTERY])
    assert UNMAPPED_FAMILY in review_families(CLAUDE, body)
    assert declared_review_families("claude-opus-5-6", body) == frozenset()
    commit = _commit(MUSE) | {"commit": {"message": ending.join(["fix: x", "", MYSTERY])}}
    assert "unmapped_author_family" in author_families_or_refusal([commit])[1]
    lane = _commit(MUSE, CODEX) | {"commit": {"message": ending.join(["fix: x", "", "Agent-Id: desk-001"])}}
    assert every_commit_family([lane]) == frozenset()


# --- 4. A folded value ends at the next declaration or list item ---------------------


@pytest.mark.parametrize(
    "trailers",
    [
        "  - Model: muse\n  - Model: mystery-9000",
        "  - Model: mystery-9000\n  - Agent-Id: codex",
        "  Model: mystery-9000\n  Co-Authored-By: Claude <noreply@anthropic.com>",
        "- Model: mystery-9000\n  - Reviewer model: grok",
        "- Model: mystery-9000\n  reviewer_model: grok",
        "  - Model: mystery-9000\n  - tested with codex",
        "  1. Model: mystery-9000\n  2. tested with codex",
    ],
)
@ENDINGS
def test_indented_list_never_hides_an_unmapped_commit_model(gate: Gate, trailers: str, ending: str) -> None:
    commit = _commit(trailers.replace("\n", ending))
    assert "unmapped_author_family" in author_families_or_refusal([commit])[1]
    assert not gate([commit], _post(_body()))


@pytest.mark.parametrize(
    "trailers",
    ["Model: muse\n  -ember-1.1", "Model: claude\n  opus-5-6", "  - Model: muse\n  - Agent-Id: codex"],
)
def test_genuine_folded_identifier_still_resolves(trailers: str) -> None:
    assert not author_families_or_refusal([_commit(trailers)])[1]


# --- 5. Every spelling of the reviewer-model key is read -----------------------------

KEYS = pytest.mark.parametrize(
    "key",
    ["reviewer_model", "Reviewer-Model", "- reviewer_model", "**Reviewer_Model**", "ReviewerModel"],
)


@KEYS
@pytest.mark.parametrize("model", ["mystery-9000", "muse-ember-1.1"], ids=["unmapped", "author-family"])
def test_reviewer_model_key_variants_are_refused(gate: Gate, key: str, model: str) -> None:
    body = _body().replace("Reviewer model: grok-4.7-high", f"{key}: {model}")
    assert not gate([_commit()], _post(body))


@KEYS
def test_reviewer_model_key_variants_of_an_unrelated_family_hold(gate: Gate, key: str) -> None:
    body = _body().replace("Reviewer model: grok-4.7-high", f"{key}: grok-4.7-high")
    assert not gate([_commit()], _post(body))


@pytest.mark.parametrize(
    "trailers",
    [
        "Model: muse\n  - claude",
        "Model:\n  - muse\n  - claude",
        "Agent-Id: desk-001\n  - claude",
        "Co-Authored-By: Someone\n  - claude",
        "Model: muse\n  - Agent-Id: desk-001\n  claude",
    ],
)
def test_ending_a_value_early_never_drops_an_author_family(trailers: str) -> None:
    assert "anthropic" in author_families_or_refusal([_commit(trailers)])[0]


# --- 6. One declaration never hides another (review 6572943938) ---------------------


def _refusal(trailer: str) -> str:
    return author_families_or_refusal([_commit(trailer)])[1]


@pytest.mark.parametrize("ending", ["\r\n", "\n", "\r", "\u2028", "\v", "\x85"], ids=ascii)
@pytest.mark.parametrize("lead", ["  - ", "  ", "\t* ", "  + ", "  1. ", "- ", "", "  - **", "  `"])
@pytest.mark.parametrize(
    "lines",
    [
        ("Model: muse", MYSTERY),
        (MYSTERY, "Model: muse"),
        (MYSTERY, "Agent-Id: codex"),
        (MYSTERY, "agent_id: codex"),
        (MYSTERY, "Co-Authored-By: Codex <codex@example.com>"),
        (MYSTERY, "Reviewer-Model: codex"),
        (MYSTERY, "Reviewed-By: codex"),
        (MYSTERY, "codex checked it"),
        ("Model:", "Agent-Id: codex"),
        ("Model:", "> codex"),
    ],
    ids=lambda lines: "+".join(lines),
)
def test_no_later_line_vouches_for_an_unmapped_commit_model(lead: str, lines: tuple[str, str], ending: str) -> None:
    assert "unmapped_author_family" in _refusal(ending.join(lead + line for line in lines))


@pytest.mark.parametrize("trailer", ["  - Model: muse\n  - " + MYSTERY, f"  - {MYSTERY}\n  - Agent-Id: codex"])
def test_indented_unmapped_commit_model_holds(gate: Gate, trailer: str) -> None:
    assert not gate([_commit("  - Model: muse\n  - Agent-Id: codex")], _post(_body()))
    assert not gate([_commit(trailer)], _post(_body()))


@pytest.mark.parametrize("trailer", ["Model:", "Model: ", "- **Model**:\n\n"])
def test_blank_commit_model_is_unmapped(trailer: str) -> None:
    assert "unmapped_author_family" in _refusal(trailer)


def test_later_line_never_vouches_for_an_unknown_lane() -> None:
    assert every_commit_family([_commit("  - Agent-Id: desk-001\n  - codex checked it")]) == frozenset()


@pytest.mark.parametrize(
    ("trailer", "family"),
    [
        ("Model: ollama/\n  deepseek-v4", "deepseek"),
        ("Model: agy/\n  grok-4.7", "xai"),
        ("Model:\n  - grok-4.7", "xai"),
        ("  - Model: muse\n    with grok-4.7", "xai"),
        ("Model: muse\vgrok-4.7", "xai"),
        ("Agent-Id:\n  grok-desk-001", "xai"),
    ],
)
def test_folded_value_still_names_its_family(trailer: str, family: str) -> None:
    families, refusal = author_families_or_refusal([_commit(trailer)])
    assert refusal == ""
    assert family in families


# --- 7. Every spelling of a key reads the same --------------------------------------

REVIEW_KEYS = [
    "Reviewer model:",
    "reviewer_model:",
    "Reviewer-Model:",
    "REVIEWER_MODEL :",
    "reviewerModel:",
    "Reviewer  model:",
    "Reviewer\u00a0model:",
    "**Reviewer model**:",
    "**Reviewer** **model:**",
    "**`reviewer_model`:**",
    "~~Reviewer model:~~",
    '"reviewer_model":',
    "'model':",
    "\u201cModel\u201d:",
    "(Model:",
    "<b>Reviewer model</b>:",
    "<Model:",
    "<!-- Model:",
    "Model\uff1a",
    "MODEL:",
]


@pytest.mark.parametrize("lead", ["", "- ", "* ", "+ ", "1) ", "  - [x] ", "\u2022 ", "\u2013 ", "\u200b", "\u00a0"])
@pytest.mark.parametrize("key", REVIEW_KEYS)
def test_every_review_key_spelling_is_a_declaration(gate: Gate, key: str, lead: str) -> None:
    def posts(model: str) -> list[Item]:
        line = f"{lead}{key} {model}"
        return [_post(_body().replace("Reviewer model: grok-4.7-high", line)), _claude(8, extra=line)]

    for post in (*posts("mystery-9000"), *posts("muse-ember-1.1")):
        assert not gate([_commit()], post)
    assert gate([_commit()], posts("claude-opus-5-6")[1])


@pytest.mark.parametrize("key", ["reviewer_model", "Reviewer-Model", "- reviewer_model"])
def test_unrelated_known_model_under_another_key_holds(gate: Gate, key: str) -> None:
    assert gate([_commit()], _post(_body()))
    assert not gate([_commit()], _post(_body().replace("Reviewer model", key)))


@pytest.mark.parametrize("separator", ["\v", "\f", "\x85", "\u2028", "\u2029"], ids=ascii)
def test_trusted_review_model_after_another_line_separator_is_read(gate: Gate, separator: str) -> None:
    assert not gate([_commit()], _claude(8, extra=f"Notes{separator}{MYSTERY}"))


@pytest.mark.parametrize("line", ["Model:", "reviewer_model:\n> grok", "Model:\nReviewer model: grok"])
def test_blank_review_model_is_unmapped(gate: Gate, line: str) -> None:
    assert not gate([_commit()], _post(_body(extra=line)))
    assert UNMAPPED_FAMILY in review_families(CLAUDE, line)


def test_review_identifier_cut_by_a_line_break_names_both_parts(gate: Gate) -> None:
    assert not gate([_commit()], _post(_body(extra="Model: cursor/\n  muse-ember-1.1")))


@pytest.mark.parametrize("key", ["model", "MODEL", "**Model**", '"Model"', "Model\uff1a "])
def test_commit_model_key_spellings_are_read(key: str) -> None:
    assert "unmapped_author_family" in _refusal(f"{key}: mystery-9000")


@pytest.mark.parametrize("key", ["agent_id", "Agent Id", "AgentId", "**Agent-Id**", "co_authored_by", "Coauthored-By"])
def test_commit_identity_key_spellings_are_read(key: str) -> None:
    assert "xai" in author_families_or_refusal([_commit(f"{key}: grok-desk")])[0]


@pytest.mark.parametrize("line", ["Data model: x", "Models: x", "Model x", "The Model: x", "Reviewer-Model: grok"])
def test_other_commit_keys_declare_no_author(line: str) -> None:
    assert author_families_or_refusal([_commit(f"{line}\n{MUSE}")]) == ({"meta", "openai", UNMAPPED_FAMILY}, "")


def test_declaration_scan_is_linear_in_hostile_text() -> None:
    start = time.perf_counter()
    for text in ("Model:\n" * 20000, "<a " * 40000, "- " * 40000, "Reviewer" + " " * 80000, "Model: x/\n " * 20000):
        review_families(CLAUDE, text)
    assert time.perf_counter() - start < 5


# --- 8. A heading model the marker parser cannot read is still declared -------------


def _headed(names: str) -> Item:
    marker = f"{MARKER[: MARKER.index('(')]}({names})"
    return _post(_body(marker).replace("Reviewer model: grok-4.7-high", ""), CLAUDE)


@pytest.mark.parametrize("model", ["`mystery 9000`", "mystery 9000", "`muse-ember` high", "b/mystery", "a / muse"])
def test_unreadable_heading_model_never_falls_back_to_the_login(gate: Gate, model: str) -> None:
    assert not gate([_commit()], _headed(f"claude / {model}"))


@pytest.mark.parametrize("names", ["seat / claude opus 5.6", "seat / `claude-opus-5-6` high", "seat"])
def test_heading_of_the_logins_own_family_still_counts(gate: Gate, names: str) -> None:
    assert gate([_commit()], _headed(names))
