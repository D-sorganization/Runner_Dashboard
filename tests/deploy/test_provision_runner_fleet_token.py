"""Tests for deploy/provision-runner-fleet-token.sh (#5314).

The CI Standard ``consistency`` gate resolves its bearer from the job
environment, then from ``$IDENTITY_DIR/token`` (see
``clients/fleet/fleet_run_jwt.py::_bootstrap_token``). Nothing in ``deploy/``
ever wrote that file, so a freshly built or rebuilt runner host failed the gate
closed with ``fleet_api_error:http_401`` until an operator hand-placed a token.

These tests drive the provisioning step the way the installer does, with a
stub ``curl`` so no test reaches a live hub.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
from bash_host import BASH, SKIP_REASON, as_bash_path

REPO_ROOT = Path(__file__).resolve().parents[2]
DEPLOY = REPO_ROOT / "deploy"
SCRIPT = DEPLOY / "provision-runner-fleet-token.sh"

TOKEN = "svc_do-not-log-this-value"
OTHER_TOKEN = "svc_a-different-value"
GATE_PATHS = ("/api/coordination/briefing", "/api/v1/memory/context-pack")

pytestmark = pytest.mark.skipif(BASH is None, reason=SKIP_REASON)


class _Host:
    """A throwaway runner host: identity dir, fake token store and a curl stub."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.home = root / "home"
        self.identity = self.home / ".config" / "runner-dashboard"
        self.token_file = self.identity / "token"
        self.store = self.identity / "agent-tokens"
        self.store.mkdir(parents=True)
        self.identity.mkdir(parents=True, exist_ok=True)
        self.shim = root / "shim"
        self.shim.mkdir()
        self.curl_log = root / "curl.log"
        self.status = root / "status"
        self.status.write_text("200", encoding="utf-8")
        stub = self.shim / "curl"
        stub.write_text(
            "#!/usr/bin/env bash\n"
            f'printf "%s\\n" "$*" >> "{as_bash_path(self.curl_log)}"\n'
            f'cat "{as_bash_path(self.status)}"\n',
            encoding="utf-8",
        )
        stub.chmod(0o755)

    def write_store_token(self, principal: str, value: str) -> Path:
        path = self.store / f"{principal}.token"
        path.write_text(f"{value}\n", encoding="utf-8")
        path.chmod(0o600)
        return path

    def run(self, *args: str, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        assert BASH
        exports = {
            "HOME": as_bash_path(self.home),
            "DASHBOARD_IDENTITY_DIR": as_bash_path(self.identity),
            "FLEET_API_URL": "http://hub.invalid:8321",
            "PATH": f"{as_bash_path(self.shim)}:{os.environ.get('PATH', '')}",
        }
        exports.update(env_extra or {})
        pairs = "; ".join(f"export {key}='{value}'" for key, value in exports.items())
        cmd = (
            f"{pairs}; "
            f'if [ "$(command -v curl)" != "{as_bash_path(self.shim)}/curl" ]; then '
            'echo "refusing to run: curl is not the test stub" >&2; exit 97; fi; '
            f'exec bash "{as_bash_path(SCRIPT)}" {" ".join(args)}'
        )
        return subprocess.run([BASH, "-c", cmd], capture_output=True, text=True, check=False, timeout=120)

    def probes(self) -> list[str]:
        return self.curl_log.read_text(encoding="utf-8").splitlines() if self.curl_log.exists() else []


@pytest.fixture
def host(tmp_path: Path) -> _Host:
    return _Host(tmp_path)


def test_script_exists_with_lf_endings() -> None:
    assert SCRIPT.exists()
    assert b"\r" not in SCRIPT.read_bytes()


def test_writes_token_file_from_explicit_source_file(host: _Host) -> None:
    source = host.write_store_token("agent-grok", TOKEN)

    result = host.run(f"--from-file {as_bash_path(source)}")

    assert result.returncode == 0, result.stderr
    assert host.token_file.read_text(encoding="utf-8").strip() == TOKEN
    assert oct(host.token_file.stat().st_mode & 0o777) == "0o600"


def test_written_file_ends_with_a_newline_for_the_read_into_env_reader(host: _Host) -> None:
    """``scripts/barb-worker/bootstrap.sh`` does ``read -r`` and wipes a newline-less file."""
    source = host.write_store_token("agent-grok", TOKEN)

    assert host.run(f"--from-file {as_bash_path(source)}").returncode == 0

    assert host.token_file.read_text(encoding="utf-8") == f"{TOKEN}\n"


def test_resolves_the_principals_own_agent_token(host: _Host) -> None:
    host.write_store_token("agent-codex", OTHER_TOKEN)
    host.write_store_token("agent-grok", TOKEN)

    result = host.run("--principal agent-grok")

    assert result.returncode == 0, result.stderr
    assert host.token_file.read_text(encoding="utf-8").strip() == TOKEN


def test_reads_fleet_api_token_from_the_environment(host: _Host) -> None:
    result = host.run(env_extra={"FLEET_API_TOKEN": TOKEN})

    assert result.returncode == 0, result.stderr
    assert host.token_file.read_text(encoding="utf-8").strip() == TOKEN


def test_both_gate_endpoints_are_probed_before_the_file_is_written(host: _Host) -> None:
    source = host.write_store_token("agent-grok", TOKEN)

    assert host.run(f"--from-file {as_bash_path(source)}").returncode == 0

    probed = " ".join(host.probes())
    for path in GATE_PATHS:
        assert path in probed, probed


def test_unverified_token_is_refused_and_nothing_is_written(host: _Host) -> None:
    source = host.write_store_token("agent-grok", TOKEN)
    host.status.write_text("401", encoding="utf-8")

    result = host.run(f"--from-file {as_bash_path(source)}")

    assert result.returncode == 1
    assert not host.token_file.exists()
    assert "401" in result.stdout + result.stderr


def test_no_source_token_exits_three_and_writes_nothing(host: _Host) -> None:
    result = host.run()

    assert result.returncode == 3
    assert not host.token_file.exists()


def test_dry_run_plans_without_writing_or_probing(host: _Host) -> None:
    source = host.write_store_token("agent-grok", TOKEN)

    result = host.run(f"--from-file {as_bash_path(source)}", "--dry-run")

    assert result.returncode == 0, result.stderr
    assert not host.token_file.exists()
    assert host.probes() == []


def test_already_provisioned_token_is_left_untouched(host: _Host) -> None:
    host.token_file.write_text(f"{TOKEN}\n", encoding="utf-8")
    host.token_file.chmod(0o600)
    before = host.token_file.stat().st_mtime_ns

    result = host.run("--principal agent-grok")

    assert result.returncode == 0, result.stderr
    assert host.token_file.stat().st_mtime_ns == before


def test_broken_existing_token_is_replaced_by_a_verified_source(host: _Host) -> None:
    host.token_file.write_text("svc_stale-and-unusable\n", encoding="utf-8")
    host.token_file.chmod(0o600)
    source = host.write_store_token("agent-grok", TOKEN)
    stub = host.shim / "curl"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$*" >> "{as_bash_path(host.curl_log)}"\n'
        'case "$*" in *svc_stale-and-unusable*) echo 401 ;; *) echo 200 ;; esac\n',
        encoding="utf-8",
    )
    stub.chmod(0o755)

    result = host.run(f"--from-file {as_bash_path(source)}")

    assert result.returncode == 0, result.stderr
    assert host.token_file.read_text(encoding="utf-8").strip() == TOKEN


