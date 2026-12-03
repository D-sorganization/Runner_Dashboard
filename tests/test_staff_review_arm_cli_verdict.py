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


def test_accepts_pass_at_the_live_head_without_arming() -> None:
    from staff.review_arm.cli_verdict import accept_direct_cli_verdict

    published: list[dict[str, Any]] = []

    def fetch_head(repo: str, pr: int) -> str:
        assert (repo, pr) == ("Runner_Dashboard", 4858)
        return HEAD

    def publish(**kwargs: Any) -> None:
        published.append(kwargs)

    receipt = accept_direct_cli_verdict(
        repo="Runner_Dashboard",
        result_line=PASS_LINE,
        reviewer_model="claude-sonnet-4-6",
        fetch_head=fetch_head,
        publish=publish,
    )

    assert receipt.verdict == "PASS"
    assert receipt.pr_number == 4858
    assert receipt.head_sha == HEAD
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
    from staff.review_arm.cli_verdict import accept_direct_cli_verdict

    published: list[dict[str, Any]] = []
    receipt = accept_direct_cli_verdict(
        repo="D-sorganization/Runner_Dashboard",
        result_line=FIX_LINE,
        reviewer_model="claude-sonnet-4-6",
        fetch_head=lambda _repo, _pr: HEAD,
        publish=lambda **kwargs: published.append(kwargs),
    )
    assert receipt.verdict == "FIX-NEEDED"
    assert published[0]["verdict"] == "FIX-NEEDED"
    assert published[0]["repo"] == "Runner_Dashboard"


def test_malformed_result_publishes_nothing() -> None:
    from staff.review_arm.cli_verdict import accept_direct_cli_verdict

    published: list[dict[str, Any]] = []
    with pytest.raises(ValueError, match="STAFF_RESULT"):
        accept_direct_cli_verdict(
            repo="Runner_Dashboard",
            result_line="STAFF_RESULT: review approve #4858",
            reviewer_model="claude-sonnet-4-6",
            fetch_head=lambda _repo, _pr: HEAD,
            publish=lambda **kwargs: published.append(kwargs),
        )
    assert published == []


def test_head_mismatch_publishes_nothing() -> None:
    from staff.independent_exact_head_verdict import VerdictContextMismatch
    from staff.review_arm.cli_verdict import accept_direct_cli_verdict

    published: list[dict[str, Any]] = []
    with pytest.raises(VerdictContextMismatch):
        accept_direct_cli_verdict(
            repo="Runner_Dashboard",
            result_line=PASS_LINE,
            reviewer_model="claude-sonnet-4-6",
            fetch_head=lambda _repo, _pr: "b" * 40,
            publish=lambda **kwargs: published.append(kwargs),
        )
    assert published == []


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
    from staff.review_arm.cli_verdict import accept_direct_cli_verdict

    def fetch_head(_repo: str, _pr: int) -> str:
        raise AssertionError("fetch_head must not run")

    with pytest.raises(ValueError):
        accept_direct_cli_verdict(
            repo=repo,
            result_line=line,
            reviewer_model=model,
            fetch_head=fetch_head,
            publish=lambda **_kwargs: (_ for _ in ()).throw(AssertionError("publish must not run")),
        )


def test_route_posts_the_receipt_for_staff_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    from identity import Principal, require_scope
    from routers import staff_review_arm
    from staff.independent_exact_head_verdict import VerdictContextMismatch

    app = FastAPI()
    app.include_router(staff_review_arm.router)
    caller = Principal(id="desk", type="bot", name="Desk", scopes=["staff.dispatch"])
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
        assert seen["result_line"] == PASS_LINE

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
