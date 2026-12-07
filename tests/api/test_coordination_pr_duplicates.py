"""Pre-open duplicate PR check and superseded-twin closure (coordination, #4966)."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from coordination import gh_cli
from coordination.pr_duplicates import (
    PrEvidenceUnavailable,
    TwinClosureError,
    close_superseded_twins,
    find_duplicate_open_prs,
)
from coordination_fake_rm import FakeRM, board, bot, install, session
from fastapi.testclient import TestClient

_XHR = {"X-Requested-With": "XMLHttpRequest"}
_BOT = {"Authorization": "Bearer bot-token", **_XHR}
_REMOTE = ("100.64.0.9", 51000)
_PULLS = "/repos/D-sorganization/Tools/pulls?state=open&sort=updated&direction=desc&per_page=100"


def _pr(
    number: int,
    *,
    ref: str,
    body: str = "",
    title: str = "",
    base: str = "main",
    login: str = "d-sorgcodexagent[bot]",
    author_type: str = "Bot",
    merged_at: str | None = None,
) -> dict[str, Any]:
    """One pull payload shaped like the GitHub ``/pulls`` REST item."""
    return {
        "number": number,
        "title": title or f"lane work #{number}",
        "body": body,
        "html_url": f"https://github.com/D-sorganization/Tools/pull/{number}",
        "created_at": "2026-12-05T00:00:00Z",
        "draft": False,
        "head": {"ref": ref, "sha": f"{number:040d}"},
        "base": {"ref": base},
        "user": {"login": login, "type": author_type},
        "merged_at": merged_at,
    }


def _fetch(pulls: list[dict[str, Any]], detail: dict[str, Any] | None = None) -> Any:
    def get(path: str) -> Any:
        if path == _PULLS:
            return list(pulls)
        if detail is not None and path.startswith("/repos/D-sorganization/Tools/pulls/"):
            return detail
        return []

    return get


_MERGED = _pr(55, ref="codex/42-fix", body="Closes #42", title="fix: close 42", merged_at="2026-12-06T10:00:00Z")


# ── pre-open duplicate check ────────────────────────────────────────────


@pytest.mark.unit
def test_preopen_check_flags_twin_on_same_branch_and_closing_keyword() -> None:
    pulls = [_pr(77, ref="codex/42-fix", body="Closes #42")]
    out = find_duplicate_open_prs("Tools", issue=42, branch="codex/42-fix", fetch=_fetch(pulls))

    assert out["available"] is True and out["duplicate"] is True
    assert out["action"] == "iterate_existing_pr"
    cand = out["candidates"][0]
    assert cand["number"] == 77 and cand["strength"] == "hard"
    assert set(cand["matched"]) == {"same_branch", "closing_issue"}


@pytest.mark.unit
def test_preopen_check_soft_match_when_issue_only_mentioned() -> None:
    pulls = [_pr(78, ref="codex/unrelated", body="Refs #42 in passing")]
    out = find_duplicate_open_prs("Tools", issue=42, fetch=_fetch(pulls))

    assert out["duplicate"] is True and out["action"] == "confirm_before_opening"
    assert out["candidates"][0]["strength"] == "soft"
    assert out["candidates"][0]["matched"] == ["issue_reference"]


@pytest.mark.unit
def test_preopen_check_clear_when_nothing_matches() -> None:
    pulls = [_pr(79, ref="codex/99", body="Closes #99")]
    out = find_duplicate_open_prs("Tools", issue=42, branch="qwen-desk-4/4966-new", fetch=_fetch(pulls))

    assert out["duplicate"] is False and out["action"] == "open_pr" and out["candidates"] == []


@pytest.mark.unit
def test_preopen_check_fails_closed_when_github_unreadable() -> None:
    def boom(_path: str) -> Any:
        raise RuntimeError("gh api unavailable")

    out = find_duplicate_open_prs("Tools", issue=42, fetch=boom)

    assert out["available"] is False and out["duplicate"] is False
    assert out["action"] == "unknown"


@pytest.mark.unit
def test_preopen_check_needs_issue_or_branch() -> None:
    with pytest.raises(ValueError, match="issue or branch"):
        find_duplicate_open_prs("Tools", fetch=_fetch([]))


# ── superseded twins on merge ───────────────────────────────────────────


@pytest.mark.unit
def test_supersede_dry_run_identifies_twin_without_closing_it() -> None:
    closed: list[tuple[str, int]] = []
    pulls = [_pr(77, ref="codex/42-other", body="Closes #42")]

    out = close_superseded_twins(
        "Tools",
        55,
        dry_run=True,
        fetch=_fetch(pulls, _MERGED),
        close_pr=lambda repo, number: closed.append((repo, number)),
        comment=lambda repo, number, text: None,
    )

    assert out["dry_run"] is True and out["closed"] == []
    assert [t["pr"] for t in out["superseded"]] == [77]
    assert closed == []


@pytest.mark.unit
def test_supersede_live_closes_bot_twin_and_comments_citing_merged_pr() -> None:
    closed: list[tuple[str, int]] = []
    comments: list[str] = []
    pulls = [_pr(77, ref="codex/42-other", body="Closes #42")]

    out = close_superseded_twins(
        "Tools",
        55,
        dry_run=False,
        fetch=_fetch(pulls, _MERGED),
        close_pr=lambda repo, number: closed.append((repo, number)),
        comment=lambda repo, number, text: comments.append(text),
    )

    assert out["closed"] == [77] and closed == [("D-sorganization/Tools", 77)]
    assert "#55" in comments[0] and "superseded" in comments[0].lower()


@pytest.mark.unit
def test_supersede_skips_human_wider_scope_and_other_base_twins() -> None:
    closed: list[tuple[str, int]] = []
    pulls = [
        _pr(77, ref="codex/a", body="Closes #42"),
        _pr(78, ref="dieter/b", body="Closes #42", login="dieterolson", author_type="User"),
        _pr(79, ref="codex/c", body="Closes #42 and Closes #43"),
        _pr(80, ref="codex/d", body="Closes #42", base="release"),
        _pr(81, ref="codex/e", body="Closes #77"),
    ]

    out = close_superseded_twins(
        "Tools",
        55,
        dry_run=False,
        fetch=_fetch(pulls, _MERGED),
        close_pr=lambda repo, number: closed.append((repo, number)),
        comment=lambda repo, number, text: None,
    )

    assert out["closed"] == [77]
    reasons = {row["pr"]: row["reason"] for row in out["skipped"]}
    assert reasons == {78: "human_author", 79: "distinct_scope", 80: "different_base", 81: "no_shared_issue"}


@pytest.mark.unit
def test_supersede_refuses_when_merged_pr_closes_no_issue() -> None:
    unlinked = {**_MERGED, "body": "No issue link in this body"}
    pulls = [_pr(77, ref="codex/a", body="Closes #42")]

    with pytest.raises(TwinClosureError) as excinfo:
        close_superseded_twins("Tools", 55, fetch=_fetch(pulls, unlinked))

    assert excinfo.value.code == "no_closing_issue"


@pytest.mark.unit
def test_supersede_refuses_a_pr_that_is_not_merged() -> None:
    open_pr = {**_MERGED, "merged_at": None}

    with pytest.raises(TwinClosureError) as excinfo:
        close_superseded_twins("Tools", 55, fetch=_fetch([], open_pr))

    assert excinfo.value.code == "not_merged"


@pytest.mark.unit
def test_supersede_fails_closed_when_merge_evidence_is_unreadable() -> None:
    def boom(_path: str) -> Any:
        raise RuntimeError("gh api unavailable")

    with pytest.raises(PrEvidenceUnavailable):
        close_superseded_twins("Tools", 55, fetch=boom)


# ── HTTP surface ────────────────────────────────────────────────────────


@pytest.fixture
def rm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeRM]:
    principals = {"bot-token": bot("agent-codex")}
    yield from install(tmp_path, monkeypatch, principals, repos="Tools")


@pytest.fixture
def client(rm: FakeRM, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    from test_coordination_fail_closed_when_token_unset import open_tailnet_client  # noqa: PLC0415

    return open_tailnet_client(monkeypatch, peer=_REMOTE)


@pytest.mark.unit
def test_api_preopen_check_reports_existing_twin(
    rm: FakeRM, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gh_cli, "gh_api_json_all", _fetch([_pr(77, ref="codex/42-fix", body="Closes #42")]))
    body = client.get("/api/coordination/pr-duplicates?repo=Tools&issue=42&branch=codex/42-fix").json()

    assert body["duplicate"] is True and body["action"] == "iterate_existing_pr"
    assert body["candidates"][0]["number"] == 77


@pytest.mark.unit
def test_api_preopen_check_rejects_a_query_without_issue_or_branch(rm: FakeRM, client: TestClient) -> None:
    assert client.get("/api/coordination/pr-duplicates?repo=Tools").status_code == 422


@pytest.mark.unit
def test_api_supersede_rejects_the_fleet_token_as_a_write_credential(rm: FakeRM, client: TestClient) -> None:
    resp = client.post(
        "/api/coordination/pr-duplicates/supersede", json={"repo": "Tools", "merged_pr": 55}, headers=_XHR
    )
    assert resp.status_code == 401


@pytest.mark.unit
def test_api_supersede_defaults_to_dry_run(rm: FakeRM, client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gh_cli, "gh_api_json_all", _fetch([_pr(77, ref="codex/42-other", body="Closes #42")]))
    monkeypatch.setattr(gh_cli, "gh_api_json", lambda path: _MERGED)
    monkeypatch.setattr(gh_cli, "gh_api_write", lambda *args, **kwargs: pytest.fail("dry run must not mutate GitHub"))

    resp = client.post(
        "/api/coordination/pr-duplicates/supersede", json={"repo": "Tools", "merged_pr": 55}, headers=_BOT
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["dry_run"] is True and body["closed"] == []
    assert [t["pr"] for t in body["superseded"]] == [77]


@pytest.mark.unit
def test_api_supersede_rejects_an_unmerged_pr(rm: FakeRM, client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gh_cli, "gh_api_json_all", _fetch([]))
    monkeypatch.setattr(gh_cli, "gh_api_json", lambda path: {**_MERGED, "merged_at": None})

    resp = client.post(
        "/api/coordination/pr-duplicates/supersede", json={"repo": "Tools", "merged_pr": 55}, headers=_BOT
    )

    assert resp.status_code == 422
    assert resp.json()["detail"]["error"] == "not_merged"


@pytest.mark.unit
def test_briefing_wires_the_duplicate_pr_routes(rm: FakeRM, client: TestClient) -> None:
    """The endpoints have lane consumers: the briefing advertises both and the claim hint."""
    rm.respond("agent_communicate:list", board(session("s1", "Tools")))
    body = client.get("/api/coordination/briefing?repo=Tools&agent=codex").json()

    assert body["endpoints"]["pr_duplicates"] == "GET /api/coordination/pr-duplicates?repo=&issue=&branch="
    assert body["endpoints"]["pr_supersede"] == "POST /api/coordination/pr-duplicates/supersede"
    assert "GET /api/coordination/pr-duplicates?repo=&issue=&branch=" in body["claims_hint"]
    assert "POST /api/coordination/pr-duplicates/supersede" in body["claims_hint"]
