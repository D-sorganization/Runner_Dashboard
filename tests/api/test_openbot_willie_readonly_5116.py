"""openbot-willie is a read-only OpenBot principal: fleet.read + staff.read, no write scopes (#5116).

The willie-health/shadow routine gate failed for 17h with ``web ProtocolError`` because
``openbot-willie`` was absent from ``config/agent_principals.yml``: its bearer could not
clear ``fleet.read`` on ``GET /api/fleet/status`` (HTTP 403).
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import identity
import pytest
from agent_principal_defaults import merge_agent_principal_defaults
from fastapi.testclient import TestClient
from identity import principal_has_scope

_WILLIE = "openbot-willie"
_RAW_TOKEN = "svc_openbot_willie_readonly_5116"  # pragma: allowlist secret
_REMOTE = ("100.64.0.20", 53000)
_HUB_TOKEN = "hub-fleet-token-5116"  # pragma: allowlist secret
_XHR = {"X-Requested-With": "XMLHttpRequest"}
_REPO_DEFAULTS = Path(__file__).resolve().parents[2] / "config" / "agent_principals.yml"

# Every scope below is a write/control grant; a read-only principal must not hold any.
_WRITE_SCOPES = (
    "admin",
    "fleet.control",
    "fleet.maintain",
    "runners.control",
    "runners.scale",
    "priorities.write",
    "proposals.write",
    "coordination.write",
    "staff.write",
    "staff.dispatch",
    "staff.cancel",
    "staff.approve",
    "staff.admin",
    "staff.holds.write",
    "memory.write",
    "activity.write",
    "github.app_token",
)


@pytest.fixture
def willie_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """Provision openbot-willie from the repo defaults plus its agent token file."""
    assert _REPO_DEFAULTS.is_file(), "repo agent principal defaults must be present"

    id_dir = tmp_path / "identity"
    id_dir.mkdir(parents=True)
    tok_dir = id_dir / "agent-tokens"
    tok_dir.mkdir()
    (tok_dir / f"{_WILLIE}.token").write_text(_RAW_TOKEN + "\n", encoding="utf-8")

    monkeypatch.setenv("DASHBOARD_IDENTITY_DIR", str(id_dir))
    monkeypatch.setenv("DASHBOARD_AGENT_PRINCIPALS_FILE", str(_REPO_DEFAULTS))
    monkeypatch.setenv("HUB_FLEET_TOKEN", _HUB_TOKEN)
    monkeypatch.setenv("DASHBOARD_LOOPBACK_AUTH", "0")
    monkeypatch.setenv("STAFF_RUNS_DB", str(tmp_path / "runs.sqlite3"))
    monkeypatch.setenv("STAFF_ROLES_DIR", str(tmp_path / "roles"))
    monkeypatch.setenv("STAFF_DIRECTIVES_FILE", str(tmp_path / "directives.json"))

    identity.identity_manager.config_dir = id_dir
    identity.identity_manager.principals_path = id_dir / "principals.yml"
    identity.identity_manager.tokens_path = id_dir / "tokens.yml"
    identity.identity_manager.principals = {}
    identity.identity_manager.tokens = []
    identity.identity_manager.load_principals()
    identity.identity_manager.load_tokens()
    merge_agent_principal_defaults(identity.identity_manager)

    from staff import runner as runner_mod  # noqa: PLC0415
    from staff import store as store_mod  # noqa: PLC0415

    store_mod.reset_store()
    runner_mod.reset_runner()

    return {"willie": _RAW_TOKEN}


@pytest.fixture
def willie_client(willie_env: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """App client that exercises auth only: fleet collection and hub proxying are stubbed."""
    del willie_env  # fixture ordering: identity store is installed before the app is built
    import routers.fleet as fleet_router  # noqa: PLC0415

    async def _stub_serve_fleet_status(*args: Any, **kwargs: Any) -> dict[str, Any]:
        del args, kwargs
        return {"_stub": True}

    monkeypatch.setattr(fleet_router, "serve_fleet_status", _stub_serve_fleet_status)
    monkeypatch.setattr(fleet_router, "should_proxy_fleet_to_hub", lambda request: False)

    from server import app  # noqa: PLC0415

    with TestClient(app, raise_server_exceptions=False, client=_REMOTE) as client:
        yield client


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_willie_is_provisioned_read_only(willie_env: dict[str, str]) -> None:
    prin = identity.identity_manager.verify_token(willie_env["willie"])
    assert prin is not None and prin.id == _WILLIE
    # No role preset: an empty role list keeps the bot preset (coordination.write, staff.dispatch, ...)
    # from widening the grant beyond the two explicit read scopes.
    assert prin.roles == []
    assert sorted(prin.scopes) == ["fleet.read", "staff.read"]
    assert principal_has_scope(prin, "fleet.read")
    assert principal_has_scope(prin, "staff.read")
    for scope in _WRITE_SCOPES:
        assert not principal_has_scope(prin, scope), f"openbot-willie must not hold {scope}"


@pytest.mark.integration
def test_willie_reads_fleet_status(willie_client: TestClient, willie_env: dict[str, str]) -> None:
    resp = willie_client.get("/api/fleet/status", headers=_auth(willie_env["willie"]))
    assert resp.status_code == 200, resp.text


@pytest.mark.integration
@pytest.mark.parametrize(
    ("method", "path", "body", "required_scope"),
    [
        ("put", "/api/priorities/directives", {"directives": [{"text": "nope", "priority": 1}]}, "priorities.write"),
        ("put", "/api/staff/holds", {"holds": []}, "staff.holds.write"),
    ],
)
def test_willie_cannot_write(
    willie_client: TestClient,
    willie_env: dict[str, str],
    method: str,
    path: str,
    body: dict[str, Any],
    required_scope: str,
) -> None:
    headers = {**_XHR, **_auth(willie_env["willie"])}
    resp = getattr(willie_client, method)(path, json=body, headers=headers)
    assert resp.status_code == 403, resp.text
    detail = resp.json()["detail"]
    assert detail["required_scope"] == required_scope
    assert detail["principal"] == _WILLIE