def test_check_mode_reports_a_missing_token_as_three(host: _Host) -> None:
    result = host.run("--check")

    assert result.returncode == 3
    assert not host.token_file.exists()


def test_check_mode_passes_on_a_verified_token(host: _Host) -> None:
    host.token_file.write_text(f"{TOKEN}\n", encoding="utf-8")
    host.token_file.chmod(0o600)

    result = host.run("--check")

    assert result.returncode == 0, result.stderr


def test_check_mode_fails_on_a_token_the_hub_rejects(host: _Host) -> None:
    host.token_file.write_text(f"{TOKEN}\n", encoding="utf-8")
    host.status.write_text("403", encoding="utf-8")

    result = host.run("--check")

    assert result.returncode == 1
    assert "403" in result.stdout + result.stderr


@pytest.mark.parametrize("mode", [[], ["--check"], ["--dry-run"]])
def test_token_value_is_never_echoed(host: _Host, mode: list[str]) -> None:
    host.token_file.write_text(f"{TOKEN}\n", encoding="utf-8")
    host.token_file.chmod(0o600)
    host.write_store_token("agent-grok", TOKEN)

    result = host.run(*mode)

    combined = result.stdout + result.stderr
    assert TOKEN not in combined
    assert OTHER_TOKEN not in combined


def test_installer_installs_and_runs_the_provisioning_step() -> None:
    """Installing without running it is the defect: the file never appears."""
    src = (DEPLOY / "install-runner-maintenance.sh").read_text(encoding="utf-8")
    assert '${SCRIPT_DIR}/provision-runner-fleet-token.sh" /usr/local/bin/provision-runner-fleet-token' in src
    assert "/usr/local/bin/provision-runner-fleet-token || token_rc=$?" in src
    # `sudo -u <runner>` keeps the file owned by the user whose jobs read it.
    assert 'sudo -u "${RUNNER_USER}" -H env RUNNER_FLEET_TOKEN_PRINCIPAL=' in src
    # exit 3 (no source token yet) must not brick a first-time bootstrap;
    # a refused token must fail the install.
    assert "3) echo \"warn: no fleet gate token on this host yet" in src
    assert 'exit "$token_rc"' in src


def test_deploy_check_reports_the_gate_token() -> None:
    src = (DEPLOY / "deploy-check.sh").read_text(encoding="utf-8")
    assert "fleet_gate_token" in src
    assert "provision-runner-fleet-token" in src
