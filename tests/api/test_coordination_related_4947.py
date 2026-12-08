"""``GET /api/coordination/related`` route (issue #4947).

The route is the fleet-client surface for related-issue awareness: it renders
the capped block on a session's first lookup and the bare header afterwards,
and it must never turn an unreachable listing into a 5xx.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import identity
import pytest
from coordination import issue_list_cache, related_issues
from coordination_fake_rm import bot, install
from fastapi.testclient import TestClient
from staff.store import RunRecord

from staff import store as store_mod
from staff import tokens as tokens_mod

_REMOTE = ("100.64.0.9", 51000)
_RUN_PRINCIPAL = "staff:coder:run-xyz"
_RUN = {"Authorization": "Bearer run-token", "X-Requested-With": "XMLHttpRequest"}
_BOT = {"Authorization": "Bearer bot-token", "X-Requested-With": "XMLHttpRequest"}
_VIEWER = {"Authorization": "Bearer viewer-token", "X-Requested-With": "XMLHttpRequest"}
TOOLS = "D-sorganization/Tools"


@pytest.fixture(autouse=True)
def _reset_related_caches() -> Iterator[None]:
    issue_list_cache.reset_related()
    related_issues.reset()
    yield
    issue_list_cache.reset_related()
    related_issues.reset()


@pytest.fixture
def rm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    principals = {
        "bot-token": bot("agent-codex"),
        "viewer-token": identity.Principal(id="viewer", type="human", name="viewer", roles=["viewer"]),
        "run-token": identity.Principal(
            id=_RUN_PRINCIPAL,
            type="bot",
            name="Staff run run-xyz (coder)",
            roles=["staff-run:run-xyz"],
            scopes=["coordination.related.read"],
        ),
    }
    yield from install(tmp_path, monkeypatch, principals, repos="Tools")


@pytest.fixture
def client(rm: Any, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    from test_coordination_fail_closed_when_token_unset import open_tailnet_client  # noqa: PLC0415

    del rm
    return open_tailnet_client(monkeypatch, _REMOTE)


def _issue(number: int, title: str, *, body: str = "", pull_request: bool = False) -> dict[str, Any]:
    raw: dict[str, Any] = {
        "number": number,
        "title": title,
        "body": body,
        "state": "open",
        "labels": [],
    }
    if pull_request:
        raw["pull_request"] = {"url": f"https://api.github.com/repos/{TOOLS}/pulls/{number}"}
    return raw


def _patch_listing(monkeypatch: pytest.MonkeyPatch, issues: list[dict[str, Any]]) -> None:
    monkeypatch.setattr(related_issues, "gh_api_json_all_etag", lambda path, etag=None: ("etag-1", issues))


@pytest.mark.unit
def test_related_route_requires_related_scope(client: TestClient) -> None:
    """A viewer principal is denied and told which scope the route needs."""
    response = client.get("/api/coordination/related?repo=Tools&issue=4947", headers=_VIEWER)

    assert response.status_code == 403
    assert response.json()["detail"]["required_scope"] == "coordination.related.read"


@pytest.mark.unit
def test_related_route_renders_first_lookup(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_listing(
        monkeypatch,
        [
            _issue(4947, "assigned task"),
            _issue(5000, "fix: overlapping work", body="Closes #4947", pull_request=True),
        ],
    )

    body = client.get("/api/coordination/related?repo=Tools&issue=4947", headers=_BOT).json()

    assert body["assigned"] == 4947
    assert body["header_only"] is False
    assert body["holds_readable"] is True
    assert body["text"].startswith("Assigned: #4947.")
    assert [item["number"] for item in body["items"]] == [5000]
    assert body["items"][0]["kind"] == "pr"


@pytest.mark.unit
def test_related_route_second_lookup_in_session_is_header_only(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_listing(
        monkeypatch,
        [
            _issue(4947, "assigned task"),
            _issue(5000, "fix: overlapping work", body="Closes #4947", pull_request=True),
        ],
    )
    url = "/api/coordination/related?repo=Tools&issue=4947&session=run-abc"

    first = client.get(url, headers=_BOT).json()
    second = client.get(url, headers=_BOT).json()

    assert first["items"] and first["header_only"] is False
    assert second["items"] == []
    assert second["header_only"] is True
    assert second["text"] == "Assigned: #4947."


@pytest.mark.unit
def test_related_route_sends_paths_as_repeated_query_params(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``path`` accepts up to 20 repeated values; the matched one is echoed back."""
    _patch_listing(
        monkeypatch,
        [
            _issue(4947, "assigned task"),
            _issue(5001, "fix: parser", body="touches /backend/parser.py"),
        ],
    )

    body = client.get(
        "/api/coordination/related?repo=Tools&issue=4947&path=/backend/app.py&path=/backend/parser.py",
        headers=_BOT,
    ).json()

    assert [item["number"] for item in body["items"]] == [5001]
    assert body["items"][0]["path"] == "/backend/parser.py"


