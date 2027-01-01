"""``library.verify`` authorizes POST /api/v1/library/verify and nothing else (#5314)."""

from __future__ import annotations

import secrets
import sqlite3
from pathlib import Path

import identity
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from library.db import init_library_db, library_db_path
from library.sources import add_source
from routers import library as routes

from staff import tokens

pytestmark = pytest.mark.unit

_VERIFY = "/api/v1/library/verify"


class ScopedApi:
    """Library API over a throwaway identity store; bearers are minted per test."""

    def __init__(self, manager: identity.IdentityManager) -> None:
        app = FastAPI()
        app.include_router(routes.router)
        self._manager = manager
        self.http = TestClient(app)

    def bearer(self, *scopes: str) -> dict[str, str]:
        principal_id = "ci-" + "-".join(scopes or ("unscoped",))
        self._manager.principals[principal_id] = identity.Principal(
            id=principal_id, type="bot", name=principal_id, scopes=list(scopes)
        )
        return {"Authorization": "Bearer " + self._manager.mint_service_token(principal_id, "test")}


@pytest.fixture
def api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ScopedApi:
    manager = identity.IdentityManager(tmp_path / "identity")
    monkeypatch.setattr(identity, "identity_manager", manager)
    monkeypatch.setattr(tokens, "identity_manager", manager)
    monkeypatch.setattr(tokens, "_active_run_tokens", {})
    monkeypatch.setattr(identity, "_loopback_auth_enabled", lambda: False)
    monkeypatch.setattr(routes, "loopback_fallback_allowed", lambda _request: False)
    monkeypatch.setenv("HUB_FLEET_TOKEN", secrets.token_urlsafe(32))
    monkeypatch.delenv("STAFF_RUN_ID", raising=False)
    monkeypatch.setenv("LIBRARY_DATA_DIR", str(tmp_path / "library"))
    monkeypatch.setattr("dashboard_config.HOSTNAME", "desk")
    monkeypatch.setattr("dashboard_config.FLEET_NODES", {})
    db = init_library_db(library_db_path())
    root = tmp_path / "shared"
    root.mkdir()
    add_source(db, source_id="shared", label="shared", root_path=root, shared=True)
    digest = "1" * 64
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO works(id,sha256,title,format) VALUES(1,?,'shared','txt')", (digest,))
        conn.execute(
            "INSERT INTO files(work_id,source_id,rel_path,mtime,size,sha256,source_root) VALUES(1,?,?,0,20,?,?)",
            ("shared", "a.txt", digest, str(root)),
        )
        conn.execute(
            "INSERT INTO passages(id,work_id,page_start,page_end,text,token_estimate) VALUES(1,1,1,1,?,4)",
            ("Evidence shared retrieval material",),
        )
    monkeypatch.setattr(routes, "_db_override", db)
    return ScopedApi(manager)


def test_verify_scope_alone_runs_the_gate_check(api: ScopedApi) -> None:
    claim = f'"Evidence shared retrieval material" [ref:desk:shared:w1:p1#sha256={"1" * 8}:p.1-1]'
    response = api.http.post(_VERIFY, json={"content": claim}, headers=api.bearer("library.verify"))
    assert response.status_code == 200, response.text
    assert response.json()["verified"] is True


def test_verify_scope_supports_the_gates_repo_argument(
    api: ScopedApi, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gate sends ``--repo``, so the scope must not be forced into shared_only mode (422)."""
    monkeypatch.setattr("routers.library_verify.verification_repo_root", lambda _repo: tmp_path)
    response = api.http.post(
        _VERIFY, json={"content": "no citations", "repo": "Runner_Dashboard"}, headers=api.bearer("library.verify")
    )
    assert response.status_code == 200, response.text


@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", "/verify?cite=x"),
        ("GET", "/search?q=Evidence"),
        ("GET", "/fetch?source_id=shared&work_id=1&page=1"),
        ("GET", "/sources"),
        ("GET", "/sources/verify"),
        ("GET", "/stats"),
        ("GET", "/works/1"),
        ("GET", "/browse"),
        ("GET", "/submissions"),
        ("POST", "/submissions"),
        ("POST", "/sources"),
        ("PATCH", "/sources/shared"),
        ("DELETE", "/sources/shared"),
        ("POST", "/sources/shared/reindex"),
        ("GET", "/intake"),
        ("POST", "/intake"),
        ("POST", "/intake/1/promote"),
    ],
)
def test_verify_scope_is_refused_on_every_other_library_route(api: ScopedApi, method: str, path: str) -> None:
    response = api.http.request(method, "/api/v1/library" + path, json={}, headers=api.bearer("library.verify"))
    assert response.status_code == 403, response.text


@pytest.mark.parametrize("scopes", [(), ("staff.read",), ("memory.read", "coordination.write")])
def test_token_without_the_scope_is_forbidden(api: ScopedApi, scopes: tuple[str, ...]) -> None:
    response = api.http.post(_VERIFY, json={"content": "x"}, headers=api.bearer(*scopes))
    assert response.status_code == 403, response.text


def test_verify_scope_does_not_lift_the_library_read_run_binding(api: ScopedApi) -> None:
    """A library.read holder still needs its active run, even when it also holds library.verify."""
    headers = api.bearer("library.read", "library.verify")
    assert api.http.post(_VERIFY, json={"content": "x"}, headers=headers).status_code == 403


def test_missing_or_unknown_bearer_is_unauthenticated(api: ScopedApi) -> None:
    assert api.http.post(_VERIFY, json={"content": "x"}).status_code == 401
    unknown = {"Authorization": "Bearer " + secrets.token_urlsafe(8)}
    assert api.http.post(_VERIFY, json={"content": "x"}, headers=unknown).status_code == 401


def test_no_role_preset_silently_gains_the_scope() -> None:
    holders = {
        role
        for role in identity.SCOPE_PRESETS
        if identity.principal_has_scope(
            identity.Principal(id=role, type="bot", name=role, roles=[role]), "library.verify"
        )
    }
    assert holders == {"admin"}
