"""The two inventories start concurrently when Remediation opens (#5262)."""

import asyncio
from unittest.mock import AsyncMock

import gh_client
import httpx
import issue_inventory
import pr_inventory
import pytest

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("fallback", [False, True])
async def test_concurrent_inventories_share_capacity(monkeypatch, fallback):
    active = peak = 0

    async def observe():
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0)
        active -= 1

    async def get(method, path):
        assert method == "GET"
        if fallback:
            raise gh_client.GhAuthError("no app")
        await observe()
        return httpx.Response(200, json=[{"number": 1}])

    async def run(args, timeout):
        assert args[:2] == ["api", "--paginate"]
        await observe()
        return 0, '[{"number": 1}]', ""

    cli = AsyncMock(side_effect=run)
    monkeypatch.setattr(gh_client, "_request", get)
    for module in [pr_inventory, issue_inventory]:
        monkeypatch.setattr(module, "_run_gh", cli)
    repos = [f"example/repo-{fallback}-{n}" for n in range(50)]
    prs, issues = await asyncio.gather(pr_inventory.fetch_all_prs(repos), issue_inventory.fetch_all_issues(repos))
    assert 1 < peak <= 4
    assert cli.await_count == (100 if fallback else 0)
    for result in (prs, issues):
        assert not result["errors"]
        assert [row["repository"] for row in result["items"]] == repos


async def test_pages_and_omitted_prs(monkeypatch):
    cli = AsyncMock(return_value=(1, "", "unexpected"))
    monkeypatch.setattr(issue_inventory, "_run_gh", cli)
    first = [{"number": n} for n in range(100)]
    next_page = "https://api.github.com/repos/example/demo/issues?state=all&per_page=100&page=2"
    get = AsyncMock(
        side_effect=[
            httpx.Response(200, json=first, headers={"Link": f'<{next_page}>; rel="next"'}),
            httpx.Response(200, json=[{"number": 100, "pull_request": {}}, {"number": 101}]),
        ]
    )
    monkeypatch.setattr(gh_client, "_request", get)
    items, error = await issue_inventory.fetch_repo_issues("example/demo", "all")
    assert error is None
    assert [i["number"] for i in items] == [*range(100), 101]
    assert [c.args[1] for c in get.await_args_list] == ["/repos/example/demo/issues?state=all&per_page=100", next_page]
    cli.assert_not_called()


async def test_per_repo_failure_never_retries_through_cli(monkeypatch):
    cli = AsyncMock(return_value=(0, "[]", ""))
    monkeypatch.setattr(pr_inventory, "_run_gh", cli)
    monkeypatch.setattr(gh_client, "_request", AsyncMock(side_effect=gh_client.GhClientError("private detail")))
    items, error = await pr_inventory.fetch_repo_prs("example/repo")
    assert not items and error and "example/repo" in error and "private detail" not in error
    cli.assert_not_called()


@pytest.mark.parametrize("page", [gh_client.GhNotFound("missing"), httpx.Response(200, json={"message": "not a list"})])
async def test_missing_repository_and_invalid_response_are_not_empty_successes(monkeypatch, page):
    monkeypatch.setattr(pr_inventory, "_run_gh", AsyncMock(return_value=(0, "[]", "")))
    monkeypatch.setattr(gh_client, "_request", AsyncMock(side_effect=[page]))
    items, error = await pr_inventory.fetch_repo_prs("example/demo")
    assert not items and error and "example/demo" in error
