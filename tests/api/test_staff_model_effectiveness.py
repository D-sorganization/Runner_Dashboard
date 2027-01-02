"""GET /api/v1/staff/model-effectiveness (#5679): route exists and filters by since."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from routers import staff_outcomes
from staff.store import RunRecord, RunStore

from staff import model_effectiveness as me

URL = "/api/v1/staff/model-effectiveness"
_XHR = {"X-Requested-With": "XMLHttpRequest"}


def _run(run_id: str, **kw: Any) -> RunRecord:
    base: dict[str, Any] = {
        "id": run_id,
        "role": "r",
        "provider": "claude",
        "model": "opus-5",
        "machine": "Node",
        "repo": "Tools",
        "target_kind": "issue",
        "target_ref": "1",
        "prompt": "p",
        "status": "succeeded",
        "created_at": "2027-06-01T00:00:00Z",
        "input_tokens": 10,
        "output_tokens": 5,
    }
    return RunRecord(**{**base, **kw})


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> RunStore:
    s = RunStore(tmp_path / "runs.db")
    monkeypatch.setattr(staff_outcomes, "get_runner", lambda: SimpleNamespace(store=s, machine="Node"))
    monkeypatch.delenv(me.OPENBOT_USAGE_ENV, raising=False)
    monkeypatch.setattr(me, "quota_snapshots_from_sources", lambda **kw: [], raising=True)
    return s


@pytest.fixture
def client() -> TestClient:
    app = FastAPI()
    app.include_router(staff_outcomes.router, prefix="/api/v1/staff")
    return TestClient(app, raise_server_exceptions=False)


def test_model_effectiveness_route_returns_rows(store: RunStore, client: TestClient) -> None:
    store.create_run(_run("a"))
    store.create_run(_run("b", status="running"))
    resp = client.get(URL, headers=_XHR)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["machine"] == "Node"
    assert body["sources"] == ["staff-runs"]
    row = body["rows"][0]
    assert row["model"] == "opus-5"
    assert row["completion_rate"] == pytest.approx(1.0)


def test_model_effectiveness_route_applies_since_to_openbot_turns(
    store: RunStore, client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The route must pass ``since`` into the report, filtering OpenBot turns."""
    store.create_run(_run("a"))
    turns = tmp_path / "turns.jsonl"
    turns.write_text(
        '{"model": "stale-openbot", "completed": true, "timestamp": "2000-01-01T00:00:00Z"}\n',
        encoding="utf-8",
    )
    monkeypatch.setenv(me.OPENBOT_USAGE_ENV, str(turns))
    resp = client.get(f"{URL}?since=2027-01-01", headers=_XHR)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["since"] == "2027-01-01"
    models = {row["model"] for row in body["rows"]}
    assert "stale-openbot" not in models
    assert "openbot" not in body["sources"]


def test_model_effectiveness_invalid_openbot_file_is_handled_error(
    store: RunStore, client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.create_run(_run("a"))
    bad = tmp_path / "turns.jsonl"
    bad.write_text("{broken\n", encoding="utf-8")
    monkeypatch.setenv(me.OPENBOT_USAGE_ENV, str(bad))
    resp = client.get(URL, headers=_XHR)
    assert resp.status_code == 500, resp.text
    assert "turns.jsonl:1" in resp.text
