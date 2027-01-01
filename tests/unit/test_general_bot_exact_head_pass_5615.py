"""When a PASS from the shared ``d-sorggeneralagent[bot]`` login counts (#5615).

Ported from Repository_Management ``tests/test_general_bot_exact_head_pass_3436.py``.
Every rule runs through ``automerge_guard.evaluate_hold`` on both surfaces the guard
reads: issue comments and pull-request reviews. Payloads are REST shapes; the marker
line copies the UpstreamDrift 18056 review.
"""

from __future__ import annotations

import json
import subprocess
import textwrap
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from scripts import automerge_guard
from shared_scripts.independent_exact_head_review import (
    TRUSTED_INDEPENDENT_REVIEWER_LOGINS,
    VETO_ONLY_PUBLISHER_LOGINS,
    parse_github_reviews,
    parse_issue_comments,
)

pytestmark = pytest.mark.unit

HEAD = "96fcbb47" * 5
OLD = "88e30373" * 5
GENERAL = "d-sorggeneralagent[bot]"
CODEX = "d-sorgcodexagent[bot]"
CLAUDE = "d-sorgclaudeagent[bot]"
MARKER = "## Independent Exact-Head Acceptance Review (cursor / `grok-4.7-high`)"
MUSE = "Model: muse/muse-ember-1.1"
#: A strict trailer (configured id), with the ``muse`` family added by a co-author.
STRICT = "Co-Authored-By: Muse <muse@example.com>\nModel: subq-snap-1.3"

Item = dict[str, Any]
Gate = Callable[..., bool]


def _commit(trailer: str = STRICT, login: str = CODEX, sha: str = HEAD) -> Item:
    return {
        "sha": sha,
        "author": {"login": login},
        "committer": {"login": login},
        "commit": {
            "message": f"fix: x\n\n{trailer}",
            "author": {"name": login},
            "committer": {"name": login, "date": "2026-12-30T06:00:00Z"},
            "tree": {"sha": "b47327b9" * 5},
        },
        "parents": [],
    }


def _body(marker: str = MARKER, verdict: str = f"PASS @{HEAD}", extra: str = "") -> str:
    return f"{marker}\r\n\r\nVerdict: {verdict}\r\nReviewer model: grok-4.7-high\r\n{extra}"


def _post(body: str, login: str = GENERAL, hour: int = 8, state: str = "") -> Item:
    stamp = f"2026-12-30T{hour:02d}:00:00Z"
    item: Item = {"user": {"login": login}, "body": body, "created_at": stamp}
    if state:
        item |= {"state": state, "submitted_at": stamp, "commit_id": HEAD}
    return item


def _verdict(
    commits: Any, comments: list[Item], reviews: Any, *, author: str = CODEX, label: str = "agent:codex"
) -> automerge_guard.HoldVerdict:
    def gh(cmd: Any) -> subprocess.CompletedProcess[str]:
        joined = " ".join(cmd)
        payload: Any = {"head": {"sha": HEAD}, "user": {"login": author}, "labels": [{"name": label}]}
        if any(part in joined for part in ("/timeline", "/files", "/check-suites")):
            return subprocess.CompletedProcess(list(cmd), 0, "", "")
        if "/reviews" in joined:
            if reviews == "unreadable":
                return subprocess.CompletedProcess(list(cmd), 1, "", "HTTP 502")
            payload = reviews
        elif "/comments" in joined:
            payload = comments
        elif "/commits" in joined:
            payload = commits
        return subprocess.CompletedProcess(list(cmd), 0, json.dumps(payload), "")

    return automerge_guard.evaluate_hold("o/r", 7, runner=gh)


def _on_comments(commits: Any, *posts: Item, author: str = CODEX) -> bool:
    return bool(_verdict(commits, list(posts), [], author=author).pass_head_sha)


