"""Security regressions for hub run-token and run-jwt minting (RM#2855)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from identity import Principal, TokenRecord, identity_manager, principal_has_scope
from server import app
from staff.fleet_run_mint_policy import audit_mint
from staff.github_run_env import StaffGithubToken
from staff.roles import RoleSpec
from staff.run_jwt_service import RunJwtCredential
from staff.store import RunRecord

_FLEET_SECRET = "fleet-hub-secret-scope-test"  # pragma: allowlist secret
_XHR = {"X-Requested-With": "XMLHttpRequest"}
_FAKE_GHS = "ghs_" + "S" * 40 + "_scoped"
_REPO_ROOT = Path(__file__).resolve().parents[2]


def test_committed_openapi_mint_requests_only_expose_run_id() -> None:
    """Regenerated contract must not publish caller-controlled principal_id (RM#2855)."""
    spec = json.loads((_REPO_ROOT / "frontend/src/lib/openapi.json").read_text(encoding="utf-8"))
    schemas = spec["components"]["schemas"]
    for name in ("RunJwtRequest", "FleetRunTokenRequest"):
        props = schemas[name]["properties"]
        assert "principal_id" not in props
        assert set(props) == {"run_id"}
        assert schemas[name]["required"] == ["run_id"]


def _role(repos: tuple[str, ...] = ("Runner_Dashboard",)) -> RoleSpec:
    return RoleSpec(
        name="maintenance",
        title="Maintenance",
        providers=("dummy",),
        permissions={"lease": False, "push_branch": True, "open_pr": False, "merge": False},
        repos=repos,
    )


@pytest.fixture
def hub_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Any]:
    monkeypatch.setenv("HUB_FLEET_TOKEN", _FLEET_SECRET)
    monkeypatch.setenv("MACHINE_ROLE", "hub")
    monkeypatch.setenv("RUN_JWT_SIGNING_KEY", "x" * 32)
    monkeypatch.setenv("STAFF_RUNS_DB", str(tmp_path / "runs.sqlite3"))
    monkeypatch.setenv("DASHBOARD_IDENTITY_DIR", str(tmp_path / "identity"))
    import dashboard_config

    dashboard_config.MACHINE_ROLE = "hub"

    id_dir = tmp_path / "identity"
    id_dir.mkdir()
    identity_manager.config_dir = id_dir
    identity_manager.principals_path = id_dir / "principals.yml"
    identity_manager.tokens_path = id_dir / "tokens.yml"
    identity_manager.principals = {
        "viewer-user": Principal(id="viewer-user", type="human", name="Viewer", roles=["viewer"]),
        "agent-claude": Principal(id="agent-claude", type="bot", name="Claude", roles=["bot"]),
        "agent-codex": Principal(id="agent-codex", type="bot", name="Codex", roles=["bot"]),
        "admin-user": Principal(id="admin-user", type="human", name="Admin", roles=["admin"]),
    }
    for pid, raw in (
        ("viewer-user", "viewer-raw"),
        ("agent-claude", "claude-shared-raw"),
        ("agent-codex", "codex-shared-raw"),
        ("admin-user", "admin-raw"),
    ):
        identity_manager.tokens.append(
            TokenRecord(
                token_hash=hashlib.sha256(raw.encode()).hexdigest(),
                principal_id=pid,
                created_at=0.0,
                name=pid,
            )
        )
    identity_manager.save_principals()
    identity_manager.save_tokens()

    from staff import runner as runner_mod
    from staff import store as store_mod
    from staff.runner import get_runner

    store_mod.reset_store()
    runner_mod.reset_runner()
    runner = get_runner()
    runner._roles_loader = lambda: {"maintenance": _role()}
    store = runner.store

    rec = RunRecord(
        id="run-scope-1",
        role="maintenance",
        provider="claude",
        model="default",
        machine="local",
        repo="Runner_Dashboard",
        target_kind="prompt",
        target_ref="",
        prompt="scope test",
        status="running",
        lease_id="staff-run-scope-1",
    )
    store.create_run(rec)

    return {"client": TestClient(app, raise_server_exceptions=False), "store": store}


def test_viewer_cannot_mint_run_jwt(hub_env: dict[str, Any]) -> None:
    resp = hub_env["client"].post(
        "/api/fleet/run-jwt",
        json={"run_id": "run-scope-1"},
        headers={"Authorization": "Bearer viewer-raw", "X-Fleet-Node": "node-c", **_XHR},
    )
    assert resp.status_code == 403


