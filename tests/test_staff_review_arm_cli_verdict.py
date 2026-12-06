"""Direct CLI independent-review intake publishes at the live head, never arms (RM #3143, RD #4900)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from dashboard_config import ORG
from fastapi import FastAPI
from fastapi.testclient import TestClient
from identity import Principal, require_scope
from routers import staff_review_arm
from staff.independent_exact_head_verdict import VerdictContextMismatch
from staff.review import pull_provenance_providers
from staff.review_arm.cli_verdict import CliVerdictReceipt, accept_direct_cli_verdict

HEAD = "a" * 40
PASS_LINE = f"STAFF_RESULT: independent_review PASS #4858 @{HEAD}"
FIX_LINE = f"done\nSTAFF_RESULT: independent_review FIX-NEEDED #4858 @{HEAD}\n"
ROUTE = "/api/staff/review-arm/verdicts"
PAYLOAD = {"repo": "Runner_Dashboard", "result": PASS_LINE, "reviewer_model": "gpt-6.1-sol"}


def _never(*_args: Any, **_kwargs: Any) -> Any:
    raise AssertionError("must not run")


def _accept(**overrides: Any) -> CliVerdictReceipt:
    kwargs: dict[str, Any] = {
        "repo": "Runner_Dashboard",
        "result_line": PASS_LINE,
        "reviewer_model": "claude-sonnet-4-6",
        "reviewer_provider": "claude",
        "author_providers": lambda _repo, _pr: frozenset({"codex"}),
        "fetch_head": lambda _repo, _pr: HEAD,
        "publish": lambda **_kwargs: None,
    }
    return accept_direct_cli_verdict(**{**kwargs, **overrides})


def _client(*, authenticated: bool = True) -> TestClient:
    app = FastAPI()
    app.include_router(staff_review_arm.router)
    caller = Principal(id="lane", type="bot", name="Lane", scopes=["staff.dispatch"], assistant_kind="claude")
    if authenticated:
        app.dependency_overrides[require_scope("staff.dispatch")] = lambda: caller
    return TestClient(app)


def test_accepts_pass_at_the_live_head_without_arming() -> None:
    published: list[dict[str, Any]] = []

    def fetch_head(repo: str, pr: int) -> str:
        assert (repo, pr) == ("Runner_Dashboard", 4858)
        return HEAD

    receipt = _accept(fetch_head=fetch_head, publish=lambda **kwargs: published.append(kwargs))
    assert (receipt.verdict, receipt.pr_number, receipt.head_sha, receipt.armed) == ("PASS", 4858, HEAD, False)
    expected = {"repo": "Runner_Dashboard", "pr_number": 4858, "verdict": "PASS", "head_sha": HEAD}
    assert published == [{**expected, "reviewer_model": "claude-sonnet-4-6", "seat": "direct-cli"}]


def test_accepts_fix_needed_from_the_last_staff_result_line() -> None:
    published: list[dict[str, Any]] = []
    receipt = _accept(repo=f"{ORG}/Runner_Dashboard", result_line=FIX_LINE, publish=lambda **kw: published.append(kw))
    assert receipt.verdict == published[0]["verdict"] == "FIX-NEEDED" and published[0]["repo"] == "Runner_Dashboard"


def test_malformed_result_or_head_mismatch_publishes_nothing() -> None:
    with pytest.raises(ValueError, match="STAFF_RESULT"):
        _accept(result_line="STAFF_RESULT: review approve #4858", publish=_never)
    with pytest.raises(VerdictContextMismatch):
        _accept(fetch_head=lambda _repo, _pr: "b" * 40, publish=_never)
    heads = iter([HEAD, "b" * 40])  # head moves while provenance is read: refuse, never publish
    with pytest.raises(VerdictContextMismatch):
        _accept(fetch_head=lambda *_: next(heads), publish=_never)


@pytest.mark.parametrize(
    "repo,model",
    [
        ("", "claude-sonnet-4-6"),
        ("OtherOrg/Runner_Dashboard", "claude-sonnet-4-6"),
        ("Runner_Dashboard", ""),
        ("Runner_Dashboard", "claude sonnet"),
        ("../Runner_Dashboard", "claude-sonnet-4-6"),
        ("..", "claude-sonnet-4-6"),
    ],
)
def test_rejects_invalid_inputs_before_fetch(repo: str, model: str) -> None:
    with pytest.raises(ValueError):
        _accept(repo=repo, reviewer_model=model, author_providers=_never, fetch_head=_never, publish=_never)


@pytest.mark.parametrize(
    "reviewer,authors",
    [
        ("claude", {"claude"}),  # the PR's own provider family (#4900 self-PASS)
        ("claude", {"claude-ollama"}),  # same family, different provider id
        ("claude", {"codex", "claude"}),  # a forged codex trailer cannot hide the claude login
        ("", {"codex"}),  # unauthenticated provider: refuse, never trust the body
        ("other", {"codex"}),  # principal kind outside the provider map
        ("claude", set()),  # author family unknown: independence unprovable
        ("claude", {"fleet", "codex"}),  # shared fleet bot + a forged codex trailer (#4900 FIX-NEEDED)
        ("claude", {"fleet", "gemini"}),  # shared fleet bot beside another lane, no trailer
        ("grok", {"fleet", "claude"}),  # any CLI lane can push under the shared bot login
        ("codex", {"fleet"}),  # the shared bot alone proves no author family at all
    ],
)
def test_refuses_a_reviewer_not_independent_of_the_author(reviewer: str, authors: set[str]) -> None:
    with pytest.raises(PermissionError):
        _accept(reviewer_provider=reviewer, author_providers=lambda *_: frozenset(authors), publish=_never)


def test_shared_fleet_bot_provenance_refuses_the_pass_end_to_end() -> None:
    """The reviewer's clearing check: general-bot commits plus an ``Agent-Id`` trailer never publish."""
    for messages, logins, reviewer in (
        (["feat: intake\n\nAgent-Id: codex"], ["d-sorggeneralagent[bot]"], "claude"),
        (["merge main"], ["d-sorggeneralagent[bot]", "d-sorggeminiagent[bot]"], "claude"),
        (["merge main"], ["d-sorggeneralagent[bot]", "d-sorgclaudeagent[bot]"], "grok"),
    ):
        provenance = pull_provenance_providers("Runner_Dashboard", 4858, _probe(messages, logins))
        with pytest.raises(PermissionError):
            _accept(
                reviewer_provider=reviewer,
                author_providers=lambda *_a, _p=provenance: _p,
                publish=_never,
            )


