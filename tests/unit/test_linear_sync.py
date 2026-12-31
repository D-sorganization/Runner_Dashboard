"""One-shot Linear reads with in-memory state and no assignment or dispatch side effects."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, call, create_autospec

import pytest
from linear_client import LinearAPIError, LinearClient
from routers import linear, linear_sync

pytestmark = pytest.mark.unit


@dataclass
class Poll:
    config: dict[str, Any]
    client: Mock
    build: Mock
    assign: Mock
    dispatch: AsyncMock


@pytest.fixture
def poll(monkeypatch: pytest.MonkeyPatch) -> Poll:
    client = create_autospec(LinearClient, instance=True, spec_set=True)
    config = {"workspaces": [{"id": "sample"}]}
    fakes = Poll(config, client, Mock(return_value=client), Mock(), AsyncMock())
    monkeypatch.setattr(linear, "load_linear_config", lambda: config)
    monkeypatch.setattr(linear, "has_configured_linear_key", lambda config: True)
    monkeypatch.setattr(linear, "build_linear_client", fakes.build)
    monkeypatch.setattr(linear_sync, "_create_runner_assignment", fakes.assign)
    monkeypatch.setattr(linear_sync, "_trigger_dispatch", fakes.dispatch)
    monkeypatch.setattr(linear_sync, "_assigned_issue_ids", set())
    monkeypatch.setattr(linear_sync, "_dispatched_issue_ids", set())
    monkeypatch.setattr(linear_sync, "_sync_state", {"last_poll_at": 1.0, "last_poll_issue_count": 3, "error": "old"})
    monkeypatch.setattr(linear_sync, "_BOT_NAME", "Sample Bot")
    monkeypatch.setattr(linear_sync, "_DISPATCH_LABEL", "Sample Label")
    monkeypatch.setattr(linear_sync, "time", SimpleNamespace(time=lambda: 42.0))
    return fakes


async def test_unconfigured_poll_leaves_previous_status_untouched(poll: Poll, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(linear, "has_configured_linear_key", lambda config: False)
    before = await linear_sync.get_sync_status()

    await linear_sync._sync_once()

    poll.build.assert_not_called()
    assert await linear_sync.get_sync_status() == before


async def test_malformed_workspace_collection_is_empty(poll: Poll) -> None:
    poll.config["workspaces"] = {"id": "not-a-list"}

    await linear_sync._sync_once()

    poll.client.fetch_issues.assert_not_awaited()
    poll.client.aclose.assert_awaited_once_with()
    status = await linear_sync.get_sync_status()
    assert status["last_poll_issue_count"] == 0
    assert status["assignment_ids"] == status["dispatched_ids"] == []
    assert status["error"] is None


async def test_partial_workspace_failures_do_not_hide_later_results(
    poll: Poll, caplog: pytest.LogCaptureFixture
) -> None:
    poll.config["workspaces"] = [None, {}, {"id": "one"}, {"id": "two"}, {"id": "three"}]
    match = {"id": "a", "assignee": {"displayName": "SAMPLE BOT"}}
    fallback = {"id": "b", "assignee": {"displayName": "", "name": "sample bot"}}
    other = {"id": "c", "assignee": {"displayName": "Other", "name": "Sample Bot"}}
    poll.client.fetch_issues.side_effect = [
        LinearAPIError("fixture API error"),
        TimeoutError("fixture timeout"),
        [match, fallback, other, {"id": "d", "assignee": None}],
    ]

    await linear_sync._sync_once()

    assert poll.client.fetch_issues.await_args_list == [
        call(workspace, state_types=["started", "unstarted", "backlog"], limit=200)
        for workspace in ("one", "two", "three")
    ]
    assert "fixture API error" in caplog.text and "fixture timeout" in caplog.text
    assert poll.assign.call_args_list == [call(match), call(fallback)]
    poll.dispatch.assert_not_awaited()
    poll.client.aclose.assert_awaited_once_with()
    status = await linear_sync.get_sync_status()
    assert (status["last_poll_at"], status["last_poll_issue_count"], status["error"]) == (42.0, 2, None)
    assert set(status["assignment_ids"]) == {"a", "b"}


async def test_label_added_later_is_handled_once_independently_of_assignment(poll: Poll) -> None:
    issue = {"id": "a", "assignee": {"name": "sample bot"}, "labels": {"nodes": [{"name": "other"}]}}
    labelled = {**issue, "labels": {"nodes": [None, {}, {"name": "SAMPLE LABEL"}]}}
    poll.client.fetch_issues.side_effect = [[issue], [labelled], [labelled]]

    await linear_sync._sync_once()
    poll.dispatch.assert_not_awaited()
    await linear_sync._sync_once()
    await linear_sync._sync_once()

    poll.assign.assert_called_once_with(issue)
    poll.dispatch.assert_awaited_once_with(labelled)
    assert poll.client.aclose.await_count == 3
    status = await linear_sync.get_sync_status()
    assert status["assignment_ids"] == status["dispatched_ids"] == ["a"]
    assert (status["bot_name"], status["dispatch_label"]) == ("Sample Bot", "Sample Label")


async def test_matching_issue_without_id_is_ignored(poll: Poll) -> None:
    poll.client.fetch_issues.return_value = [
        {"assignee": {"name": "sample bot"}, "labels": {"nodes": [{"name": "Sample Label"}]}}
    ]

    await linear_sync._sync_once()

    poll.assign.assert_not_called()
    poll.dispatch.assert_not_awaited()
    assert (await linear_sync.get_sync_status())["error"] is None


async def test_status_caps_id_lists_without_forgetting_already_handled_issues(poll: Poll) -> None:
    tracked = {f"sample-{i}" for i in range(51)}
    linear_sync._assigned_issue_ids.update(tracked)
    linear_sync._dispatched_issue_ids.update(tracked)
    poll.client.fetch_issues.return_value = [
        {"id": key, "assignee": {"name": "Sample Bot"}, "labels": {"nodes": [{"name": "Sample Label"}]}}
        for key in sorted(tracked)
    ]

    await linear_sync._sync_once()
    status = await linear_sync.get_sync_status()
    for field in ("assignment_ids", "dispatched_ids"):
        assert len(status[field]) == len(set(status[field])) == 50
        assert set(status[field]) <= tracked

    await linear_sync._sync_once()
    poll.assign.assert_not_called()
    poll.dispatch.assert_not_awaited()


async def test_processing_error_preserves_last_success_and_closes_client(poll: Poll) -> None:
    poll.client.fetch_issues.return_value = [{"id": "a", "assignee": {"name": "sample bot"}}]
    poll.assign.side_effect = RuntimeError("fixture processing error")

    await linear_sync._sync_once()

    status = await linear_sync.get_sync_status()
    assert status["error"] == "fixture processing error"
    assert (status["last_poll_at"], status["last_poll_issue_count"]) == (1.0, 3)
    poll.dispatch.assert_not_awaited()
    poll.client.aclose.assert_awaited_once_with()


async def test_cancelled_poll_closes_client_and_propagates_cancellation(poll: Poll) -> None:
    poll.client.fetch_issues.side_effect = asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await linear_sync._sync_once()

    poll.client.aclose.assert_awaited_once_with()
    poll.assign.assert_not_called()
    poll.dispatch.assert_not_awaited()
