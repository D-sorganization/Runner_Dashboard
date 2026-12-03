"""Fleet Job Board S6 (#2787): briefing wiring and coordination-api doc parity."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from coordination_fake_rm import FakeRM, board, install, session
from fastapi.testclient import TestClient
from routers import coordination as coordination_router

_REPO_ROOT = Path(__file__).resolve().parents[2]
_COORD_DOC = _REPO_ROOT / "docs" / "coordination-api.md"
_DOC_ROUTE = re.compile(r"^### `(GET|POST|DELETE) (/api/coordination/[^`]+)`", re.MULTILINE)


def _coordination_router_paths() -> set[str]:
    prefix = coordination_router.router.prefix
    out: set[str] = set()
    for route in coordination_router.router.routes:
        methods = getattr(route, "methods", None) or set()
        path = getattr(route, "path", "")
        if not path or not methods.intersection({"GET", "POST", "PUT", "PATCH", "DELETE"}):
            continue
        full = path if path.startswith(prefix) else f"{prefix}{path}"
        out.add(full)
    return out


def _documented_coordination_paths() -> set[str]:
    text = _COORD_DOC.read_text(encoding="utf-8")
    paths: set[str] = set()
    for _, path in _DOC_ROUTE.findall(text):
        paths.add(path.split("?", 1)[0].rstrip("/") or path)
    return paths


@pytest.fixture
def rm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from coordination_fake_rm import bot

    yield from install(tmp_path, monkeypatch, {"bot-token": bot("agent-codex")}, repos="Tools")


@pytest.fixture
def client(rm: FakeRM, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    from test_coordination_fail_closed_when_token_unset import open_tailnet_client  # noqa: PLC0415

    del rm
    return open_tailnet_client(monkeypatch)


@pytest.mark.unit
def test_briefing_lists_jobs_endpoints_and_hint(rm: FakeRM, client: TestClient) -> None:
    rm.respond("agent_communicate:list", board(session("s1", "Tools")))
    body = client.get("/api/coordination/briefing?repo=Tools&agent=codex").json()
    endpoints = body["endpoints"]
    assert "/api/coordination/jobs" in endpoints["jobs"]
    assert "/api/coordination/jobs/releases" in endpoints["jobs_releases"]
    hint = body["jobs_hint"]
    assert "/api/coordination/jobs" in hint
    assert "POST /api/coordination/jobs/claim" in hint


@pytest.mark.unit
def test_documented_coordination_routes_match_router() -> None:
    router_paths = _coordination_router_paths()
    doc_paths = _documented_coordination_paths()
    missing_from_docs = sorted(router_paths - doc_paths)
    extra_in_docs = sorted(doc_paths - router_paths)
    assert not missing_from_docs, f"coordination routes missing from docs/coordination-api.md: {missing_from_docs}"
    assert not extra_in_docs, f"coordination-api.md documents routes not on router: {extra_in_docs}"