def _on_reviews(commits: Any, *posts: Item, author: str = CODEX) -> bool:
    reviews = [
        {"state": "COMMENTED", "commit_id": HEAD, **post, "submitted_at": post["created_at"]}
        if "FIX-NEEDED" in post["body"]
        else {"state": "APPROVED", "commit_id": HEAD, **post, "submitted_at": post["created_at"]}
        for post in posts
    ]
    return bool(_verdict(commits, [], reviews, author=author).pass_head_sha)


@pytest.fixture(params=[_on_comments, _on_reviews], ids=["comments", "reviews"])
def gate(request: pytest.FixtureRequest) -> Gate:
    """Return True when the guard records an exact-head PASS."""
    return request.param  # type: ignore[no-any-return]


def test_marked_pass_from_an_unrelated_family_counts(gate: Gate) -> None:
    commits = [_commit("Model: antigravity/gemini-helium-high", sha=OLD), _commit(login=CLAUDE)]
    assert gate(commits, _post(_body()))
    assert not gate([_commit("Model: agy/gemini-4", sha=OLD), *commits], _post(_body()))


@pytest.mark.parametrize("model", ["qwen3-coder", "ollama/deepseek-v4"])
def test_other_shared_login_models_count(gate: Gate, model: str) -> None:
    assert gate([_commit()], _post(_body(MARKER.replace("grok-4.7-high", model))))


@pytest.mark.parametrize(
    "marker",
    [
        "Model: cursor/grok-4.7-high",
        MARKER.replace("grok-4.7-high", "mystery-9000"),
        MARKER.replace("`", ""),
        "## Independent Exact-Head Acceptance Review\nModel: grok-4.7-high",
        f"> {MARKER}",
        f"```\n{MARKER}\n```",
        f"I have not posted an {MARKER[3:]}",
    ],
    ids=["none", "unknown", "no-code", "model-line", "quoted", "fenced", "prose"],
)
def test_missing_or_unknown_marker_is_ignored(gate: Gate, marker: str) -> None:
    assert not gate([_commit()], _post(_body(marker)))


@pytest.mark.parametrize(
    "commits",
    [
        [_commit("Model: cursor/grok-4.7", sha=OLD), _commit()],
        [_commit("Model: agy/grok-4.7")],
        [_commit("", login="grok-lane[bot]", sha=OLD), _commit()],
    ],
    ids=["earlier-commit", "second-name", "identity"],
)
def test_reviewer_family_that_wrote_any_commit_is_refused(gate: Gate, commits: list[Item]) -> None:
    assert not gate(commits, _post(_body()))


@pytest.mark.parametrize(
    ("trailer", "line"),
    [
        (STRICT, "Model: muse-ember-1.1"),
        (STRICT, "Model: mystery-9000"),
        ("Co-Authored-By: Claude Opus 5.6 <noreply@anthropic.com>", "Model: opus"),
    ],
    ids=["author-family", "unknown", "claude-co-author"],
)
def test_every_model_line_in_the_body_counts(gate: Gate, trailer: str, line: str) -> None:
    assert gate([_commit(trailer)], _post(_body()))
    assert not gate([_commit(trailer)], _post(_body(extra=line)))


def test_commit_without_trailer_counts_by_its_identity(gate: Gate) -> None:
    assert gate([_commit("")], _post(_body()))


@pytest.mark.parametrize("login", [GENERAL, "dieterolson"])
def test_commit_of_unknown_family_refuses_only_the_general_bot(gate: Gate, login: str) -> None:
    commits = [_commit("", login=login, sha=OLD), _commit()]
    assert not gate(commits, _post(_body()))
    body = _body(MARKER.replace("grok-4.7-high", "claude-opus-5-6")).replace("model: grok-4.7-high", "model: opus")
    assert gate(commits, _post(body, CLAUDE))


@pytest.mark.parametrize(
    "commits",
    [None, [], [_commit(), {"sha": OLD}], [_commit()] * 250],
    ids=["none", "empty", "unreadable", "truncated"],
)
def test_unreadable_or_truncated_commits_refuse(gate: Gate, commits: Any) -> None:
    assert not gate(commits, _post(_body()))


