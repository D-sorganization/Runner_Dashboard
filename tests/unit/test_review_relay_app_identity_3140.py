"""Review-relay posting fails closed before a personal GitHub identity writes (RM #3140)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from staff.review_arm.hub_port import RDHubPort
from staff.review_arm.ledger import Ledger
from staff.review_arm.settings import Settings

HEAD = "c" * 40
OLD = "b" * 40
RECORDED = "claude-sonnet-4-6"
QUOTED = "qwen3.8-flash"


def _quoted_prose() -> str:
    return f"### Independent Exact-Head Acceptance Review (`review-arm` / `{QUOTED}`) — Verdict: `FIX-NEEDED @{OLD}`\n"


class _Store:
    def __init__(self, *, verdict: str, model: str, head: str = HEAD) -> None:
        self._verdict = verdict
        self._model = model
        self._head = head

    def get_run(self, run_id: str) -> SimpleNamespace:
        pin = self._head[:7]
        return SimpleNamespace(
            status="succeeded",
            outcome=f"review {self._verdict} #7 @{pin}",
            model=self._model,
        )

    def events_after(self, *_a: Any) -> list[Any]:
        return []


def _hub(tmp_path: Any, store: _Store) -> RDHubPort:
    settings = Settings(enabled=True, ledger_path=tmp_path / "ledger.sqlite3")
    return RDHubPort(
        settings=settings,
        ledger=Ledger(settings.ledger_path),
        loop=asyncio.new_event_loop(),
        store=store,
        notify=lambda *_a: None,
    )


def test_personal_account_is_refused_before_post(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    """GET /user HTTP 200 is a personal login. The relay must not post (RD #4836 comment 7320368722)."""
    from staff.review_arm.relay_publish import RelayPublishError

    posted: list[str] = []

    async def gh_post(*_a: Any, **_k: Any) -> dict[str, int]:
        posted.append("gh_client")
        return {"id": 1}

    monkeypatch.setattr("gh_client.post", gh_post)
    monkeypatch.setenv("GH_TOKEN", "personal-token")
    monkeypatch.setattr("staff.review_arm.relay_publish.mint_app_token", lambda _repo: "app-token")
    monkeypatch.setattr(
        "staff.review_arm.relay_publish.probe_github_user",
        lambda _token: (200, {"login": "dieterolson", "type": "User"}),
    )

    def relay_post(*_a: Any, **_k: Any) -> int:
        posted.append("relay")
        return 1

    monkeypatch.setattr("staff.review_arm.relay_publish.post_relay_comment", relay_post)
    hub = _hub(tmp_path, _Store(verdict="approve", model=RECORDED))
    with pytest.raises(RelayPublishError, match="personal account"):
        hub.post_findings("Runner_Dashboard", 4836, HEAD, "run-1", _quoted_prose())
    assert posted == []


def test_app_identity_posts_and_reads_back_bound_triple(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    """A 403 integration probe may post; the stored comment is read back with that same App token."""
    from staff.independent_exact_head_verdict import parse_bound_marker
    from staff.review_arm import relay_publish

    seen: dict[str, Any] = {}

    async def gh_post(*_a: Any, **_k: Any) -> dict[str, int]:
        raise AssertionError("relay must not use gh_client, which falls back to GH_TOKEN")

    monkeypatch.setattr("gh_client.post", gh_post)
    monkeypatch.setenv("GH_TOKEN", "personal-token")
    monkeypatch.setattr(relay_publish, "mint_app_token", lambda _repo: "app-token")
    monkeypatch.setattr(
        relay_publish,
        "probe_github_user",
        lambda token: (403, {"message": "Resource not accessible by integration", "token": token}),
    )

    def relay_post(repo: str, pr: int, body: str, token: str) -> int:
        seen["post"] = (repo, pr, body, token)
        return 7321001

    def read_back(repo: str, comment_id: int, token: str) -> dict[str, Any]:
        seen["read"] = (repo, comment_id, token)
        _repo, _pr, body, _token = seen["post"]
        return {
            "id": comment_id,
            "body": body,
            "user": {"login": "d-sorg-runner-dashboard[bot]", "type": "Bot"},
        }

    monkeypatch.setattr(relay_publish, "post_relay_comment", relay_post)
    monkeypatch.setattr(relay_publish, "read_stored_comment", read_back)
    hub = _hub(tmp_path, _Store(verdict="approve", model=RECORDED))
    hub.post_findings("Runner_Dashboard", 7, HEAD, "run-1", _quoted_prose())

    assert seen["post"][3] == "app-token"
    assert seen["read"] == ("Runner_Dashboard", 7321001, "app-token")
    bound = parse_bound_marker(seen["post"][2])
    assert bound == (RECORDED, "PASS", HEAD)


def test_app_mint_failure_does_not_fall_back_to_personal_token(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    from staff.independent_exact_head_verdict import VerdictPostError
    from staff.review_arm.relay_publish import RelayPublishError

    posted: list[str] = []

    async def gh_post(*_a: Any, **_k: Any) -> dict[str, int]:
        posted.append("gh_client")
        return {"id": 1}

    monkeypatch.setattr("gh_client.post", gh_post)
    monkeypatch.setenv("GH_TOKEN", "personal-token")

    def mint(_repo: str) -> str:
        raise VerdictPostError("GitHub App token mint failed")

    monkeypatch.setattr("staff.review_arm.relay_publish.mint_app_token", mint)
    monkeypatch.setattr(
        "staff.review_arm.relay_publish.post_relay_comment",
        lambda *_a, **_k: posted.append("relay") or 1,
    )
    hub = _hub(tmp_path, _Store(verdict="approve", model=RECORDED))
    with pytest.raises(RelayPublishError):
        hub.post_findings("Runner_Dashboard", 7, HEAD, "run-1", "approve prose")
    assert posted == []


def test_read_back_rejects_personal_author_on_the_stored_comment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    from staff.review_arm import relay_publish
    from staff.review_arm.relay_publish import RelayPublishError

    monkeypatch.setattr(relay_publish, "mint_app_token", lambda _repo: "app-token")
    monkeypatch.setattr(
        relay_publish,
        "probe_github_user",
        lambda _token: (403, {"message": "Resource not accessible by integration"}),
    )
    monkeypatch.setattr(relay_publish, "post_relay_comment", lambda *_a, **_k: 50)

    def read_back(*_a: Any) -> dict[str, Any]:
        return {"body": "x", "user": {"login": "dieterolson", "type": "User"}}

    monkeypatch.setattr(relay_publish, "read_stored_comment", read_back)
    hub = _hub(tmp_path, _Store(verdict="changes", model=RECORDED))
    with pytest.raises(RelayPublishError, match="dieterolson"):
        hub.post_findings("Runner_Dashboard", 7, HEAD, "run-1", "findings without a marker")
