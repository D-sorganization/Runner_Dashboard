"""WP2 launcher pre-flight (--validate-config), exit-code contract, SubQ artifact checkpointing (#5037).

Launcher exit codes grew organically and now collide: ``exit 3`` means
``IDENTITY_PREFLIGHT_FAILED`` in the claude-api runner but
``DEADLINE_EXCEEDED`` (agy ``--print-timeout``) in #5024. These tests lock:

* a single contract module (``scripts/launchers/lane-exit-codes.ps1``) as the
  only place that assigns launcher exit-code meanings;
* a ``-ValidateConfig`` pre-flight switch on every host launcher that fails
  fast with ``CONFIG_INVALID`` (6) without spawning a session;
* the SubQ prepaid transport (Codex CLI) checkpointing a durable artifact
  record (``artifact-checkpoint.json``) when the agent exits, so prepaid
  spend never ends with only a volatile log tail.
"""

from __future__ import annotations

from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_LAUNCHERS_DIR = Path(__file__).resolve().parents[2] / "scripts" / "launchers"
_CONTRACT = _LAUNCHERS_DIR / "lane-exit-codes.ps1"

ALL_LAUNCHERS = (
    "launch-agy-lane.ps1",
    "launch-claude-api-lane.ps1",
    "launch-claude-sub-lane.ps1",
    "launch-codex-lane.ps1",
    "launch-grok-lane.ps1",
    "launch-qwen-lane.ps1",
)

# code -> (constant name, meaning). 3 stays the agent-timeout passthrough
# observed in #5024; the claude-api identity preflight moves off it to 4.
EXPECTED_CODES: dict[int, str] = {
    0: "LANE_EXIT_OK",
    1: "LANE_EXIT_LAUNCHER_ERROR",
    2: "LANE_EXIT_CAP_REACHED",
    3: "LANE_EXIT_AGENT_TIMEOUT",
    4: "LANE_EXIT_IDENTITY_PREFLIGHT_FAILED",
    5: "LANE_EXIT_CREDENTIAL_MISSING",
    6: "LANE_EXIT_CONFIG_INVALID",
    7: "LANE_EXIT_PROVIDER_DOWN",
}


def _read(name: str) -> str:
    return (_LAUNCHERS_DIR / name).read_text(encoding="utf-8")


def test_exit_code_contract_module_exists() -> None:
    assert _CONTRACT.is_file(), "lane-exit-codes.ps1 must exist as the single exit-code source of truth"


def test_contract_assigns_every_documented_code_exactly_once() -> None:
    text = _CONTRACT.read_text(encoding="utf-8")
    for code, name in EXPECTED_CODES.items():
        assert name in text, f"contract must define {name}"
        assert f"= {code}" in text, f"{name} must equal {code}"


def test_contract_documents_the_exit_3_collision_fix() -> None:
    text = _CONTRACT.read_text(encoding="utf-8")
    assert "DEADLINE_EXCEEDED" in text
    assert "IDENTITY_PREFLIGHT_FAILED" in text


def test_every_launcher_dot_sources_the_contract_module() -> None:
    for name in ALL_LAUNCHERS:
        assert "lane-exit-codes.ps1" in _read(name), f"{name} must dot-source the exit-code contract"


def test_every_launcher_exposes_a_validate_config_switch() -> None:
    for name in ALL_LAUNCHERS:
        text = _read(name)
        assert "[switch]$ValidateConfig" in text, f"{name} must accept -ValidateConfig"
        assert "Test-LaneLauncherConfig" in text, (
            f"{name} must call the shared validator (which reports VALIDATE_CONFIG_OK / VALIDATE_CONFIG_FAILED)"
        )


