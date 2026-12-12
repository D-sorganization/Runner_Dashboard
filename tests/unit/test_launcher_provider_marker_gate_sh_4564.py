"""#4564 acceptance line 1: the POSIX opencode launcher honours shared provider-down markers.

The hub persists provider-down / rate-limited markers in RD state and the lane
checkout honours them (``backend/coordination/provider_down_markers.py``). The
PowerShell launchers are gated by their own lane; ``launch-opencode-lane.sh`` is
the POSIX parity launcher and must obey the same documented contract:

* ``RUNNER_DASHBOARD_STATE_DIR`` wins, then ``RUNNER_DASHBOARD_CONFIG_DIR``,
  then ``~/.config/runner-dashboard``;
* a missing, unreadable or corrupt store never blocks a launch (fail open);
* only markers whose ``until`` is still in the future block;
* matching is case-insensitive on the provider id the launcher records;
* a blocked launch exits 7 (``LANE_EXIT_PROVIDER_DOWN``) before any child
  process is spawned and prints ``PROVIDER_DOWN provider=... kind=...``.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
LAUNCHERS_DIR = ROOT / "scripts" / "launchers"
LAUNCHER = LAUNCHERS_DIR / "launch-opencode-lane.sh"
HELPER = LAUNCHERS_DIR / "lane-provider-state.sh"
STATE_FILE = "provider-down-markers.json"

BASH = shutil.which("bash")
needs_bash = pytest.mark.skipif(
    BASH is None or sys.platform.startswith("win"),
    reason="POSIX bash with /usr/bin in PATH required (Git Bash on Windows lacks python3 there)",
)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_helper_exists_and_exposes_the_gate() -> None:
    assert HELPER.is_file(), "scripts/launchers/lane-provider-state.sh must be version-controlled"
    text = _read(HELPER)
    assert "stop_lane_if_provider_down" in text
    assert STATE_FILE in text
    assert "RUNNER_DASHBOARD_STATE_DIR" in text
    assert "RUNNER_DASHBOARD_CONFIG_DIR" in text


def test_launcher_sources_the_gate_after_validate_config_and_before_spawn() -> None:
    text = _read(LAUNCHER)
    source = text.find("lane-provider-state.sh")
    gate = text.find("stop_lane_if_provider_down")
    validate = text.find("--validate-config")
    spawn = text.find("exec opencode")
    assert source != -1, "the launcher must source the shared gate"
    assert gate != -1, "the launcher must call the gate"
    assert validate != -1 and validate < gate, "-validate-config is a pre-flight and must not be marker-gated"
    assert spawn != -1 and gate < spawn, "the gate must run before opencode is spawned"


def _fresh_until(seconds: float) -> float:
    # Stamp markers at run time, never at import/collection time: the full
    # suite runs far longer than the marker horizon, so a frozen NOW would
    # let an "active" marker expire before the test executes (#5153).
    return time.time() + seconds


def _marker(provider: str, *, until: float, kind: str = "provider_down") -> dict[str, object]:
    return {"provider": provider, "kind": kind, "until": until, "set_at": until - 60.0}


def _write_state(state_dir: Path, markers: list[dict[str, object]]) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / STATE_FILE).write_text(json.dumps({"version": 1, "markers": markers}), encoding="utf-8")


def _fake(bin_dir: Path, name: str, body: str) -> None:
    path = bin_dir / name
    path.write_text("#!/usr/bin/env bash\nset -eu\n" + body, encoding="utf-8")
    path.chmod(0o755)


def _run(
    tmp_path: Path,
    *,
    state_dir: Path | None = None,
    config_dir: Path | None = None,
) -> tuple[subprocess.CompletedProcess[str], Path]:
    """Run the launcher with fake gh/opencode; return the result and the spawn sentinel."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    sentinel = tmp_path / "opencode-ran"
    _fake(bin_dir, "gh", "echo 'HTTP 403: Forbidden' >&2\nexit 1\n")
    _fake(bin_dir, "opencode", f'touch "{sentinel}"\nexit 0\n')
    work_dir = tmp_path / "work"
    work_dir.mkdir(exist_ok=True)
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin:/usr/local/bin",
        "HOME": str(tmp_path / "home"),
        "WORK_DIR": str(work_dir),
    }
    if state_dir is not None:
        env["RUNNER_DASHBOARD_STATE_DIR"] = str(state_dir)
    if config_dir is not None:
        env["RUNNER_DASHBOARD_CONFIG_DIR"] = str(config_dir)
    result = subprocess.run(
        [str(BASH), str(LAUNCHER), "--lane", "opencode-test", "--focus", "test the marker gate"],
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
    )
    return result, sentinel