@pytest.mark.parametrize("sha", [OLD, HEAD[:12]], ids=["other", "short"])
def test_only_the_full_head_sha_counts(gate: Gate, sha: str) -> None:
    assert not gate([_commit()], _post(_body(verdict=f"PASS @{sha}")))


def test_general_bot_cannot_pass_its_own_pull(gate: Gate) -> None:
    assert not gate([_commit()], _post(_body()), author=GENERAL)
    assert not gate([_commit()], _post(_body()), author="")


@pytest.mark.parametrize("objector", [GENERAL, CODEX, "dieterolson"])
@pytest.mark.parametrize("hour", [7, 9], ids=["before", "after"])
def test_general_bot_pass_never_clears_an_objection(gate: Gate, objector: str, hour: int) -> None:
    objection = _post(_body(verdict=f"`FIX-NEEDED @{HEAD}`"), objector, hour)
    assert not gate([_commit()], objection, _post(_body()))


def test_objection_at_an_older_head_does_not_hold(gate: Gate) -> None:
    objection = _post(_body(verdict=f"FIX-NEEDED @{OLD}"), CODEX, 7)
    assert gate([_commit(sha=OLD), _commit()], objection, _post(_body()))


@pytest.mark.parametrize("login", ["dieterolson", "someone[bot]", GENERAL + "x", ""])
def test_other_untrusted_logins_stay_ignored(gate: Gate, login: str) -> None:
    assert not gate([_commit()], _post(_body(), login))


# --- Objection forms only this repository reads -------------------------------------


@pytest.mark.parametrize(
    "objection",
    [
        _post("Needs work.", "dieterolson", 7, "CHANGES_REQUESTED"),
        _post(f"BLOCKED @{HEAD}", CODEX, 7, "COMMENTED"),
        _post(f"- Commit: {HEAD}\n- Verdict: FIX-NEEDED", CODEX, 7, "COMMENTED"),
        _post(f"STAFF_RESULT: review changes #7 @{HEAD}", CODEX, 7, "COMMENTED"),
    ],
    ids=["changes-requested", "blocked", "field-form", "staff-result"],
)
def test_every_objection_form_at_the_head_blocks(objection: Item) -> None:
    """The author lane's own objection blocks too, though the veto rule skips that family."""
    assert not _verdict([_commit()], [_post(_body())], [objection]).pass_head_sha


def test_unreadable_reviews_refuse() -> None:
    assert _verdict([_commit()], [_post(_body())], "unreadable").held


def test_dismissed_or_other_commit_review_does_not_count() -> None:
    assert _verdict([_commit()], [], [_post(_body(), state="APPROVED")]).pass_head_sha
    assert not _verdict([_commit()], [], [_post(_body(), state="DISMISSED")]).pass_head_sha
    moved = _post(_body(), state="APPROVED") | {"commit_id": OLD}
    assert not _verdict([_commit()], [], [moved]).pass_head_sha


def test_caller_without_evidence_ignores_the_general_bot() -> None:
    assert parse_issue_comments([_post(_body())], author_login=CODEX) == []
    assert parse_github_reviews([_post(_body(), state="APPROVED")], author_login=CODEX) == []
    assert GENERAL not in TRUSTED_INDEPENDENT_REVIEWER_LOGINS
    assert GENERAL in VETO_ONLY_PUBLISHER_LOGINS


def test_general_bot_pass_never_clears_a_review_abort() -> None:
    aborted = _post(_body(verdict=f"REVIEW-ABORTED @{HEAD}"), "d-sorg-runner-dashboard[bot]", 7)
    assert not _verdict([_commit()], [aborted, _post(_body())], []).pass_head_sha


