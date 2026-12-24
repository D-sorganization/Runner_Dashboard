"""Runner provisioning supplies the consistency gate's fleet bearer (#5314).

``fleetctl`` authenticates only from ``FLEET_API_TOKEN`` in the job environment,
so provisioning must hand every ``actions.runner.*`` unit an ``EnvironmentFile``
and refuse to finish unless both gate endpoints accept the credential.
"""

from __future__ import annotations

import os
import subprocess
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

DEPLOY = Path(__file__).resolve().parents[2] / "deploy"
PROVISION = DEPLOY / "provision-runner-fleet-env.sh"
ENV_FILE = "/etc/runner-dashboard/runner-fleet.env"
GOOD = "svc_ci-good"
NO_COORDINATION = "svc_ci-unscoped"
UNIT = "actions.runner.D-sorganization.r1.service"

posix_only = pytest.mark.skipif(os.name != "posix", reason="systemd provisioning is POSIX-only")


class _Hub(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 - http.server API
        bearer = self.headers.get("Authorization", "").removeprefix("Bearer ")
        status = 200 if bearer == GOOD else 401
        if bearer == NO_COORDINATION:
            status = 403 if self.path == "/api/coordination/briefing" else 200
        if self.path not in ("/api/coordination/briefing", "/api/v1/memory/context-pack"):
            status = 404
        self.send_response(status)
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - http.server API
        return


@pytest.fixture
def hub_url() -> Iterator[str]:
    server = HTTPServer(("127.0.0.1", 0), _Hub)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()
    thread.join()


def _provision(tmp_path: Path, secrets: str, units: str = UNIT) -> tuple[subprocess.CompletedProcess[str], Path]:
    source = tmp_path / "env"
    source.write_text(secrets, encoding="utf-8")
    systemctl = tmp_path / "systemctl"
    systemctl.write_text(f'#!/usr/bin/env bash\nprintf "%s enabled enabled\\n" "{units}"\n', encoding="utf-8")
    systemctl.chmod(0o755)
    target = tmp_path / "etc" / "runner-fleet.env"
    env = {
        **os.environ,
        "FLEET_SECRETS_FILE": str(source),
        "RUNNER_FLEET_ENV_FILE": str(target),
        "SYSTEMCTL": str(systemctl),
        "no_proxy": "127.0.0.1",
    }
    result = subprocess.run(["bash", str(PROVISION)], capture_output=True, text=True, check=False, timeout=60, env=env)
    return result, target


@posix_only
def test_provision_writes_private_env_file_after_both_endpoints_accept(tmp_path: Path, hub_url: str) -> None:
    result, target = _provision(tmp_path, f"GH_TOKEN=x\nRUNNER_FLEET_API_TOKEN={GOOD}\nHUB_URL={hub_url}/\n")

    assert result.returncode == 0, result.stderr
    assert target.read_text(encoding="utf-8") == f"FLEET_API_TOKEN={GOOD}\nFLEET_API_URL={hub_url}\n"
    assert target.stat().st_mode & 0o777 == 0o600
    assert GOOD not in result.stdout + result.stderr


@posix_only
@pytest.mark.parametrize("token", ["svc_ci-revoked", NO_COORDINATION])
def test_rejected_token_fails_and_keeps_the_working_file(tmp_path: Path, hub_url: str, token: str) -> None:
    _provision(tmp_path, f"RUNNER_FLEET_API_TOKEN={GOOD}\nHUB_URL={hub_url}\n")

    result, target = _provision(tmp_path, f"RUNNER_FLEET_API_TOKEN={token}\nHUB_URL={hub_url}\n")

    assert result.returncode != 0
    assert "/api/coordination/briefing" in result.stderr
    assert token not in result.stdout + result.stderr
    assert f"FLEET_API_TOKEN={GOOD}\n" in target.read_text(encoding="utf-8")


@posix_only
def test_missing_credential_fails_a_runner_host_with_the_remedy(tmp_path: Path) -> None:
    result, target = _provision(tmp_path, "GH_TOKEN=x\n")

    assert result.returncode != 0
    assert "configure-env-vars.sh set RUNNER_FLEET_API_TOKEN" in result.stderr
    assert not target.exists()


@posix_only
def test_host_without_runner_units_needs_no_credential(tmp_path: Path) -> None:
    result, target = _provision(tmp_path, "", units="ssh.service")

    assert result.returncode == 0, result.stderr
    assert not target.exists()


def test_every_runner_unit_loads_the_provisioned_env_file() -> None:
    migrate = (DEPLOY / "migrate-runner-units.sh").read_text(encoding="utf-8")
    assert f'RUNNER_FLEET_ENV_FILE="${{RUNNER_FLEET_ENV_FILE:-{ENV_FILE}}}"' in migrate
    assert "\nEnvironmentFile=-${RUNNER_FLEET_ENV_FILE}\n" in migrate


def test_installer_provisions_after_the_dropins_and_propagates_failure() -> None:
    installer = (DEPLOY / "install-runner-maintenance.sh").read_text(encoding="utf-8")
    call = 'bash "${SCRIPT_DIR}/provision-runner-fleet-env.sh"\n'
    assert call in installer, "a failed provision must fail the deploy (no `|| true`)"
    assert installer.index('"${SCRIPT_DIR}/migrate-runner-units.sh"\n') < installer.index(call)


def test_routine_update_reapplies_dropins_that_lack_the_env_file() -> None:
    update = (DEPLOY / "update-deployed.sh").read_text(encoding="utf-8")
    assert "grep -qs '^EnvironmentFile=-.*runner-fleet.env' \"$dropin\" || missing=1" in update


class _NoContextPackHub(_Hub):
    """A hub whose credential opens the briefing but not the memory context pack."""

    def do_GET(self) -> None:  # noqa: N802 - http.server API
        self.send_response(403 if self.path == "/api/v1/memory/context-pack" else 200)
        self.end_headers()


@posix_only
def test_context_pack_rejection_alone_fails_and_keeps_the_working_file(tmp_path: Path, hub_url: str) -> None:
    _provision(tmp_path, f"RUNNER_FLEET_API_TOKEN={GOOD}\nHUB_URL={hub_url}\n")
    server = HTTPServer(("127.0.0.1", 0), _NoContextPackHub)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}"
        result, target = _provision(tmp_path, f"RUNNER_FLEET_API_TOKEN=svc_ci-narrow\nHUB_URL={url}\n")
    finally:
        server.shutdown()
        server.server_close()
        thread.join()

    assert result.returncode != 0
    assert "/api/v1/memory/context-pack" in result.stderr
    assert "svc_ci-narrow" not in result.stdout + result.stderr
    assert f"FLEET_API_TOKEN={GOOD}\n" in target.read_text(encoding="utf-8")