@pytest.mark.unit
def test_related_route_out_of_scope_header(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_listing(
        monkeypatch,
        [
            _issue(4947, "assigned task"),
            _issue(5001, "fix: parser", body="touches /backend/parser.py"),
        ],
    )

    body = client.get(
        "/api/coordination/related?repo=Tools&issue=4947&out_of_scope=true&path=/backend/parser.py",
        headers=_BOT,
    ).json()

    assert body["text"].startswith("Assigned: #4947. New path outside the original scope.")


def _bind_run(monkeypatch: pytest.MonkeyPatch, *, repo: str) -> None:
    """Give ``_RUN_PRINCIPAL`` an active run whose record names ``repo``."""
    monkeypatch.setitem(tokens_mod._active_run_tokens, "run-xyz", _RUN_PRINCIPAL)
    store_mod.get_run_store().create_run(
        RunRecord(
            id="run-xyz",
            role="coder",
            provider="claude",
            model=None,
            machine="test",
            repo=repo,
            target_kind="issue",
            target_ref="#4947",
            prompt="p",
            branch="staff/coder-4947-abc",
        )
    )


@pytest.mark.unit
def test_related_route_run_token_cannot_read_another_repo(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """A run bound to one repo cannot use its related scope to read another (#4947)."""
    _bind_run(monkeypatch, repo="D-sorganization/OtherRepo")

    response = client.get("/api/coordination/related?repo=Tools&issue=4947", headers=_RUN)

    assert response.status_code == 403
    assert response.json()["detail"]["repo"] == "D-sorganization/OtherRepo"


@pytest.mark.unit
def test_related_route_run_token_without_record_is_denied(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """A resolved run id with no persisted record fails closed (#4947)."""
    monkeypatch.setitem(tokens_mod._active_run_tokens, "run-xyz", _RUN_PRINCIPAL)

    response = client.get("/api/coordination/related?repo=Tools&issue=4947", headers=_RUN)

    assert response.status_code == 403
    assert response.json()["detail"]["error"] == "run is not bound to a repository"


@pytest.mark.unit
def test_related_route_run_token_may_read_its_own_repo(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _bind_run(monkeypatch, repo=TOOLS)
    _patch_listing(monkeypatch, [_issue(4947, "assigned task")])

    response = client.get("/api/coordination/related?repo=Tools&issue=4947", headers=_RUN)

    assert response.status_code == 200
    assert response.json()["assigned"] == 4947


@pytest.mark.unit
def test_related_route_unreachable_listing_degrades_to_empty(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failing ``gh api`` read is advisory context, not a route failure."""

    def boom(path: str, etag: str | None = None) -> Any:
        raise RuntimeError("gh unavailable")

    monkeypatch.setattr(related_issues, "gh_api_json_all_etag", boom)

    response = client.get("/api/coordination/related?repo=Tools&issue=4947", headers=_BOT)

    assert response.status_code == 200
    assert response.json()["text"] == ""
    assert response.json()["items"] == []
