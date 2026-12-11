"""#4564 acceptance line 1: session launchers must honour shared provider-down markers.

The hub already persists provider-down / rate-limited markers in RD state and the
lane checkout honours them (``backend/coordination/provider_down_markers.py``).
The host launchers under ``scripts/launchers/`` are the other half of "respected
by checkout/session launcher": they must refuse to spawn a lane on a provider
that is currently marked down instead of burning a session on a dead provider.

The gate is a shared helper so every launcher reads the same state file with the
same precedence and the same fail-open rules as the Python module:

* ``RUNNER_DASHBOARD_STATE_DIR`` wins, then ``RUNNER_DASHBOARD_CONFIG_DIR``,
  then ``~/.config/runner-dashboard``;
* a missing, unreadable or corrupt store never blocks a launch;
* only markers whose ``until`` is still in the future block;
* matching is case-insensitive on the provider id the launcher records in its
  session meta (``grok`` is a ``cursor`` lane, so it passes ``cursor``).
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
LAUNCHERS_DIR = ROOT / "scripts" / "launchers"
HELPER = LAUNCHERS_DIR / "lane-provider-state.ps1"
CONTRACT = LAUNCHERS_DIR / "lane-exit-codes.ps1"

PWSH = shutil.which("pwsh") or shutil.which("powershell")
needs_pwsh = pytest.mark.skipif(PWSH is None, reason="PowerShell not available on this host")

# Launcher -> provider id it records in state.json / meta.json.
LAUNCHER_PROVIDERS: dict[str, str] = {
    "launch-agy-lane.ps1": "agy",
    "launch-claude-api-lane.ps1": "claude-api",
    "launch-claude-sub-lane.ps1": "claude",
    "launch-codex-lane.ps1": "codex",
    "launch-grok-lane.ps1": "cursor",
    "launch-muse-lane.ps1": "muse",
    "launch-ollama-cloud-lane.ps1": "ollama-cloud",
    "launch-opencode-lane.ps1": "opencode",
    "launch-qwen-lane.ps1": "qwen",
    "launch-subq-lane.ps1": "subq",
}


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_helper_exists_and_exposes_the_gate() -> None:
    assert HELPER.is_file(), "scripts/launchers/lane-provider-state.ps1 must be version-controlled"
    text = _read(HELPER)
    assert "function Get-LaneProviderMarker" in text
    assert "function Stop-LaneIfProviderDown" in text
    assert "provider-down-markers.json" in text
    assert "RUNNER_DASHBOARD_STATE_DIR" in text
    assert "RUNNER_DASHBOARD_CONFIG_DIR" in text


def test_contract_assigns_a_distinct_provider_down_exit_code() -> None:
    text = _read(CONTRACT)
    assert "$LANE_EXIT_PROVIDER_DOWN = 7" in text, "provider-down skips need their own contract code"
    assert "PROVIDER_DOWN" in text, "the contract must document the marker line the gate prints"


def test_every_launcher_dot_sources_and_calls_the_gate() -> None:
    for name, provider in LAUNCHER_PROVIDERS.items():
        text = _read(LAUNCHERS_DIR / name)
        assert r'. "$PSScriptRoot\lane-provider-state.ps1"' in text, f"{name} must dot-source the shared gate"
        assert f"Stop-LaneIfProviderDown -Provider '{provider}'" in text, (
            f"{name} must gate on its own provider id {provider!r}"
        )


def test_gate_runs_after_validate_config_and_before_spawning() -> None:
    for name in LAUNCHER_PROVIDERS:
        text = _read(LAUNCHERS_DIR / name)
        gate = text.find("Stop-LaneIfProviderDown -Provider")
        validate = text.find("[switch]$ValidateConfig")
        spawn = text.find("Invoke-CimMethod -ClassName Win32_Process")
        assert gate != -1, name
        if validate != -1:
            assert validate < gate, f"{name}: -ValidateConfig is a pre-flight and must not be marker-gated"
        assert spawn == -1 or gate < spawn, f"{name}: the gate must run before any process is spawned"


def _run_ps(script: str, state_dir: Path | None) -> subprocess.CompletedProcess[str]:
    assert PWSH is not None
    env = {"PATH": "/usr/bin:/bin:/usr/local/bin"}
    if state_dir is not None:
        env["RUNNER_DASHBOARD_STATE_DIR"] = str(state_dir)
    return subprocess.run(
        [PWSH, "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True,
        text=True,
        timeout=90,
        env=env,
    )


def _write_state(state_dir: Path, markers: list[dict[str, object]]) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "provider-down-markers.json").write_text(
        json.dumps({"version": 1, "markers": markers}), encoding="utf-8"
    )


def _marker(provider: str, *, until: float, kind: str = "provider_down") -> dict[str, object]:
    return {"provider": provider, "kind": kind, "until": until, "set_at": until - 60.0}


NOW = 1_800_000_000.0


def _lookup_script(provider: str) -> str:
    return (
        f". '{HELPER}'\n"
        f"$m = Get-LaneProviderMarker -Provider '{provider}' "
        f"-Now ([datetimeoffset]::FromUnixTimeSeconds({int(NOW)}))\n"
        "if ($null -eq $m) { 'NONE' } else { 'MARKER ' + $m.provider + ' ' + $m.kind }\n"
    )


def _stop_script(provider: str) -> str:
    return (
        f". '{CONTRACT}'\n"
        f". '{HELPER}'\n"
        f"Stop-LaneIfProviderDown -Provider '{provider}' "
        f"-Now ([datetimeoffset]::FromUnixTimeSeconds({int(NOW)}))\n"
        "'AFTER'\n"
    )


@needs_pwsh
def test_active_marker_is_returned(tmp_path: Path) -> None:
    _write_state(tmp_path, [_marker("qwen", until=NOW + 600)])
    result = _run_ps(_lookup_script("qwen"), tmp_path)
    assert result.returncode == 0, result.stderr
    assert "MARKER qwen provider_down" in result.stdout


@needs_pwsh
def test_expired_marker_is_ignored(tmp_path: Path) -> None:
    _write_state(tmp_path, [_marker("qwen", until=NOW - 1)])
    result = _run_ps(_lookup_script("qwen"), tmp_path)
    assert result.returncode == 0, result.stderr
    assert "NONE" in result.stdout


@needs_pwsh
def test_other_provider_marker_is_ignored(tmp_path: Path) -> None:
    _write_state(tmp_path, [_marker("codex", until=NOW + 600)])
    result = _run_ps(_lookup_script("qwen"), tmp_path)
    assert result.returncode == 0, result.stderr
    assert "NONE" in result.stdout


@needs_pwsh
def test_provider_match_is_case_insensitive(tmp_path: Path) -> None:
    _write_state(tmp_path, [_marker("QWEN", until=NOW + 600)])
    result = _run_ps(_lookup_script("qwen"), tmp_path)
    assert result.returncode == 0, result.stderr
    assert "MARKER QWEN provider_down" in result.stdout


@needs_pwsh
def test_missing_store_fails_open(tmp_path: Path) -> None:
    result = _run_ps(_lookup_script("qwen"), tmp_path / "absent")
    assert result.returncode == 0, result.stderr
    assert "NONE" in result.stdout


@needs_pwsh
def test_corrupt_store_fails_open(tmp_path: Path) -> None:
    (tmp_path / "provider-down-markers.json").write_text("{not json", encoding="utf-8")
    result = _run_ps(_lookup_script("qwen"), tmp_path)
    assert result.returncode == 0, result.stderr
    assert "NONE" in result.stdout


@needs_pwsh
def test_stop_exits_with_provider_down_code(tmp_path: Path) -> None:
    _write_state(tmp_path, [_marker("qwen", until=NOW + 600, kind="rate_limited")])
    result = _run_ps(_stop_script("qwen"), tmp_path)
    assert result.returncode == 7, result.stderr
    assert "PROVIDER_DOWN provider=qwen kind=rate_limited" in result.stdout
    assert "AFTER" not in result.stdout


@needs_pwsh
def test_stop_continues_when_no_active_marker(tmp_path: Path) -> None:
    _write_state(tmp_path, [_marker("qwen", until=NOW - 1)])
    result = _run_ps(_stop_script("qwen"), tmp_path)
    assert result.returncode == 0, result.stderr
    assert "AFTER" in result.stdout