@pytest.mark.parametrize(
    ("passer", "actor", "answers"),
    [(GENERAL, CLAUDE, False), (GENERAL, GENERAL, False), (GENERAL, "", False), (CLAUDE, CLAUDE, True)],
    ids=["other", "same-login", "unnamed", "trusted-control"],
)
def test_general_bot_pass_never_answers_a_manual_dequeue(
    monkeypatch: pytest.MonkeyPatch, passer: str, actor: str, answers: bool
) -> None:
    """The login is shared, so it cannot prove the reviewer who dequeued changed their mind."""
    seen: list[str] = []

    def evaluate(*_rows: Any, superseding_pass_at: str, **_kw: Any) -> tuple[bool, str]:
        seen.append(superseding_pass_at)
        return True, "manual_dequeue_without_authorization"

    now = datetime.now(UTC)
    dequeued, passed = ((now - timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M:%SZ") for h in (2, 1))
    event = f"{dequeued}\tremoved_from_merge_queue\tmanual\t{actor}"
    monkeypatch.setattr(automerge_guard, "_requeue_evidence_evaluator", lambda: evaluate)
    monkeypatch.setattr(automerge_guard, "_gh_lines", lambda *_a: [event])
    monkeypatch.setattr(automerge_guard, "_head_arrival", lambda *_a: "2026-12-30T06:00:00Z")
    monkeypatch.setattr(automerge_guard, "_issue_comments", lambda *_a: [])
    monkeypatch.setattr(automerge_guard, "ledger_refusal_reason", lambda *_a: "")
    reason = automerge_guard.requeue_suppression_reason(
        "o/r", 7, head_sha=HEAD, superseding_pass_at=passed, pass_author_login=passer
    )
    assert reason == "manual_dequeue_without_authorization"
    assert seen == [passed if answers else ""]


# --- Text a reader does not see as a live PASS (reviews 6571050547, 6571086499) -----


@pytest.mark.parametrize(
    "body",
    [
        textwrap.indent(_body(), "    "),
        textwrap.indent(_body(), "\t"),
        _body(verdict=f"NOT PASS @{HEAD}"),
        _body(verdict=f"PASS @{HEAD} is withheld"),
        _body().replace("Verdict: ", "Verdict: NOT\r\n"),
        _body(verdict=f"PASS @{HEAD}0"),
        _body(MARKER.replace("cursor", "")),
        _body(MARKER.replace("cursor ", "")),
        _body(MARKER.replace("cursor", "\u00a0")),
        _body().replace("Verdict:", "> example\r\nVerdict:"),
        _body().replace("Verdict:", "- > example\r\nstill quoted\r\nVerdict:"),
        "> example\r\n" + _body(),
        "<pre>\n</pre><pre>\n" + _body() + "</pre>",
        "<pre></pre><pre>\n" + _body() + "</pre>",
        "<pre>\n<pre>\n</pre>\n" + _body() + "</pre>",
        "<!--\n--> <pre>\n" + _body() + "</pre>",
        "<blockquote>\n" + _body() + "</blockquote>",
        "<!--\n" + _body() + "-->",
    ],
    ids=[
        "indented",
        "tab-indented",
        "negated",
        "trailing-words",
        "soft-wrapped-negation",
        "41-hex",
        "blank-lane",
        "no-lane",
        "nbsp-lane",
        "quote-continuation",
        "list-quote-continuation",
        "marker-in-quote-continuation",
        "pre-reopened-on-closing-line",
        "pre-reopened-on-opening-line",
        "pre-nested",
        "pre-after-comment",
        "html-blockquote",
        "html-comment",
    ],
)
def test_text_that_is_not_a_live_pass_is_refused(gate: Gate, body: str) -> None:
    assert not gate([_commit()], _post(body))


@pytest.mark.parametrize(
    "body",
    [
        "> example\r\nstill quoted\r\n\r\n" + _body(),
        "<pre>\nexample\n</pre>\n\n" + _body(),
        "Run `<pre>` first.\n\n" + _body(),
        _body(verdict=f"**PASS @{HEAD}**"),
        _body().replace("Verdict: ", ""),
    ],
    ids=["quote-then-blank", "closed-pre", "code-span-tag", "bold", "unlabelled"],
)
def test_live_pass_beside_hidden_text_still_counts(gate: Gate, body: str) -> None:
    assert gate([_commit()], _post(body))
