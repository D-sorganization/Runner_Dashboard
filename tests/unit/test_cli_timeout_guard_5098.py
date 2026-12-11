"""#5098: 60m wall caps with a 20m inactivity guard, Muse tree-kill, Ollama --yolo.

Expert panel th_f708a97432d4: lanes were dying at 15-30m caps while actively
coding. Wall caps rise to 60m and an inactivity guard (zero log growth and
idle CPU for 20m) reaps only stalled lanes. The Muse watchdog must kill the
full process tree so orphaned children cannot hold stdout open, the Ollama
Cloud launcher must restore ``--yolo`` next to the #4967 tool exclusions, and
every named launcher must stamp the ``Model:`` attribution trailer contract.
"""

from __future__ import annotations

from pathlib import Path

LAUNCHERS_DIR = Path(__file__).resolve().parents[2] / "scripts" / "launchers"
BANNED_LANE_TOOLS = "cron_create,loop_wakeup,send_message"
TRAILER_LAUNCHERS = {
    "launch-muse-lane.ps1": "muse",
    "launch-agy-lane.ps1": "agy",
    "launch-subq-lane.ps1": "subq",
    "launch-ollama-cloud-lane.ps1": "ollama-cloud",
    "launch-claude-api-lane.ps1": "claude",
}


def _read(name: str) -> str:
    return (LAUNCHERS_DIR / name).read_text(encoding="utf-8")


def test_muse_lane_wall_cap_is_60m_with_20m_inactivity_guard() -> None:
    text = _read("launch-muse-lane.ps1")
    assert "[int]$MaxWallTimeSec = 3600" in text
    assert "[int]$InactivityGuardSec = 1200" in text
    assert "'-InactivitySec', '$InactivityGuardSec'" in text
    assert "'-LogFile', '$logFile'" in text


def test_muse_watchdog_polls_log_growth_before_tree_kill() -> None:
    """The watchdog must not sleep blindly to the cap: actively coding lanes
    (log growing) survive, stalled lanes (no growth, idle CPU) are reaped."""
    text = _read("launch-muse-lane.ps1")
    assert "param([int]$Seconds, [string]$Sid, [int]$ParentPid, [string]$LogFile, [int]$InactivitySec)" in text
    assert "(Get-Item" in text and ".Length" in text, "watchdog must sample log growth"
    assert "$idleSince" in text, "watchdog must track the last-activity instant"
    assert "taskkill.exe /PID" in text and "/T /F" in text


def test_agy_lane_print_timeout_is_60m_with_inactivity_guard_param() -> None:
    text = _read("launch-agy-lane.ps1")
    assert '[string]$PrintTimeout = "60m"' in text
    assert "[int]$InactivityGuardSec = 1200" in text
    assert "inactivity_guard_sec = $InactivityGuardSec" in text


def test_subq_lane_wall_cap_and_turns_are_raised() -> None:
    text = _read("launch-subq-lane.ps1")
    assert '[string]$MaxWallTime = "60m"' in text
    assert "[int]$MaxSessionTurns = 160" in text
    assert "if ($secs -lt 3600) { $MaxWallTime = '60m'; $secs = 3600 }" in text
    assert "[int]$InactivityGuardSec = 1200" in text
    assert "inactivity_guard_sec = $InactivityGuardSec" in text
    assert "watchdog.ps1" in text and "taskkill.exe /PID" in text


def test_ollama_lane_restores_yolo_beside_tool_exclusions() -> None:
    """#5098 reverses the #4967 bare-flag removal for Ollama Cloud only: the
    lane runs unattended, so it needs --yolo, but the excluded persistent /
    cross-session tools must survive every approval mode."""
    text = _read("launch-ollama-cloud-lane.ps1")
    assert '[string]$MaxWallTime = "60m"' in text
    assert "[int]$MaxSessionTurns = 160" in text
    assert '[string]$ApprovalMode = "yolo"' in text
    assert text.count(f"--yolo --exclude-tools '{BANNED_LANE_TOOLS}'") == 2
    assert "[int]$InactivityGuardSec = 1200" in text
    assert "inactivity_guard_sec = $InactivityGuardSec" in text
    assert "watchdog.ps1" in text and "taskkill.exe /PID" in text


def test_named_launchers_stamp_model_and_agent_id_trailers() -> None:
    """Exact-head review binds the author model from commit trailers; every
    CLI lane prompt must order them."""
    for name, agent_id in TRAILER_LAUNCHERS.items():
        text = _read(name)
        assert "Model: $Model" in text, f"{name} must order a Model commit trailer"
        assert f"Agent-Id: {agent_id}" in text, f"{name} must order Agent-Id: {agent_id}"