def test_validator_output_is_never_assigned_to_a_variable() -> None:
    """Assigning Test-LaneLauncherConfig output captures the VALIDATE_CONFIG_*
    marker lines instead of printing them — and a failed check then looks
    truthy. The verdict must travel via [ref]$cfgValid."""
    for name in ALL_LAUNCHERS:
        text = _read(name)
        assert "= Test-LaneLauncherConfig" not in text, f"{name} must not assign the validator's output to a variable"
        assert "-Valid ([ref]$cfgValid)" in text, f"{name} must read the verdict via [ref]"


def test_validate_config_never_spawns_a_session() -> None:
    for name in ALL_LAUNCHERS:
        text = _read(name)
        idx = text.find("[switch]$ValidateConfig")
        assert idx != -1, name
        tail = text[idx:]
        assert "exit $LANE_EXIT_CONFIG_INVALID" in tail or "exit 6" in tail, (
            f"{name}: the -ValidateConfig path must exit CONFIG_INVALID (6) on failure"
        )


def test_identity_preflight_no_longer_uses_exit_3() -> None:
    text = _read("launch-claude-api-lane.ps1")
    assert "IDENTITY_PREFLIGHT_FAILED" in text
    assert "exit 3" not in text, "exit 3 is reserved for agent timeouts (#5024); identity preflight must move off it"


def test_cap_reached_stays_exit_2() -> None:
    for name in ("launch-agy-lane.ps1", "launch-codex-lane.ps1", "launch-grok-lane.ps1"):
        text = _read(name)
        assert "exit 2" in text or "exit $LANE_EXIT_CAP_REACHED" in text, f"{name} must keep CAP_REACHED as exit 2"


def test_credential_missing_stays_exit_5() -> None:
    for name in (
        "launch-claude-api-lane.ps1",
        "launch-qwen-lane.ps1",
    ):
        text = _read(name)
        assert "exit 5" in text or "exit $LANE_EXIT_CREDENTIAL_MISSING" in text, (
            f"{name} must keep CREDENTIAL_MISSING as exit 5"
        )


def test_codex_runner_emits_a_subq_artifact_checkpoint() -> None:
    """The Codex CLI is the SubQ prepaid transport; its runner must checkpoint artifacts on exit."""
    text = _read("launch-codex-lane.ps1")
    assert "Write-LaneArtifactCheckpoint" in text
    assert "lane-exit-codes.ps1" in text


def test_contract_module_provides_a_checkpoint_helper() -> None:
    text = _CONTRACT.read_text(encoding="utf-8")
    assert "function Write-LaneArtifactCheckpoint" in text
    assert "artifact-checkpoint.json" in text


def test_contract_module_provides_a_shared_config_validator() -> None:
    text = _CONTRACT.read_text(encoding="utf-8")
    assert "function Test-LaneLauncherConfig" in text


def test_codex_checkpoint_uses_defined_session_variables() -> None:
    text = _read("launch-codex-lane.ps1")
    checkpoint_lines = [line for line in text.splitlines() if "Write-LaneArtifactCheckpoint" in line]
    assert checkpoint_lines, "launch-codex-lane.ps1 must invoke Write-LaneArtifactCheckpoint"
    call = checkpoint_lines[0]
    assert "-SessionDir '$SessDir'" in call
    assert "-SessionId '$SessionId'" in call
    assert "-LogFile '$LogFile'" in call
    assert "'$dir'" not in call
    assert "'$sid'" not in call


@pytest.mark.parametrize("name", ALL_LAUNCHERS)
def test_validate_config_runs_before_side_effects_and_early_throws(name: str) -> None:
    text = _read(name)
    validate_pos = text.find("if ($ValidateConfig)")
    assert validate_pos != -1, f"{name} missing if ($ValidateConfig)"
    for forbidden_before in (
        "New-Item -ItemType Directory",
        "WriteAllText",
        "Set-Content",
        "CAP_REACHED",
        "throw ",
    ):
        pos = text.find(forbidden_before)
        if pos != -1:
            assert validate_pos < pos, f"{name}: if ($ValidateConfig) must run before {forbidden_before!r}"
