"""Invariant: fleet_control never runs local control for a remote host (th_4d15783fb4dd).

``maintenance_github.fleet_control`` used to echo the requested ``host`` while always
calling ``_fleet_control_local`` -- a request aimed at another node silently scaled
this one. Unsupported remote targets are now refused before any dispatch.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock

import anyio
import anyio.to_thread
import dashboard_config
import pytest
from identity import Principal
from routers import fleet as fleet_router
from staff.actions import ActionContext
from staff.audit import reset_audit_store
from staff.maintenance import execute_maintenance, reset_maintenance_cooldowns
from staff.maintenance_policy import MaintenanceNotWiredError

from staff import maintenance_github

OWNER = Principal(id="owner", type="human", name="Owner", roles=["owner"], scopes=["staff.approve"])
CTX = ActionContext(thread_id="th-fleet-host", caller=OWNER)


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("STAFF_RUNS_DB", str(tmp_path / "staff_fleet_host.sqlite3"))
    monkeypatch.setenv("STAFF_RUNS_DIR", str(tmp_path))
    monkeypatch.setattr(dashboard_config, "HOSTNAME", "Desk-Hub")
    reset_audit_store()
    reset_maintenance_cooldowns()
    yield
    reset_audit_store()
    reset_maintenance_cooldowns()


@pytest.fixture
def local_control(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    mock = AsyncMock(return_value={"results": []})
    monkeypatch.setattr(fleet_router, "_fleet_control_local", mock)
    return mock


def in_worker(fn: Any, *args: Any) -> Any:
    async def main() -> Any:
        return await anyio.to_thread.run_sync(lambda: fn(*args))

    return anyio.run(main)


@pytest.mark.parametrize("host", ["node-b", "Other-Node", "10.0.0.5"])
def test_remote_host_is_refused_before_dispatch(local_control: AsyncMock, host: str) -> None:
    with pytest.raises(MaintenanceNotWiredError, match="remote"):
        in_worker(maintenance_github.fleet_control, "up", host)
    local_control.assert_not_awaited()


@pytest.mark.parametrize("host", ["local", "localhost", "LOCAL", "desk-hub", "Desk-Hub", ""])
def test_local_target_dispatches_exactly_once(local_control: AsyncMock, host: str) -> None:
    out = in_worker(maintenance_github.fleet_control, "stop", host)
    local_control.assert_awaited_once_with("all-down")
    assert out["fleet_action"] == "all-down"
    assert out["host"] == host


def test_execute_maintenance_classifies_remote_host_as_not_wired(local_control: AsyncMock) -> None:
    async def main() -> Any:
        return await anyio.to_thread.run_sync(
            lambda: execute_maintenance("maintenance.fleet_control", {"action": "up", "host": "node-b"}, CTX)
        )

    res = anyio.run(main)
    assert res.success is False
    assert res.failure_class == "not_wired"
    local_control.assert_not_awaited()
