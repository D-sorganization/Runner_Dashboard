"""Every commit's trailer families count as authors in the arm gate (#5615).

Ported from Repository_Management ``tests/test_pass_comment_trailer_families.py`` and
``tests/test_safe_arm_pr_trailer_families.py``.
"""

from __future__ import annotations

import json
import subprocess
from typing import Any

import pytest

from scripts import automerge_guard
from shared_scripts.model_families import (
    UNMAPPED_FAMILY,
    author_families_or_refusal,
    commit_messages,
    families_in,
    review_families,
)

pytestmark = pytest.mark.unit

HEAD = "b532741c" * 5
FIRST = "a10823aa00000000000000000000000000000002"
CODEX, CLAUDE, GEMINI = (f"d-sorg{name}agent[bot]" for name in ("codex", "claude", "gemini"))
AGY = "feat: x\n\nModel: agy/gemini-3.1-pro\n"
NO_VERDICT = "no independent exact-head verdict"


def _row(message: Any, sha: str = HEAD, login: str = CODEX) -> dict[str, Any]:
    return {"sha": sha, "author": {"login": login}, "commit": {"message": message}, "parents": []}


def _comment(login: str, model: str, verdict: str = "PASS", stamp: str = "08", extra: str = "") -> dict[str, Any]:
    return {
        "body": f"Independent Exact-Head Acceptance Review (`seat` / `{model}`)\n\n{verdict} @{HEAD}\n{extra}",
        "created_at": f"2026-12-30T{stamp}:00:00Z",
        "user": {"login": login},
    }


def _guard(commits: Any, *comments: dict[str, Any]) -> str:
    """The hold text, or ``""`` when the guard lets the pull through."""

    def gh(cmd: Any) -> subprocess.CompletedProcess[str]:
        joined = " ".join(cmd)
        if any(part in joined for part in ("/timeline", "/files", "/check-suites")):
            out = ""
        elif "/reviews" in joined:
            out = "[]"
        elif "/comments" in joined:
            out = json.dumps(comments)
        elif "/commits" in joined:
            assert "--paginate" in cmd
            out = json.dumps(commits)
        else:
            out = json.dumps({"head": {"sha": HEAD}, "user": {"login": CODEX}})
        return subprocess.CompletedProcess(list(cmd), 0, out, "")

    verdict = automerge_guard.evaluate_hold("o/r", 7, runner=gh)
    return verdict.describe() if verdict.held else ""


@pytest.mark.parametrize(
    "passed",
    [_comment(GEMINI, "gemini-3.1-pro"), _comment(CLAUDE, "gemini-2.5-pro")],
    ids=["gemini-login", "gemini-model"],
)
def test_same_family_pass_refused(passed: dict[str, Any]) -> None:
    # The older commit carries agy; the newest one names another model.
    assert NO_VERDICT in _guard([_row(AGY, FIRST), _row("fix: y\n\nModel: gpt-6\n")], passed)


def test_third_family_pass_accepted() -> None:
    assert _guard([_row(AGY)], _comment(CLAUDE, "claude-opus-5")) == ""


@pytest.mark.parametrize(
    "message",
    ["f\n\nModel: agy/claude-opus-5-6\n", "f\n\nModel: gemini-3\n\nCo-Authored-By: Claude <noreply@anthropic.com>\n"],
    ids=["two-names", "co-author"],
)
def test_every_named_family_is_an_author(message: str) -> None:
    assert NO_VERDICT in _guard([_row(message)], _comment(CLAUDE, "claude-opus-5"))


def test_unmapped_commit_trailer_refuses() -> None:
    commits = [_row(AGY, FIRST), _row("f\n\nModel: mystery-9000\n")]
    reason = _guard(commits, _comment(CLAUDE, "claude-opus-5"))
    assert "unmapped_author_family" in reason
    assert "mystery-9000" in reason


@pytest.mark.parametrize("commits", [[_row(AGY, FIRST), _row(None)], [_row(AGY)] * 250], ids=["unreadable", "cap"])
def test_unknown_authorship_refuses(commits: list[Any]) -> None:
    assert _guard(commits, _comment(CLAUDE, "claude-opus-5"))


@pytest.mark.parametrize(("rows", "code"), [([_row(None)], "unreadable"), ([_row(AGY)] * 250, "truncated")])
def test_author_families_refuse_rather_than_guess(rows: list[Any], code: str) -> None:
    assert author_families_or_refusal(rows)[1].startswith(f"REFUSED commit_messages_{code}:")


def test_objection_holds_after_a_pass() -> None:
    fix = _comment(CLAUDE, "claude-opus-5", "FIX-NEEDED", "09")
    assert "FIX-NEEDED" in _guard([_row(AGY)], _comment(CLAUDE, "claude-opus-5"), fix)


@pytest.mark.parametrize("model", ["openai/o3", "o3", "openai/o4-mini", "mystery-9000", "proto3"])
@pytest.mark.parametrize("where", ["header", "trailer"])
def test_o_series_or_unknown_pass_on_codex_work_refused(model: str, where: str) -> None:
    """The Gemini login must not stand in for the model the review declares."""
    passed = (
        _comment(GEMINI, model)
        if where == "header"
        else _comment(GEMINI, "gemini-3.1-pro", extra=f"\nModel: {model}\n")
    )
    assert NO_VERDICT in _guard([_row("fix: x\n\nModel: gpt-6.1-sol\n")], passed)


@pytest.mark.parametrize("rows", [[], None, ["junk"], [{"sha": HEAD}], "text"])
def test_commit_rows_that_are_not_commits_are_unreadable(rows: Any) -> None:
    assert commit_messages(rows) is None


@pytest.mark.parametrize("model", ["proto3", "mystery-o3", "o365", "o3x", "foo/bar-o1", "mystery-9000"])
def test_strings_that_only_contain_an_o_series_id_are_unmapped(model: str) -> None:
    assert families_in(model) == {UNMAPPED_FAMILY}


@pytest.mark.parametrize("model", ["openai/o3", "o3", "openai/o4-mini", "`o1`", "O3-mini-high"])
def test_o_series_is_openai(model: str) -> None:
    assert families_in(model) == {"openai"}


@pytest.mark.parametrize(
    "line",
    [
        "Model: muse/muse-ember-1.1",
        "\ufeffModel: muse-ember-1.1",
        "- **Model:** `muse-ember-1.1`",
        "Reviewer model: muse-ember-1.1",
    ],
)
def test_declared_review_model_adds_its_family(line: str) -> None:
    assert review_families(CLAUDE, f"{line}\nPASS") == {"anthropic", "meta"}


def test_quoted_or_prose_model_mentions_are_not_a_declaration() -> None:
    body = "> Model: muse-ember-1.1\nThe trailer says Model: muse-ember-1.1. PASS"
    assert review_families(CLAUDE, body) == {"anthropic"}
