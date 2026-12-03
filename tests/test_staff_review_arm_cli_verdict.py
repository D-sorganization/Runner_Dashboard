"""Direct CLI independent-review intake (Repository_Management #3143).

A desk CLI prints ``STAFF_RESULT: independent_review PASS|FIX-NEEDED`` outside
a hub-dispatched review_arm job. The intake publishes that verdict at the live
head and has no arm port.
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

HEAD = "a" * 40
PASS_LINE = f"STAFF_RESULT: independent_review PASS #4858 @{HEAD}"
FIX_LINE = f"done\nSTAFF_RESULT: independent_review FIX-NEEDED #4858 @{HEAD}\n"


def _accept(**overrides: Any) -> Any:
    from staff.review_arm.cli_verdict import accept_direct_cli_verdict

    kwargs: dict[str, Any] = {
        "repo": "Runner_Dashboard",
        "result_line": PASS_LINE,
        "reviewer_model": "claude-sonnet-4-6",
        "reviewer_provider": "claude",
        "author_provider": lambda _repo, _pr: "codex",
        "fetch_head": lambda _repo, _pr: HEAD,
        "publish": lambda **_kwargs: None,
    }
    kwargs.update(overrides)
    return accept_direct_cli_verdict(**kwargs)


def _never(*_args: Any, **_kwargs: Any) -> Any:
    raise AssertionError("must not run")


def test_accepts_pass_at_the_live_head_without_arming() -> None:
    published: list[dict[str, Any]] = []

    def fetch_head(repo: str, pr: int) -> str:
        assert (repo, pr) == ("Runner_Dashboard", 4858)
        return HEAD

    receipt = _accept(fetch_head=fetch_head, publish=lambda **kwargs: published.append(kwargs))

    assert (receipt.verdict, receipt.pr_number, receipt.head_sha, receipt.armed) == ("PASS", 4858, HEAD, False)
    assert published == [
        {
            "repo": "Runner_Dashboard",
            "pr_number": 4858,
            "verdict": "PASS",
            "head_sha": HEAD,
            "reviewer_model": "claude-sonnet-4-6",
            "seat": "direct-cli",
        }
    ]


def test_accepts_fix_needed_from_the_last_staff_result_line() -> None:
    published: list[dict[str, Any]] = []
    receipt = _accept(
        repo="D-sorganization/Runner_Dashboard",
        result_line=FIX_LINE,
        publish=lambda **kwargs: published.append(kwargs),
    )
    assert receipt.verdict == "FIX-NEEDED"
    assert published[0]["verdict"] == "FIX-NEEDED"
    assert published[0]["repo"] == "Runner_Dashboard"


def test_malformed_result_publishes_nothing() -> None:
    with pytest.raises(ValueError, match="STAFF_RESULT"):
        _accept(result_line="STAFF_RESULT: review approve #4858", publish=_never)


def test_head_mismatch_publishes_nothing() -> None:
    from staff.independent_exact_head_verdict import VerdictContextMismatch

    with pytest.raises(VerdictContextMismatch):
        _accept(fetch_head=lambda _repo, _pr: "b" * 40, publish=_never)


@pytest.mark.parametrize(
    "repo,model,line",
    [
        ("", "claude-sonnet-4-6", PASS_LINE),
        ("OtherOrg/Runner_Dashboard", "claude-sonnet-4-6", PASS_LINE),
        ("Runner_Dashboard", "", PASS_LINE),
        ("Runner_Dashboard", "claude sonnet", PASS_LINE),
        ("../Runner_Dashboard", "claude-sonnet-4-6", PASS_LINE),
        ("..", "claude-sonnet-4-6", PASS_LINE),
    ],
)
def test_rejects_invalid_inputs_before_fetch(repo: str, model: str, line: str) -> None:
    with pytest.raises(ValueError):
        _accept(repo=repo, reviewer_model=model, result_line=line, fetch_head=_never, publish=_never)


@pytest.mark.parametrize(
    "reviewer,author",
    [
        ("claude", "claude"),  # the PR's own provider family (#4900 self-PASS)
        ("claude", "claude-ollama"),  # same family, different provider id
        ("codex", "codex"),
        ("", "codex"),  # unauthenticated provider: refuse, never trust the body
        ("other", "codex"),  # principal kind outside the provider map
        ("claude", None),  # author family unknown: independence unprovable
    ],
)
def test_refuses_a_reviewer_not_independent_of_the_author(reviewer: str, author: str | None) -> None:
    with pytest.raises(PermissionError):
        _accept(
            reviewer_model="gpt-6.1-sol",
            reviewer_provider=reviewer,
            author_provider=lambda _repo, _pr: author,
            fetch_head=_never,
            publish=_never,
        )


def test_route_posts_the_receipt_for_staff_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    from identity import Principal, require_scope
    from routers import staff_review_arm
    from staff.independent_exact_head_verdict import VerdictContextMismatch

    app = FastAPI()
    app.include_router(staff_review_arm.router)
    caller = Principal(id="desk", type="bot", name="Desk", scopes=["staff.dispatch"], assistant_kind="claude")
    app.dependency_overrides[require_scope("staff.dispatch")] = lambda: caller
    seen: dict[str, Any] = {}

    def fake_accept(**kwargs: Any) -> Any:
        seen.update(kwargs)
        from staff.review_arm.cli_verdict import CliVerdictReceipt

        return CliVerdictReceipt(verdict="PASS", pr_number=4858, head_sha=HEAD, repo="Runner_Dashboard")

    monkeypatch.setattr(staff_review_arm, "accept_direct_cli_verdict", fake_accept)
    payload = {"repo": "Runner_Dashboard", "result": PASS_LINE, "reviewer_model": "claude-sonnet-4-6"}
    with TestClient(app) as client:
        response = client.post("/api/staff/review-arm/verdicts", json=payload)
        assert response.status_code == 200
        body = response.json()
        assert body["verdict"] == "PASS" and body["head_sha"] == HEAD and body["armed"] is False
        assert seen["result_line"] == PASS_LINE and seen["reviewer_provider"] == "claude"

        def raise_mismatch(**_kw: Any) -> Any:
            raise VerdictContextMismatch("stale")

        monkeypatch.setattr(staff_review_arm, "accept_direct_cli_verdict", raise_mismatch)
        assert client.post("/api/staff/review-arm/verdicts", json=payload).status_code == 409


def test_route_rejects_an_unauthenticated_caller() -> None:
    from routers import staff_review_arm

    app = FastAPI()
    app.include_router(staff_review_arm.router)
    with TestClient(app) as client:
        response = client.post(
            "/api/staff/review-arm/verdicts",
            json={"repo": "Runner_Dashboard", "result": PASS_LINE, "reviewer_model": "claude-sonnet-4-6"},
        )
    assert response.status_code == 401


def test_route_refuses_a_same_family_caller_with_403(monkeypatch: pytest.MonkeyPatch) -> None:
    from identity import Principal, require_scope
    from routers import staff_review_arm

    app = FastAPI()
    app.include_router(staff_review_arm.router)
    caller = Principal(id="lane", type="bot", name="Lane", scopes=["staff.dispatch"], assistant_kind="claude")
    app.dependency_overrides[require_scope("staff.dispatch")] = lambda: caller
    monkeypatch.setattr(staff_review_arm, "pull_author_provider", lambda _repo, _pr: "claude")
    monkeypatch.setattr(staff_review_arm, "fetch_pull_head_sha", _never)
    monkeypatch.setattr(staff_review_arm, "publish_independent_exact_head_verdict", _never)
    payload = {"repo": "Runner_Dashboard", "result": PASS_LINE, "reviewer_model": "gpt-6.1-sol"}
    with TestClient(app) as client:
        assert client.post("/api/staff/review-arm/verdicts", json=payload).status_code == 403