@needs_bash
@pytest.mark.parametrize("kind", ["provider_down", "rate_limited"])
def test_active_marker_blocks_before_spawn(tmp_path: Path, kind: str) -> None:
    state = tmp_path / "state"
    _write_state(state, [_marker("opencode", until=_fresh_until(600), kind=kind)])
    result, sentinel = _run(tmp_path, state_dir=state)
    assert result.returncode == 7, result.stderr
    assert f"PROVIDER_DOWN provider=opencode kind={kind}" in result.stdout
    assert not sentinel.exists(), "opencode must not be spawned while the provider is marked down"


@needs_bash
def test_active_marker_uses_fresh_clock_at_run_time(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Regression (#5153 eviction): NOW was frozen at collection/import time, so in a
    # long suite the "active" marker (NOW + 600) expired before execution and the
    # gate correctly failed open. Fresh markers must be stamped at run time.
    monkeypatch.setattr(sys.modules[__name__], "NOW", time.time() - 3600.0, raising=False)
    state = tmp_path / "state"
    _write_state(state, [_marker("opencode", until=_fresh_until(600))])
    result, sentinel = _run(tmp_path, state_dir=state)
    assert result.returncode == 7, result.stderr
    assert not sentinel.exists()


@needs_bash
def test_expired_marker_does_not_block(tmp_path: Path) -> None:
    state = tmp_path / "state"
    _write_state(state, [_marker("opencode", until=_fresh_until(-1))])
    result, sentinel = _run(tmp_path, state_dir=state)
    assert result.returncode == 0, result.stderr
    assert sentinel.exists(), "an expired marker must fail open"


@needs_bash
def test_other_provider_marker_does_not_block(tmp_path: Path) -> None:
    state = tmp_path / "state"
    _write_state(state, [_marker("codex", until=_fresh_until(600))])
    result, sentinel = _run(tmp_path, state_dir=state)
    assert result.returncode == 0, result.stderr
    assert sentinel.exists()


@needs_bash
def test_provider_match_is_case_insensitive(tmp_path: Path) -> None:
    state = tmp_path / "state"
    _write_state(state, [_marker("OPENCODE", until=_fresh_until(600))])
    result, sentinel = _run(tmp_path, state_dir=state)
    assert result.returncode == 7, result.stderr
    assert not sentinel.exists()


@needs_bash
def test_missing_store_fails_open(tmp_path: Path) -> None:
    result, sentinel = _run(tmp_path, state_dir=tmp_path / "absent")
    assert result.returncode == 0, result.stderr
    assert sentinel.exists()


@needs_bash
def test_corrupt_store_fails_open(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    (state / STATE_FILE).write_text("{not json", encoding="utf-8")
    result, sentinel = _run(tmp_path, state_dir=state)
    assert result.returncode == 0, result.stderr
    assert sentinel.exists()


@needs_bash
def test_state_dir_wins_over_config_dir(tmp_path: Path) -> None:
    state = tmp_path / "state"
    config = tmp_path / "config"
    state.mkdir()
    _write_state(config, [_marker("opencode", until=_fresh_until(600))])
    result, sentinel = _run(tmp_path, state_dir=state, config_dir=config)
    assert result.returncode == 0, result.stderr
    assert sentinel.exists(), "RUNNER_DASHBOARD_STATE_DIR must take precedence over CONFIG_DIR"


@needs_bash
def test_config_dir_is_used_when_state_dir_unset(tmp_path: Path) -> None:
    config = tmp_path / "config"
    _write_state(config, [_marker("opencode", until=_fresh_until(600))])
    result, sentinel = _run(tmp_path, config_dir=config)
    assert result.returncode == 7, result.stderr
    assert not sentinel.exists()
