from __future__ import annotations

import os
import sys
from collections.abc import Generator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from tests.api.fleet_test_auth import fleet_read_headers

_BACKEND = Path(__file__).resolve().parents[1] / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

os.environ.setdefault("DASHBOARD_API_KEY", "test-key")

import server  # noqa: E402
from identity import Principal  # noqa: E402
from queue_cleanup import StaleRun  # noqa: E402


@pytest.fixture
def fleet_headers(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    return fleet_read_headers(monkeypatch)


@pytest.fixture
def client(mock_auth: Any, fleet_headers: dict[str, str]) -> TestClient:  # noqa: ARG001
    return TestClient(server.app, headers=fleet_headers)


@pytest.fixture
def mock_find_stale_runs() -> Generator[AsyncMock, None, None]:
    with patch("routers.queue.find_stale_runs", new_callable=AsyncMock) as mock:
        yield mock


@pytest.fixture
def mock_purge_stale_runs() -> Generator[AsyncMock, None, None]:
    with patch("routers.queue.purge_stale_runs", new_callable=AsyncMock) as mock:
        yield mock


@pytest.fixture
def mock_cache_delete() -> Generator[MagicMock, None, None]:
    with patch("routers.queue.cache_delete") as mock:
        yield mock


class TestGetStaleQueue:
    """Tests for GET /api/queue/stale."""

    def test_get_stale_queue_success(
        self,
        client: TestClient,
        mock_find_stale_runs: AsyncMock,
    ) -> None:
        mock_find_stale_runs.return_value = [
            StaleRun(
                repo="test-repo",
                run_id=123,
                workflow="Build",
                branch="patch-1",
                created_at="2026-05-22T10:00:00Z",
                age_minutes=120,
                reason="abandoned-agent-run",
                safe_to_cancel=True,
                url="https://github.com/D-sorganization/test-repo/actions/runs/123",
            )
        ]

        response = client.get("/api/queue/stale")
        assert response.status_code == 200
        data = response.json()
        assert data["stale_count"] == 1
        assert len(data["runs"]) == 1
        run = data["runs"][0]
        assert run["repo"] == "test-repo"
        assert run["run_id"] == 123
        assert run["reason"] == "abandoned-agent-run"
        assert run["safe_to_cancel"] is True
        assert "url" in run

    def test_get_stale_queue_parameters(
        self,
        client: TestClient,
        mock_find_stale_runs: AsyncMock,
    ) -> None:
        mock_find_stale_runs.return_value = []

        response = client.get("/api/queue/stale?min_age_minutes=90&repo=test-repo&reason=abandoned-agent-run")
        assert response.status_code == 200
        mock_find_stale_runs.assert_called_once_with(
            org="D-sorganization",
            min_age_minutes=90,
            repo="test-repo",
            reason="abandoned-agent-run",
        )

    def test_get_stale_queue_invalid_repo(
        self,
        client: TestClient,
    ) -> None:
        response = client.get("/api/queue/stale?repo=invalid/repo/format")
        assert response.status_code == 422

    def test_get_stale_queue_error_handling(
        self,
        client: TestClient,
        mock_find_stale_runs: AsyncMock,
    ) -> None:
        mock_find_stale_runs.side_effect = RuntimeError("GH Connection Error")

        response = client.get("/api/queue/stale")
        assert response.status_code == 502
        assert "GH Connection Error" in response.json()["detail"]["detail"]


class TestPurgeStaleQueue:
    """Tests for POST /api/queue/purge-stale."""

    def test_purge_stale_queue_authorization(
        self,
        make_authed_client: Any,
        fleet_headers: dict[str, str],
        mock_purge_stale_runs: AsyncMock,
    ) -> None:
        mock_purge_stale_runs.return_value = {
            "org": "D-sorganization",
            "min_age_minutes": 60,
            "dry_run": True,
            "stale_count": 0,
            "cancelled_count": 0,
            "errors": [],
            "runs": [],
        }

        # 1. Admin should be authorized
        admin = Principal(id="test-admin", type="bot", name="Test Admin", roles=["admin"])
        client = make_authed_client(admin)
        client.headers.update(fleet_headers)
        response = client.post("/api/queue/purge-stale", headers={"X-Requested-With": "XMLHttpRequest"})
        assert response.status_code == 200

        # 2. Operator should be authorized
        operator = Principal(id="test-operator", type="bot", name="Test Operator", roles=["operator"])
        client = make_authed_client(operator)
        client.headers.update(fleet_headers)
        response = client.post("/api/queue/purge-stale", headers={"X-Requested-With": "XMLHttpRequest"})
        assert response.status_code == 200

        # 3. Viewer should be forbidden (403)
        viewer = Principal(id="test-viewer", type="bot", name="Test Viewer", roles=["viewer"])
        client = make_authed_client(viewer)
        client.headers.update(fleet_headers)
        response = client.post("/api/queue/purge-stale", headers={"X-Requested-With": "XMLHttpRequest"})
        assert response.status_code == 403

        # 4. Unauthenticated should be unauthorized (401)
        server.app.dependency_overrides.clear()
        client_unauth = TestClient(server.app)
        response = client_unauth.post("/api/queue/purge-stale", headers={"X-Requested-With": "XMLHttpRequest"})
        assert response.status_code == 401

    def test_purge_stale_queue_dry_run_default(
        self,
        client: TestClient,
        mock_purge_stale_runs: AsyncMock,
    ) -> None:
        mock_purge_stale_runs.return_value = {"dry_run": True}

        response = client.post("/api/queue/purge-stale", headers={"X-Requested-With": "XMLHttpRequest"})
        assert response.status_code == 200
        mock_purge_stale_runs.assert_called_once_with(
            "D-sorganization",
            min_age_minutes=60,
            dry_run=True,
            superseded_only=True,
            repo=None,
            workflow=None,
            reason=None,
            safe_only=True,
            max_count=None,
        )

    def test_purge_stale_queue_parameters_query(
        self,
        client: TestClient,
        mock_purge_stale_runs: AsyncMock,
    ) -> None:
        mock_purge_stale_runs.return_value = {"dry_run": False}

        response = client.post(
            "/api/queue/purge-stale?min_age_minutes=45&repo=test-repo&reason=abandoned-agent-run&dry_run=false",
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        assert response.status_code == 200
        mock_purge_stale_runs.assert_called_once_with(
            "D-sorganization",
            min_age_minutes=45,
            dry_run=False,
            superseded_only=True,
            repo="test-repo",
            workflow=None,
            reason="abandoned-agent-run",
            safe_only=True,
            max_count=None,
        )

    def test_purge_stale_queue_parameters_body(
        self,
        client: TestClient,
        mock_purge_stale_runs: AsyncMock,
    ) -> None:
        mock_purge_stale_runs.return_value = {"dry_run": False}

        response = client.post(
            "/api/queue/purge-stale",
            json={
                "min_age_minutes": 30,
                "repo": "test-repo",
                "reason": "stale-feature-branch",
                "dry_run": False,
            },
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        assert response.status_code == 200
        mock_purge_stale_runs.assert_called_once_with(
            "D-sorganization",
            min_age_minutes=30,
            repo="test-repo",
            reason="stale-feature-branch",
            dry_run=False,
            superseded_only=True,
            workflow=None,
            safe_only=True,
            max_count=None,
        )

    def test_purge_stale_queue_cache_invalidation_on_purge(
        self,
        client: TestClient,
        mock_purge_stale_runs: AsyncMock,
        mock_cache_delete: MagicMock,
    ) -> None:
        mock_purge_stale_runs.return_value = {
            "dry_run": False,
            "cancelled_count": 5,
        }

        response = client.post(
            "/api/queue/purge-stale?dry_run=false",
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        assert response.status_code == 200
        assert mock_cache_delete.call_count == 3
        mock_cache_delete.assert_any_call("queue")
        mock_cache_delete.assert_any_call("queue:stale")
        mock_cache_delete.assert_any_call("diagnose")

    def test_purge_stale_queue_no_cache_invalidation_on_dry_run(
        self,
        client: TestClient,
        mock_purge_stale_runs: AsyncMock,
        mock_cache_delete: MagicMock,
    ) -> None:
        mock_purge_stale_runs.return_value = {
            "dry_run": True,
            "cancelled_count": 5,
        }

        response = client.post(
            "/api/queue/purge-stale?dry_run=true",
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        assert response.status_code == 200
        mock_cache_delete.assert_not_called()

    def test_purge_stale_queue_invalid_repo(
        self,
        client: TestClient,
    ) -> None:
        response = client.post(
            "/api/queue/purge-stale?repo=invalid/repo/format",
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        assert response.status_code == 422

    def test_purge_stale_queue_error_handling(
        self,
        client: TestClient,
        mock_purge_stale_runs: AsyncMock,
    ) -> None:
        mock_purge_stale_runs.side_effect = RuntimeError("Failed to cancel")

        response = client.post("/api/queue/purge-stale", headers={"X-Requested-With": "XMLHttpRequest"})
        assert response.status_code == 502
        assert "Failed to purge stale runs: Failed to cancel" in response.json()["detail"]["detail"]


class TestQueueDiagnoseProvisioning:
    """Diagnose endpoint carries the recomputed public-heavy verdict (#3995)."""

    def _diagnose(self, client: TestClient, runners: list[dict[str, Any]]) -> Any:
        sampled = [
            {
                "repo": "r",
                "run_id": 1,
                "workflow": "w",
                "job": "j",
                "target": "self-hosted (d-sorg-fleet)",
                "labels": ["d-sorg-fleet-public-heavy"],
                "runner_group_name": None,
                "html_url": "",
            }
        ]
        with (
            patch("routers.queue_diagnostics.cache_get", return_value=None),
            patch("routers.queue_diagnostics.cache_set"),
            patch("routers.queue_diagnostics._queue_impl", new_callable=AsyncMock) as queue_mock,
            patch("routers.queue_diagnostics.fetch_org_runners", new_callable=AsyncMock) as runners_mock,
            patch("routers.queue_diagnostics._sample_queued_jobs", new_callable=AsyncMock) as sample_mock,
            patch("routers.queue_diagnostics._fetch_runner_groups_payload", new_callable=AsyncMock) as groups_mock,
            patch("routers.queue_diagnostics.build_wait_reason_classification", return_value=None),
        ):
            queue_mock.return_value = {"queued": [], "in_progress": [], "queued_jobs_count": 1}
            runners_mock.return_value = {"total_count": len(runners), "runners": runners}
            sample_mock.return_value = (sampled, [])
            groups_mock.return_value = ({}, [])
            return client.get("/api/queue/diagnose")

    def test_diagnose_starved_when_demand_without_online_runner(self, client: TestClient) -> None:
        response = self._diagnose(client, [])
        assert response.status_code == 200
        policy = response.json()["workflow_label_policy"]
        assert policy["provisioning_verdict"] == "starved"
        assert policy["queued_jobs_requiring_label"] == 1
        assert policy["online_runners_with_label"] == 0

    def test_diagnose_malformed_runner_surfaces_under_errors(self, client: TestClient) -> None:
        response = self._diagnose(client, [{"status": "online", "labels": [1]}])
        assert response.status_code == 200
        data = response.json()
        assert data["workflow_label_policy"]["provisioning_verdict"] is None
        assert "label" in data["errors"]["provisioning"]
