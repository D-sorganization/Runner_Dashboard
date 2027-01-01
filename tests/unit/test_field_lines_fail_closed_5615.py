"""No declaration or objection a reader can see is dropped by the arm gate (#5615).

Review 6573368320 of PR 5616 found a co-author vouching for an unknown lane inside one
folded block. These cases cover that and its siblings on both surfaces the guard reads:
prose or markup beside a declared model, and objections written in an unusual list form.
"""

from __future__ import annotations

import time

import pytest
from coordination.merge_shepherd_exact_head import _field_form_veto_sha

from shared_scripts.independent_exact_head_review import parse_github_reviews, parse_issue_comments
from shared_scripts.model_families import author_families_or_refusal, every_commit_family, review_families
from tests.unit.test_general_bot_exact_head_pass_5615 import (
    CLAUDE,
    CODEX,
    GENERAL,
    HEAD,
    MARKER,
    MUSE,
    OLD,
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

GEMINI = "d-sorggeminiagent[bot]"
CO_AUTHOR = "Co-Authored-By: Claude <noreply@anthropic.com>"


@pytest.fixture(params=[_on_comments, _on_reviews], ids=["comments", "reviews"])
def gate(request: pytest.FixtureRequest) -> Gate:
    """Return True when the guard records an exact-head PASS."""
    return request.param  # type: ignore[no-any-return]


def _claude(extra: str = "", hour: int = 8) -> Item:
    body = _body(MARKER.replace("grok-4.7-high", "claude-opus-5-6"), extra=extra)
    return _post(body.replace("model: grok-4.7-high", "model: claude-opus-5-6"), CLAUDE, hour)


# --- 1. Each Agent-Id is checked on its own -----------------------------------------


@pytest.mark.parametrize("ending", ["\r\n", "\n", "\r"], ids=["crlf", "lf", "cr"])
@pytest.mark.parametrize(
    "lines",
    [
        ("  - Agent-Id: desk-001", f"  - {CO_AUTHOR}"),
        (f"  - {CO_AUTHOR}", "  - Agent-Id: desk-001"),
        ("  - Agent-Id: desk-001", "  - Agent-Id: codex"),
        ("  - Agent-Id: codex", "  - Agent-Id: desk-001"),
        ("  Agent-Id: desk-001", "  codex checked it"),
        ("Agent-Id: desk-001", "  - tested with codex"),
        ("Agent-Id:", CO_AUTHOR),
        ("Agent-Id: desk-001 " + CO_AUTHOR,),
    ],
    ids=lambda lines: "+".join(lines),
)
def test_nothing_else_names_the_family_of_an_unknown_lane(gate: Gate, lines: tuple[str, ...], ending: str) -> None:
    commit = _commit(ending.join(lines))
    assert every_commit_family([commit]) == frozenset()
    assert not gate([commit], _post(_body()))
    explicit = _commit(ending.join([*lines, "  - Model: muse"]))
    assert not gate([explicit], _post(_body()))  # A listed ``Model:`` is not the strict form.
    assert every_commit_family([explicit])


def test_unknown_lane_never_drops_the_co_author_family() -> None:
    families, refusal = author_families_or_refusal([_commit(f"  - Agent-Id: desk-001\n  - {CO_AUTHOR}")])
    assert refusal == ""
    assert "anthropic" in families


# --- 2. Nothing beside a declared model vouches for it ------------------------------

HIDDEN_COMMIT_MODELS = [
    "Model:\n\ncodex checked it",
    "Model:\n  - codex checked it",
    "Model: mystery-9000 -\n  codex",
    "Model: mystery-\n  codex checked it",
    "Model: -\n  codex",
    "Model: codex, Model: mystery-9000",
    "Agent-Id: codex; Model: mystery-9000",
    "Reviewed; Model: mystery-9000",
    "Model: mystery-9000 <!-- codex -->",
    "Model: [mystery-9000](https://example.com/codex)",
    "Mo\u200bdel: mystery-9000",
    "\uff2d\uff4f\uff44\uff45\uff4c: mystery-9000",
    "Mod**el**: mystery-9000",
    "&#77;odel: mystery-9000",
    "<!-- x --> Model: mystery-9000",
    "<strong>Mod</strong>el: mystery-9000",
    "\u2022 Model (author): mystery-9000",
]


@pytest.mark.parametrize("trailer", HIDDEN_COMMIT_MODELS)
def test_unmapped_commit_model_is_never_vouched_for(gate: Gate, trailer: str) -> None:
    commit = _commit(trailer)
    assert "unmapped_author_family" in author_families_or_refusal([commit])[1]
    assert not gate([commit], _post(_body()))


@pytest.mark.parametrize(
    "extra",
    [
        "Model: claude, Model: mystery-9000",
        "Verdict note | Model: mystery-9000",
        "Reviewer model: claude\n  muse-ember-1.1",
        "Reviewer model: cursor/\nmuse-ember-1.1",
        "Reviewer model: cursor/\n  muse-ember high",
        "Reviewer model: cursor/mu\u200bse",
        "Reviewer model: cursor/mu**se**",
        "Re**viewer** model: mystery-9000",
        "Reviewer's model: mystery-9000",
        "Reviewer model id: mystery-9000",
        "Reviewer model = mystery-9000",
        "Reviewer model \u2014 mystery-9000",
        "Reviewer model is mystery-9000",
        "| Reviewer model | mystery-9000 |",
        "Reviewer model&#58; mystery-9000",
        "Reviewer model (self-reported): mystery-9000",
        "\u2022 Reviewer model: mystery-9000",
        "\u2022 'reviewer_model': mystery-9000",
    ],
)
def test_review_model_in_any_markup_is_read(gate: Gate, extra: str) -> None:
    assert not gate([_commit()], _claude(extra))
    assert not gate([_commit()], _post(_body(extra=extra)))


@pytest.mark.parametrize("line", ["Data model: x", "Fix the parser; no model change", "Remodel: x", "-- model"])
def test_ordinary_commit_prose_is_not_a_declaration(line: str) -> None:
    assert author_families_or_refusal([_commit(f"{line}\n{MUSE}")])[1] == ""


# --- 2b. Only the identifier that opens a value names its family (review 6573719113) --

#: ``{}`` stands for the text that must not vouch for the model before it.
LATER_TEXT = [
    " | Lane: {}",
    " | Reviewer: {}",
    " | {}",
    "|{}",
    "; Lane: {}",
    ", Lane: {}",
    ",{}",
    " / Lane: {}",
    " / {}",
    "/{}",
    " - {}",
    "-{}",
    " \u2014 {}",
    "\u2013{}",
    " ({})",
    "({})",
    " [{}]",
    " {}",
    " via the {} lane",
    " Lane: {}",
    " Lane={}",
    ":{}",
    "@{}",
    "+{}",
    "_{}",
    ".{}",
    " \u00b7 {}",
    " -> {}",
    "\t{}",
    " <!-- x --> {}",
]


@pytest.mark.parametrize("model", ["mystery-9000", "`mystery-9000`", "Mystery 9000", "musette-9000", "| ", "?", '""'])
@pytest.mark.parametrize("later", LATER_TEXT)
def test_text_after_an_unknown_model_never_names_its_family(gate: Gate, model: str, later: str) -> None:
    commit = _commit(f"Model: {model}{later.format('codex')}")
    assert "unmapped_author_family" in author_families_or_refusal([commit])[1]
    assert not gate([commit], _post(_body()))
    for key in ("Model", "Reviewer model", "reviewer_model"):
        extra = f"{key}: {model}{later.format('cursor')}"
        assert not gate([_commit()], _post(_body(extra=extra)))
        assert not gate([_commit()], _claude(extra))


@pytest.mark.parametrize("later", [text for text in LATER_TEXT if text[0] in " |;,(\t"])
def test_known_model_beside_other_text_counts_for_a_provider_app_only(gate: Gate, later: str) -> None:
    beside = later.format("desk")
    if beside != " / desk":  # Read as the path ``model/desk``, whose last part is no known model.
        assert not gate([_commit(f"{MUSE}{beside}")], _post(_body(extra=f"Reviewer model: grok-4.7-high{beside}")))
        assert gate([_commit(f"{MUSE}{beside}")], _claude(f"Reviewer model: claude-opus-5-6{beside}"))


def test_known_models_beside_the_lanes_of_the_review_hold(gate: Gate) -> None:
    commit = _commit("Model: muse-ember-1.1 | Lane: codex")
    assert not gate([commit], _post(_body(extra="Reviewer model: grok-4.7-high | Lane: cursor")))


@pytest.mark.parametrize(
    ("name", "family"),
    [
        ("Claude Opus 5.6", "anthropic"),
        ("Claude Code (Opus 5.6)", "anthropic"),
        ("Anthropic Claude Opus 5.6", "anthropic"),
        ("Google Gemini 4 Pro", "google"),
        ("OpenAI GPT-6.3 Astra", "openai"),
        ("ChatGPT 6", "openai"),
        ("xAI Grok 4.7", "xai"),
        ("anthropic/claude-opus-5-5", "anthropic"),
        ("google/gemini-3-pro", "google"),
        ("ollama-cloud/deepseek-v4.1-flash", "deepseek"),
        ("alibaba-cloud/qwen3.8-flash", "qwen"),
        ("openrouter/anthropic/claude-opus-5-5", "anthropic"),
        ("qwen3-coder:480b-cloud", "qwen"),
        ("[gpt-6.3-astra](https://example.com)", "openai"),
        ('"gpt-6.3-astra"', "openai"),
        ("__gpt-6.3-astra__", "openai"),
        ("openai / o3", "openai"),
    ],
)
def test_usual_model_names_keep_their_family(name: str, family: str) -> None:
    assert review_families("", f"Reviewer model: {name}") == {family}
    families, refusal = author_families_or_refusal([_commit(f"Model: {name}")])
    assert refusal == ""
    assert family in families


@pytest.mark.parametrize(
    "name",
    ["cursor/mystery-9000", "cursor / mystery-9000", "ollama/mystery-9000", "ollama", "ollama codex", "Meta Llama 4"]
    + ["google/gemma-4", "Google codex", "anthropic", "mystery/codex", "codex/", "ollama (codex)", "mystery.gpt-5"],
)
def test_provider_or_path_never_vouches_for_an_unknown_model(gate: Gate, name: str) -> None:
    assert "unmapped_author_family" in author_families_or_refusal([_commit(f"Model: {name}")])[1]
    assert not gate([_commit()], _claude(f"Reviewer model: {name}"))


@pytest.mark.parametrize("later", LATER_TEXT)
def test_heading_model_is_read_from_its_first_identifier(gate: Gate, later: str) -> None:
    for name in (f"mystery-9000{later.format('grok')}", f"`mystery-9000{later.format('grok')}`"):
        marker = f"## Independent Exact-Head Acceptance Review (seat / {name})"
        assert not gate([_commit()], _post(_body(marker)))
        assert not gate([_commit()], _post(f"{marker}\n\nSTAFF_RESULT: review approve #7 @{HEAD}", CLAUDE))


@pytest.mark.parametrize(
    "later", [text for text in LATER_TEXT if text not in {"-{}", "_{}", ".{}", ":{}", "@{}", "+{}"}]
)
def test_text_after_an_unknown_lane_never_names_its_family(gate: Gate, later: str) -> None:
    commit = _commit(f"Agent-Id: desk-001{later.format('codex')}")
    assert every_commit_family([commit]) == frozenset()
    assert not gate([commit], _post(_body()))
    assert gate([_commit(f"Agent-Id: lm-codex-desk{later.format('x')}")], _post(_body()))


# --- 3. An unreadable heading model never falls back to the login -------------------


@pytest.mark.parametrize(
    "names",
    [
        "(claude / mystery 9000)",
        "(claude / `mystery-9000`",
        "[claude / mystery-9000]",
        "(claude (x) / mystery-9000)",
        "(claude, mystery-9000)",
        "(claude | mystery-9000)",
        "\n\n(claude / mystery 9000)",
        "- claude / mystery-9000",
        "(claude /\nmystery-9000)",
    ],
)
@pytest.mark.parametrize("verdict", ["{}\n\nPASS @{}", "{}\n\nSTAFF_RESULT: review approve #7 @{}"])
def test_unreadable_heading_is_unmapped(names: str, verdict: str) -> None:
    head = f"## Independent Exact-Head Acceptance Review {names}"
    assert not _on_comments([_commit()], _post(verdict.format(head, HEAD), CLAUDE))


@pytest.mark.parametrize("model", ["mystery-9000", "`mystery-9000`", "mystery 9000", "`muse-ember-1.1`"])
def test_heading_model_counts_beside_any_verdict_form(gate: Gate, model: str) -> None:
    head = f"## Independent Exact-Head Acceptance Review (seat / {model})"
    forms = [f"STAFF_RESULT: review approve #7 @{HEAD}", f"Verdict: PASS (APPROVED) @{HEAD}"]
    for form in forms:
        assert not gate([_commit()], _post(f"{head}\n\n{form}", CLAUDE))


# --- 4. Every way of writing an objection is read -----------------------------------

LISTS = [
    "- {}",
    "* {}",
    "+ {}",
    "1. {}",
    "2) {}",
    "  + {}",
    "- [x] {}",
    "\u2022 {}",
    "\u2013 {}",
    "**{}**",
    "{}",
    "## {}",
]
FIELDS = [
    ("Commit: {}", "Verdict: FIX-NEEDED"),
    ("**Commit:** `{}`", "**Verdict:** `FIX-NEEDED`"),
    ("**Commit**: {}", "**Verdict**: **BLOCKED**"),
    ("`Commit`: {}", "__Verdict__: FIX-NEEDED."),
    ("Verdict: FIX-NEEDED", "Commit: {}"),
]
OTHER_OBJECTIONS = [
    "+ Commit: {}\n+ Verdict: FIX-NEEDED (one blocker)",
    "Commit: {} (head)\nVerdict: fix needed",
    "Commit: {}\nVerdict: FIX\u2011NEEDED",
    "Commit: {}\nVerdict: \u274c FIX-NEEDED",
    "Commit: {}\nVerdict: CHANGES REQUESTED",
    "Commit: {}\nFinal verdict: BLOCKED",
    "Commit: {} | Verdict: FIX-NEEDED",
    "Commit: {}\n\n## Verdict\n\nFIX-NEEDED",
    "Commit: {}\nVerdict:\n  FIX-NEEDED",
    "Commit: {}\nVerdict: Fixes needed",
    "Commit: {}\nVerdict: Request changes",
    "My verdict is FIX-NEEDED @{}",
    "Pass 2 verdict: FIX-NEEDED @{}",
    "a. Verdict: FIX-NEEDED @{}",
    "Verdict is: BLOCKED @{}",
    "Commit: {}\n\nFIX-NEEDED: the null check is missing",
    "Result: FIX-NEEDED @{}",
    "CHANGES REQUESTED @{}",
    "<!-- x -->Verdict: FIX-NEEDED @{}",
    "STAFF_RESULT : review changes #7 @{}",
    "STAFF_RESULT: review changes #7\n\nReviewed {}.",
    "Commit: {}\nVerdict \u2014 FIX-NEEDED",
    "Head SHA: {}\nVerdict: FIX-NEEDED",
    "Commit: unknown\nVerdict: FIX-NEEDED\n\nReviewed {}.",
    "+ Verdict: **FIX-NEEDED** @{}",
    "**FIX-NEEDED** @`{}`",
    "1. FIX-NEEDED at {}",
    "**STAFF_RESULT:** review changes #7 @{}",
    "- ```\nVerdict: FIX-NEEDED @{}\n```",
    "    ```\nVerdict: FIX-NEEDED @{}\n    ```",
    "<!--\n```\n-->\nVerdict: FIX-NEEDED @{}\n```",
    "Use ``` here.\nVerdict: FIX-NEEDED @{}\nAnd ``` there.",
]


def _held(objection: str, login: str) -> bool:
    """True when ``objection`` holds a Claude PASS on both surfaces."""
    comments = [_post(objection, login, 7), _claude()]
    review = _post(objection, login, 7, "COMMENTED")
    on_comments = _verdict([_commit(sha=OLD), _commit()], comments, []).pass_head_sha
    on_reviews = _verdict([_commit(sha=OLD), _commit()], [_claude()], [review]).pass_head_sha
    return not on_comments and not on_reviews


@pytest.mark.parametrize("login", [GEMINI, GENERAL])
@pytest.mark.parametrize("item", LISTS)
@pytest.mark.parametrize("fields", FIELDS, ids=lambda fields: "+".join(fields))
def test_field_objection_in_any_list_holds(item: str, fields: tuple[str, str], login: str) -> None:
    text = "\n".join(item.format(field) for field in fields)
    assert _held(text.format(HEAD), login)
    assert _held(f"## Independent Exact-Head Acceptance Review\n\n{text.format(HEAD)}", login)


@pytest.mark.parametrize("login", [GEMINI, GENERAL])
@pytest.mark.parametrize("text", OTHER_OBJECTIONS)
def test_objection_in_any_wording_holds(text: str, login: str) -> None:
    assert _held(text.format(HEAD), login)
    assert not _on_comments([_commit()], _post(text.format(HEAD), "dieterolson", 7), _post(_body()))


@pytest.mark.parametrize("item", LISTS)
def test_objection_at_an_older_head_does_not_hold(item: str) -> None:
    text = "\n".join(item.format(line) for line in (f"Commit: {OLD}", "Verdict: FIX-NEEDED"))
    comments = [_post(text, GEMINI, 7), _claude(), _post(_body())]
    assert _verdict([_commit(sha=OLD), _commit()], comments, []).pass_head_sha


@pytest.mark.parametrize("text", ["Verdict: FIX-NEEDED", "+ Verdict: BLOCKED", "Commit: ?\n**Verdict:** FIX-NEEDED"])
def test_objection_that_names_no_commit_holds_the_head(text: str) -> None:
    for login in (GEMINI, GENERAL):
        assert _held(text, login)


def test_reviewer_still_clears_an_unusual_objection() -> None:
    objection = _post(f"+ Commit: {HEAD}\n+ Verdict: FIX-NEEDED", CLAUDE, 7)
    assert not _on_comments([_commit()], objection)
    assert _on_comments([_commit()], objection, _claude())


@pytest.mark.parametrize("lead", ["", "+ ", "1. ", "\u2022 "])
def test_pass_beside_its_own_objection_at_the_head_does_not_count(gate: Gate, lead: str) -> None:
    assert not gate([_commit()], _claude(f"\n{lead}Verdict: FIX-NEEDED @{HEAD}\n"))
    assert gate([_commit()], _claude(f"\n{lead}Verdict: FIX-NEEDED @{OLD}\n"))


@pytest.mark.parametrize(
    "text", ["PASS @{old}\n\nVerdict: FIX-NEEDED @{head}", "STAFF_RESULT: review changes #7 @{head}"]
)
def test_formal_review_objection_is_read_in_every_form(text: str) -> None:
    body = f"{MARKER}\n\n{text}" if text.startswith("PASS") else text
    review = _post(body.format(old=OLD, head=HEAD), GEMINI, 7, "COMMENTED")
    assert not _verdict([_commit(sha=OLD), _commit()], [_claude()], [review]).pass_head_sha


def test_formal_objection_without_a_commit_id_holds_a_trusted_pass() -> None:
    objection = _post("Needs work.", GEMINI, 7, "CHANGES_REQUESTED") | {"commit_id": None}
    assert not _verdict([_commit()], [_claude()], [objection]).pass_head_sha


@pytest.mark.parametrize(
    "text",
    [
        f"> Commit: {HEAD}\n> Verdict: FIX-NEEDED",
        f"```\nCommit: {HEAD}\nVerdict: FIX-NEEDED\n```",
        f"The FIX-NEEDED finding on {HEAD} is answered.",
        "FIX-NEEDED items are answered.",
        f"**Changes requested at `{HEAD}`:** both blockers are addressed.",
        f"Commit: {HEAD}\nVerdict: PASS (the FIX-NEEDED items are fixed)",
        "## Blocked\n\nNothing.",
    ],
    ids=["quoted", "fenced", "prose", "opening-prose", "narrative", "pass-first", "section"],
)
def test_text_that_is_not_an_objection_does_not_hold(text: str) -> None:
    assert _on_comments([_commit()], _post(text, GEMINI, 7), _claude())


def test_caller_that_names_only_the_head_reads_an_unbound_objection() -> None:
    """Review-arm passes no evidence, so it names the head it would arm."""
    text = "+ Verdict: FIX-NEEDED"
    comments = parse_issue_comments([_post(text, GEMINI)], head_sha=HEAD)
    unbound = _post("Needs work.", GEMINI, state="CHANGES_REQUESTED") | {"commit_id": ""}
    for rows in (comments, parse_github_reviews([unbound], head_sha=HEAD)):
        assert [(row.verdict, row.head_sha) for row in rows] == [("FIX-NEEDED", HEAD)]


def test_untrusted_login_files_no_verdict_row() -> None:
    text = f"+ Commit: {HEAD}\n+ Verdict: FIX-NEEDED"
    assert parse_issue_comments([_post(text, "someone")]) == []
    assert parse_github_reviews([_post(text, "someone", state="COMMENTED")]) == []


@pytest.mark.parametrize("item", LISTS)
@pytest.mark.parametrize("fields", FIELDS[:3] + FIELDS[4:], ids=lambda fields: "+".join(fields))
def test_shepherd_mirror_reads_the_same_lists(item: str, fields: tuple[str, str]) -> None:
    assert _field_form_veto_sha("\n".join(item.format(field) for field in fields).format(HEAD)) == HEAD


# --- 5. Hostile text costs linear time ----------------------------------------------


@pytest.mark.parametrize(
    "text",
    ["| " * 40000, "; model" * 15000, "Model: x " * 10000, "--><!--" * 12000, "(" * 80000, ":a" * 40000]
    + ["Verdict:\n" * 10000, f"Commit: {HEAD}\n" * 2000, "Verdict: FIX-NEEDED\n" * 5000, "[x](" * 20000]
    + ["Verdict: FIX-NEEDED\nx\n" * 3000, "Verdict: FIX-NEEDED " + "@" * 60000, "Reviewer model" + " -" * 30000]
    + ["&lt;" * 16000, "<!--" * 16000, "FIX " * 16000, "```\n" * 16000, "a.b. " * 13000, "co " * 20000],
    ids=lambda text: ascii(text[:12]),
)
def test_readers_are_linear_in_hostile_text(text: str) -> None:
    start = time.perf_counter()
    review_families(CLAUDE, text)
    review_families(CLAUDE, f"Model: {text}")
    author_families_or_refusal([_commit(text)])
    parse_issue_comments([_post(text, CODEX)])
    assert time.perf_counter() - start < 5