def test_route_refuses_shared_fleet_bot_provenance_403(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(staff_review_arm, "fetch_pull_head_sha", lambda *_: HEAD)
    monkeypatch.setattr(staff_review_arm, "pull_author_providers", lambda *_: frozenset({"fleet", "gemini"}))
    monkeypatch.setattr(staff_review_arm, "publish_independent_exact_head_verdict", _never)
    with _client() as client:
        assert client.post(ROUTE, json=PAYLOAD).status_code == 403


def test_route_posts_the_receipt_with_the_principal_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def fake_accept(**kwargs: Any) -> CliVerdictReceipt:
        seen.update(kwargs)
        return CliVerdictReceipt(verdict="PASS", pr_number=4858, head_sha=HEAD, repo="Runner_Dashboard")

    def raise_mismatch(**_kw: Any) -> Any:
        raise VerdictContextMismatch("stale")

    monkeypatch.setattr(staff_review_arm, "accept_direct_cli_verdict", fake_accept)
    with _client() as client:
        body = client.post(ROUTE, json=PAYLOAD).json()
        assert (body["verdict"], body["head_sha"], body["armed"]) == ("PASS", HEAD, False)
        assert (seen["result_line"], seen["reviewer_provider"]) == (PASS_LINE, "claude")
        monkeypatch.setattr(staff_review_arm, "accept_direct_cli_verdict", raise_mismatch)
        assert client.post(ROUTE, json=PAYLOAD).status_code == 409


def test_route_refuses_same_family_403_and_anonymous_401(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(staff_review_arm, "pull_author_providers", lambda _repo, _pr: frozenset({"claude"}))
    monkeypatch.setattr(staff_review_arm, "fetch_pull_head_sha", lambda *_: HEAD)
    monkeypatch.setattr(staff_review_arm, "publish_independent_exact_head_verdict", _never)
    with _client() as client:
        assert client.post(ROUTE, json=PAYLOAD).status_code == 403
    with _client(authenticated=False) as client:
        assert client.post(ROUTE, json=PAYLOAD).status_code == 401


def _probe(messages: list[str], logins: list[str]) -> Any:
    return SimpleNamespace(get_pull_provenance=lambda *_: (messages, logins))


def test_provenance_unions_every_trailer_and_app_login() -> None:
    messages = ["fix\n\nAgent-Id: codex", "chore\n\nAgent-Id: qwen-og-1", "merge main"]
    logins = ["d-sorggeneralagent[bot]", "d-sorgclaudeagent[bot]", "web-flow", "d-sorggeminiagent"]
    found = pull_provenance_providers("Runner_Dashboard", 1, _probe(messages, logins))
    assert found == {"codex", "qwen", "claude", "gemini", "fleet"}
    with pytest.raises(PermissionError):  # a history longer than one page is refused, never truncated
        pull_provenance_providers("Runner_Dashboard", 1, _probe(["x"] * 100, []))