def test_viewer_cannot_mint_run_token(hub_env: dict[str, Any]) -> None:
    with patch("staff.fleet_run_token_service.assert_registered_fleet_node", return_value="node-c"):
        resp = hub_env["client"].post(
            "/api/fleet/run-token",
            json={"run_id": "run-scope-1"},
            headers={"Authorization": "Bearer viewer-raw", "X-Fleet-Node": "node-c", **_XHR},
        )
    assert resp.status_code == 403


def test_shared_token_cannot_mint_jwt_for_another_lease_principal(hub_env: dict[str, Any]) -> None:
    """agent-codex static token cannot mint for a run whose lease agent is claude."""
    with patch("staff.run_jwt_service.mint_run_jwt") as mint:
        resp = hub_env["client"].post(
            "/api/fleet/run-jwt",
            json={"run_id": "run-scope-1"},
            headers={"Authorization": "Bearer codex-shared-raw", "X-Fleet-Node": "node-c", **_XHR},
        )
    assert resp.status_code == 403
    mint.assert_not_called()


def test_fleet_peer_minted_jwt_uses_lease_principal_not_body(hub_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def fake_mint(_mgr, *, run_id, principal_id, caller_node):  # noqa: ANN001
        calls.append(principal_id)
        return RunJwtCredential(token="a.b.c", expires_at=9.0, jti="j1")

    monkeypatch.setattr("routers.run_jwt.mint_run_jwt", fake_mint)
    monkeypatch.setattr("staff.fleet_run_mint_policy.load_roles", lambda: {"maintenance": _role()})
    with patch("staff.fleet_run_token_service.assert_registered_fleet_node", return_value="node-c"):
        resp = hub_env["client"].post(
            "/api/fleet/run-jwt",
            json={"run_id": "run-scope-1"},
            headers={"Authorization": f"Bearer {_FLEET_SECRET}", "X-Fleet-Node": "node-c", **_XHR},
        )
    assert resp.status_code == 200
    assert calls == ["agent-claude"]


def test_admin_lease_principal_is_not_mintable(hub_env: dict[str, Any]) -> None:
    identity_manager.principals["agent-claude"] = Principal(
        id="agent-claude", type="bot", name="Claude", roles=["admin"]
    )
    identity_manager.save_principals()
    with patch("staff.fleet_run_token_service.assert_registered_fleet_node", return_value="node-c"):
        resp = hub_env["client"].post(
            "/api/fleet/run-jwt",
            json={"run_id": "run-scope-1"},
            headers={"Authorization": f"Bearer {_FLEET_SECRET}", "X-Fleet-Node": "node-c", **_XHR},
        )
    assert resp.status_code == 403


def test_repo_outside_role_list_is_403(hub_env: dict[str, Any]) -> None:
    hub_env["store"].update_run("run-scope-1", repo="Other_Repo")
    with patch("staff.fleet_run_token_service.assert_registered_fleet_node", return_value="node-c"):
        with patch("staff.fleet_run_mint_policy.load_roles", return_value={"maintenance": _role(repos=("Runner_Dashboard",))}):
            with patch("staff.fleet_run_token_service.load_roles", return_value={"maintenance": _role(repos=("Runner_Dashboard",))}):
                resp = hub_env["client"].post(
                    "/api/fleet/run-token",
                    json={"run_id": "run-scope-1"},
                    headers={"Authorization": f"Bearer {_FLEET_SECRET}", "X-Fleet-Node": "node-c", **_XHR},
                )
    assert resp.status_code == 403


def test_unknown_run_id_is_403(hub_env: dict[str, Any]) -> None:
    with patch("staff.fleet_run_token_service.assert_registered_fleet_node", return_value="node-c"):
        resp = hub_env["client"].post(
            "/api/fleet/run-jwt",
            json={"run_id": "run-missing"},
            headers={"Authorization": f"Bearer {_FLEET_SECRET}", "X-Fleet-Node": "node-c", **_XHR},
        )
    assert resp.status_code == 403


def test_expired_run_id_is_403(hub_env: dict[str, Any]) -> None:
    hub_env["store"].update_run("run-scope-1", status="succeeded")
    with patch("staff.fleet_run_token_service.assert_registered_fleet_node", return_value="node-c"):
        resp = hub_env["client"].post(
            "/api/fleet/run-token",
            json={"run_id": "run-scope-1"},
            headers={"Authorization": f"Bearer {_FLEET_SECRET}", "X-Fleet-Node": "node-c", **_XHR},
        )
    assert resp.status_code == 403


def test_fleet_peer_run_token_mints_with_derived_role_and_repo(hub_env: dict[str, Any]) -> None:
    fake = StaffGithubToken(token=_FAKE_GHS, expires_at=1_800_000_000.0, source="github_app")
    with patch("staff.fleet_run_token_service.assert_registered_fleet_node", return_value="node-c"):
        with patch("staff.fleet_run_mint_policy.load_roles", return_value={"maintenance": _role()}):
            with patch("staff.fleet_run_token_service.load_roles", return_value={"maintenance": _role()}):
                with patch("staff.fleet_run_token_service.mint_staff_run_github_token_local", return_value=fake) as mint:
                    resp = hub_env["client"].post(
                        "/api/fleet/run-token",
                        json={"run_id": "run-scope-1"},
                        headers={"Authorization": f"Bearer {_FLEET_SECRET}", "X-Fleet-Node": "node-c", **_XHR},
                    )
    assert resp.status_code == 200
    mint.assert_called_once()
    assert mint.call_args.args[0].name == "maintenance"


def test_fleet_peer_has_mint_scope() -> None:
    peer = Principal(id="fleet-peer", type="bot", name="Fleet Peer", roles=["fleet-peer"])
    assert principal_has_scope(peer, "fleet.run_credential.mint")


# --- RM#2855 F-01/F-02: lease binding, role repo scope on both mint routes, audit hygiene ---

_PEER_HEADERS = {"Authorization": f"Bearer {_FLEET_SECRET}", "X-Fleet-Node": "node-c", **_XHR}
_MINT_ROUTES = ("/api/fleet/run-jwt", "/api/fleet/run-token")


def _post_mint(hub_env: dict[str, Any], route: str, body: dict[str, Any], headers: dict[str, str]) -> Any:
    fake_gh = StaffGithubToken(token=_FAKE_GHS, expires_at=1_800_000_000.0, source="github_app")
    fake_jwt = RunJwtCredential(token="a.b.c", expires_at=9.0, jti="j1")
    with (
        patch("staff.fleet_run_token_service.assert_registered_fleet_node", return_value="node-c"),
        patch("staff.fleet_run_token_service.mint_staff_run_github_token_local", return_value=fake_gh) as gh_mint,
        patch("routers.run_jwt.mint_run_jwt", return_value=fake_jwt) as jwt_mint,
    ):
        resp = hub_env["client"].post(route, json=body, headers=headers)
    return resp, gh_mint, jwt_mint


@pytest.mark.parametrize("route", _MINT_ROUTES)
def test_unauthenticated_cannot_mint(hub_env: dict[str, Any], route: str) -> None:
    resp, gh_mint, jwt_mint = _post_mint(hub_env, route, {"run_id": "run-scope-1"}, {"X-Fleet-Node": "node-c", **_XHR})
    assert resp.status_code in (401, 403)
    gh_mint.assert_not_called()
    jwt_mint.assert_not_called()


@pytest.mark.parametrize("route", _MINT_ROUTES)
def test_missing_run_lease_is_403(hub_env: dict[str, Any], route: str) -> None:
    hub_env["store"].update_run("run-scope-1", lease_id="")
    resp, gh_mint, jwt_mint = _post_mint(hub_env, route, {"run_id": "run-scope-1"}, _PEER_HEADERS)
    assert resp.status_code == 403
    gh_mint.assert_not_called()
    jwt_mint.assert_not_called()


@pytest.mark.parametrize("route", _MINT_ROUTES)
def test_lease_bound_to_another_run_is_403(hub_env: dict[str, Any], route: str) -> None:
    hub_env["store"].update_run("run-scope-1", lease_id="staff-run-other")
    resp, gh_mint, jwt_mint = _post_mint(hub_env, route, {"run_id": "run-scope-1"}, _PEER_HEADERS)
    assert resp.status_code == 403
    gh_mint.assert_not_called()
    jwt_mint.assert_not_called()


@pytest.mark.parametrize("route", _MINT_ROUTES)
def test_run_repo_outside_role_list_is_403_on_both_routes(hub_env: dict[str, Any], route: str) -> None:
    hub_env["store"].update_run("run-scope-1", repo="Other_Repo")
    with patch("staff.fleet_run_mint_policy.load_roles", return_value={"maintenance": _role()}):
        resp, gh_mint, jwt_mint = _post_mint(hub_env, route, {"run_id": "run-scope-1"}, _PEER_HEADERS)
    assert resp.status_code == 403
    gh_mint.assert_not_called()
    jwt_mint.assert_not_called()


@pytest.mark.parametrize("route", _MINT_ROUTES)
def test_role_without_repo_list_is_403(hub_env: dict[str, Any], route: str) -> None:
    with patch("staff.fleet_run_mint_policy.load_roles", return_value={"maintenance": _role(repos=())}):
        resp, gh_mint, jwt_mint = _post_mint(hub_env, route, {"run_id": "run-scope-1"}, _PEER_HEADERS)
    assert resp.status_code == 403
    gh_mint.assert_not_called()
    jwt_mint.assert_not_called()


@pytest.mark.parametrize("route", _MINT_ROUTES)
def test_admin_lease_principal_is_never_mintable(hub_env: dict[str, Any], route: str) -> None:
    identity_manager.principals["agent-claude"] = Principal(
        id="agent-claude", type="bot", name="Claude", roles=["admin"]
    )
    with patch("staff.fleet_run_mint_policy.load_roles", return_value={"maintenance": _role()}):
        resp, gh_mint, jwt_mint = _post_mint(hub_env, route, {"run_id": "run-scope-1"}, _PEER_HEADERS)
    assert resp.status_code == 403
    gh_mint.assert_not_called()
    jwt_mint.assert_not_called()


def test_caller_chosen_principal_in_body_is_ignored(hub_env: dict[str, Any]) -> None:
    with patch("staff.fleet_run_mint_policy.load_roles", return_value={"maintenance": _role()}):
        resp, _gh, jwt_mint = _post_mint(
            hub_env, "/api/fleet/run-jwt", {"run_id": "run-scope-1", "principal_id": "admin-user"}, _PEER_HEADERS
        )
    assert resp.status_code == 200
    assert jwt_mint.call_args.kwargs["principal_id"] == "agent-claude"


@pytest.mark.parametrize("route", _MINT_ROUTES)
def test_mint_audit_log_never_contains_raw_token(
    hub_env: dict[str, Any], route: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO", logger="dashboard.staff.fleet_run_mint")
    with patch("staff.fleet_run_mint_policy.load_roles", return_value={"maintenance": _role()}):
        with patch("staff.fleet_run_token_service.load_roles", return_value={"maintenance": _role()}):
            resp, _gh, _jwt = _post_mint(hub_env, route, {"run_id": "run-scope-1"}, _PEER_HEADERS)
    assert resp.status_code == 200
    text = caplog.text
    assert "run_id=run-scope-1" in text
    assert _FAKE_GHS not in text
    assert "a.b.c" not in text
    assert _FLEET_SECRET not in text


# --- RM#2855 follow-up (named in RD#5158): bind the presented fleet node to the run's machine ---


@pytest.mark.parametrize("route", _MINT_ROUTES)
def test_foreign_caller_node_cannot_mint_for_a_spoke_run(hub_env: dict[str, Any], route: str) -> None:
    """A mint-scoped caller presenting another registered node gets 403, no mint."""
    hub_env["store"].update_run("run-scope-1", machine="node-d")
    with patch("staff.fleet_run_mint_policy.load_roles", return_value={"maintenance": _role()}):
        with patch("staff.fleet_run_token_service.load_roles", return_value={"maintenance": _role()}):
            resp, gh_mint, jwt_mint = _post_mint(hub_env, route, {"run_id": "run-scope-1"}, _PEER_HEADERS)
    assert resp.status_code == 403
    gh_mint.assert_not_called()
    jwt_mint.assert_not_called()


@pytest.mark.parametrize("route", _MINT_ROUTES)
def test_matching_caller_node_mints_for_a_spoke_run(hub_env: dict[str, Any], route: str) -> None:
    hub_env["store"].update_run("run-scope-1", machine="node-c")
    with patch("staff.fleet_run_mint_policy.load_roles", return_value={"maintenance": _role()}):
        with patch("staff.fleet_run_token_service.load_roles", return_value={"maintenance": _role()}):
            resp, gh_mint, jwt_mint = _post_mint(hub_env, route, {"run_id": "run-scope-1"}, _PEER_HEADERS)
    assert resp.status_code == 200
    assert (gh_mint.called, jwt_mint.called) in ((True, False), (False, True))


@pytest.mark.parametrize("route", _MINT_ROUTES)
def test_spoke_run_mint_without_node_header_is_403(hub_env: dict[str, Any], route: str) -> None:
    hub_env["store"].update_run("run-scope-1", machine="node-c")
    headers = {"Authorization": f"Bearer {_FLEET_SECRET}", **_XHR}
    with patch("staff.fleet_run_mint_policy.load_roles", return_value={"maintenance": _role()}):
        with patch("staff.fleet_run_token_service.load_roles", return_value={"maintenance": _role()}):
            resp, gh_mint, jwt_mint = _post_mint(hub_env, route, {"run_id": "run-scope-1"}, headers)
    assert resp.status_code == 403
    gh_mint.assert_not_called()
    jwt_mint.assert_not_called()


@pytest.mark.parametrize("route", _MINT_ROUTES)
def test_node_name_aliases_bind_by_canonical_token(hub_env: dict[str, Any], route: str) -> None:
    """Registry token normalization ('Node_C' == 'node-c') must not break the binding."""
    hub_env["store"].update_run("run-scope-1", machine="Node_C")
    with patch("staff.fleet_run_mint_policy.load_roles", return_value={"maintenance": _role()}):
        with patch("staff.fleet_run_token_service.load_roles", return_value={"maintenance": _role()}):
            resp, _gh, _jwt = _post_mint(hub_env, route, {"run_id": "run-scope-1"}, _PEER_HEADERS)
    assert resp.status_code == 200


@pytest.mark.parametrize("route", _MINT_ROUTES)
def test_malformed_caller_node_is_403_for_a_spoke_run(hub_env: dict[str, Any], route: str) -> None:
    hub_env["store"].update_run("run-scope-1", machine="node-c")
    headers = {"Authorization": f"Bearer {_FLEET_SECRET}", "X-Fleet-Node": "../../etc", **_XHR}
    with patch("staff.fleet_run_mint_policy.load_roles", return_value={"maintenance": _role()}):
        with patch("staff.fleet_run_token_service.load_roles", return_value={"maintenance": _role()}):
            resp, gh_mint, jwt_mint = _post_mint(hub_env, route, {"run_id": "run-scope-1"}, headers)
    assert resp.status_code == 403
    gh_mint.assert_not_called()
    jwt_mint.assert_not_called()


def test_hub_local_runs_are_exempt_from_node_binding(hub_env: dict[str, Any]) -> None:
    """machine='local' runs (minted hub-side, never via a spoke) keep minting (RD#5158 contract)."""
    assert hub_env["store"].get_run("run-scope-1") is not None
    with patch("staff.fleet_run_mint_policy.load_roles", return_value={"maintenance": _role()}):
        with patch("staff.fleet_run_token_service.load_roles", return_value={"maintenance": _role()}):
            resp, _gh, jwt_mint = _post_mint(hub_env, "/api/fleet/run-jwt", {"run_id": "run-scope-1"}, _PEER_HEADERS)
    assert resp.status_code == 200
    jwt_mint.assert_called_once()


# --- RM#2855 F-02 follow-up: per-mint audit log records principal, run_id, and repos (never token) ---


@pytest.mark.parametrize("route", _MINT_ROUTES)
def test_mint_audit_log_includes_principal_run_id_and_repos(
    hub_env: dict[str, Any], route: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Each successful mint emits one audit line naming principal, run_id, and repos, never secrets."""
    caplog.set_level("INFO", logger="dashboard.staff.fleet_run_mint")
    with patch("staff.fleet_run_mint_policy.load_roles", return_value={"maintenance": _role()}):
        with patch("staff.fleet_run_token_service.load_roles", return_value={"maintenance": _role()}):
            resp, _gh, _jwt = _post_mint(hub_env, route, {"run_id": "run-scope-1"}, _PEER_HEADERS)
    assert resp.status_code == 200
    mint_records = [r.getMessage() for r in caplog.records if "fleet run credential mint" in r.getMessage()]
    assert len(mint_records) == 1
    line = mint_records[0]
    assert "run_id=run-scope-1" in line
    assert "principal=agent-claude" in line
    assert "repos=Runner_Dashboard" in line
    assert _FAKE_GHS not in line
    assert "a.b.c" not in line
    assert _FLEET_SECRET not in line


@pytest.mark.parametrize("route", _MINT_ROUTES)
def test_mint_audit_log_records_only_the_runs_minted_repo(
    hub_env: dict[str, Any], route: str, caplog: pytest.LogCaptureFixture
) -> None:
    """When a role allows multiple repos, the audit line logs the run's minted repo, not the whole role list."""
    multi_role = _role(repos=("Runner_Dashboard", "Repository_Management"))
    hub_env["store"].update_run("run-scope-1", repo="Repository_Management")
    caplog.set_level("INFO", logger="dashboard.staff.fleet_run_mint")
    with patch("staff.fleet_run_mint_policy.load_roles", return_value={"maintenance": multi_role}):
        with patch("staff.fleet_run_token_service.load_roles", return_value={"maintenance": multi_role}):
            resp, _gh, _jwt = _post_mint(hub_env, route, {"run_id": "run-scope-1"}, _PEER_HEADERS)
    assert resp.status_code == 200
    assert "repos=Repository_Management" in caplog.text
    assert "Runner_Dashboard" not in caplog.text


@pytest.mark.parametrize("route", _MINT_ROUTES)
def test_denied_mint_emits_no_audit_mint_line(
    hub_env: dict[str, Any], route: str, caplog: pytest.LogCaptureFixture
) -> None:
    """A 403 refusal before minting must not emit a successful mint audit line."""
    caplog.set_level("INFO", logger="dashboard.staff.fleet_run_mint")
    with patch("staff.fleet_run_mint_policy.load_roles", return_value={"maintenance": _role(repos=("Other_Repo",))}):
        with patch(
            "staff.fleet_run_token_service.load_roles", return_value={"maintenance": _role(repos=("Other_Repo",))}
        ):
            resp, _gh, _jwt = _post_mint(hub_env, route, {"run_id": "run-scope-1"}, _PEER_HEADERS)
    assert resp.status_code == 403
    assert "fleet run credential mint" not in caplog.text


def test_audit_mint_formats_multiple_repositories(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("INFO", logger="dashboard.staff.fleet_run_mint")
    audit_mint(
        kind="github",
        run_id="run-multi-1",
        principal_id="agent-claude",
        caller_id="fleet-peer",
        repositories=["Runner_Dashboard", "Repository_Management"],
    )
    assert (
        "fleet run credential mint kind=github run_id=run-multi-1 principal=agent-claude "
        "caller=fleet-peer repos=Runner_Dashboard,Repository_Management"
    ) in caplog.text


@pytest.mark.parametrize(
    ("kwargs", "exc_type", "match"),
    [
        (
            {
                "kind": "github",
                "run_id": "run-1",
                "principal_id": "agent-claude",
                "caller_id": "fleet-peer",
                "repositories": "Runner_Dashboard",
            },
            TypeError,
            "repositories must be a sequence",
        ),
        (
            {
                "kind": "github",
                "run_id": "run-1",
                "principal_id": "agent-claude",
                "caller_id": "fleet-peer",
                "repositories": [],
            },
            ValueError,
            "repositories must be non-empty",
        ),
        (
            {
                "kind": "github",
                "run_id": "run-1",
                "principal_id": "agent-claude",
                "caller_id": "fleet-peer",
                "repositories": [""],
            },
            ValueError,
            "repository must be a non-empty str",
        ),
        (
            {
                "kind": "github",
                "run_id": "run-1",
                "principal_id": "agent-claude",
                "caller_id": "fleet-peer",
                "repositories": [True],
            },
            TypeError,
            "repository must be a non-empty str",
        ),
        (
            {
                "kind": "github",
                "run_id": "run-1",
                "principal_id": "agent-claude",
                "caller_id": "fleet-peer",
                "repositories": ["Runner_Dashboard\nforged=1"],
            },
            ValueError,
            "must not contain line breaks",
        ),
        (
            {
                "kind": "github",
                "run_id": True,
                "principal_id": "agent-claude",
                "caller_id": "fleet-peer",
                "repositories": ["Runner_Dashboard"],
            },
            TypeError,
            "run_id must be a non-empty str",
        ),
        (
            {
                "kind": "github",
                "run_id": "run-1",
                "principal_id": float("nan"),
                "caller_id": "fleet-peer",
                "repositories": ["Runner_Dashboard"],
            },
            TypeError,
            "principal_id must be a non-empty str",
        ),
        (
            {
                "kind": "github",
                "run_id": "run-1",
                "principal_id": "agent-claude\r\nforged",
                "caller_id": "fleet-peer",
                "repositories": ["Runner_Dashboard"],
            },
            ValueError,
            "must not contain line breaks",
        ),
    ],
)
def test_audit_mint_rejects_invalid_boundary_inputs(
    kwargs: dict[str, Any], exc_type: type[Exception], match: str
) -> None:
    """Design-by-Contract boundary validation on audit_mint (bool/NaN/bare-str/empty/newline)."""
    with pytest.raises(exc_type, match=match):
        audit_mint(**kwargs)
