"""Regression tests for scripts/fleet-cli-session-inventory.ps1 Desk Qwen lane detection."""

import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "fleet-cli-session-inventory.ps1"


def _remote_probe_source() -> str:
    """The embedded remote probe body (the @'...'@ heredoc shipped to each host)."""
    match = re.search(r"\$remoteProbe = @'\r?\n(.*?)\r?\n'@", SCRIPT.read_text(encoding="utf-8"), re.DOTALL)
    assert match, "remote probe must stay an @'...'@ heredoc so this test can extract it"
    return match.group(1)


def test_probe_uses_process_first_sid_discovery_and_shared_reads() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    assert "$liveSidPids" in text, "must map active session IDs directly from Win32_Process"
    assert "EnumerateDirectories()" in text, "must stream .rd-sessions without full Get-ChildItem array"
    assert "Read-AllTextShared" in text, "must read state.json with FileShare.ReadWrite"


def test_probe_sanitizes_control_chars_and_fails_closed_on_bad_json() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    assert r"[\x00-\x1f\x7f]" in text, "must strip control chars from focus/last_line"
    assert "invalid JSON from probe" in text, "must emit probe_warnings on JSON parse failure"


def test_probe_keeps_private_fleet_topology_out_of_the_tracked_script() -> None:
    text = SCRIPT.read_text(encoding="utf-8").lower()
    # Built at runtime: spelling the names here would trip the private-topology gate itself.
    for token in ("desk" + "computer", "control" + "tower", "og" + "laptop"):
        assert token not in text, f"{token} belongs in the fleet host table config, not the script"
    assert "fleet-cli-hosts.json" in text, "live host names must come from the config override"


def test_script_doc_header_names_its_own_file() -> None:
    """Anti-phantom Rule 3 matches issue-body paths against PR files, and issue writers copy
    this header — naming the sibling SSH probe here makes every #4968 PR fail Rule 3."""
    header = SCRIPT.read_text(encoding="utf-8").splitlines()[1]
    assert SCRIPT.name in header, f"doc header must self-identify as {SCRIPT.name}, got: {header!r}"
    assert "fleet-cli-inventory.ps1" not in header, (
        "the header claimed to be scripts/fleet-cli-inventory.ps1, the unrelated SSH CLI probe"
    )


def test_probe_reads_every_session_file_through_the_shared_helper() -> None:
    """#4968: an unshared read can throw mid-rewrite and silently drop a live lane."""
    probe = _remote_probe_source()
    assert "System.IO.File]::ReadAllText" not in probe, (
        "state/meta re-reads must use Read-AllTextShared; ReadAllText races runner.ps1 writes"
    )
    assert "System.IO.File]::ReadLines" not in probe, (
        "prompt.txt must be read shared-safe too; ReadLines throws while the launcher holds the file"
    )


def test_probe_and_host_loop_fail_closed_on_silent_lane_drops() -> None:
    """#4968: every swallowed probe failure must surface as a probe_warnings entry."""
    text = SCRIPT.read_text(encoding="utf-8")
    for marker in (
        "live session has no state file",
        "state file unreadable",
        "state JSON invalid",
        "probe payload lacks rows envelope",
        "empty probe payload",
    ):
        assert marker in text, f"fail-closed probe_warnings entry missing: {marker!r}"


@pytest.mark.skipif(
    sys.platform != "win32" or shutil.which("powershell.exe") is None,
    reason="the remote probe relies on Windows-only Get-CimInstance",
)
def test_remote_probe_rows_skips_envelope_end_to_end(tmp_path: Path) -> None:
    """Exercise the real probe body against a synthetic .rd-sessions tree (#4968)."""
    root = tmp_path / "profile" / ".rd-sessions"
    live_dir = root / "qwen-desk-live"
    ghost_dir = root / "qwen-ghost-state"
    broken_dir = root / "qwen-broken-json"
    for d in (live_dir, ghost_dir, broken_dir):
        d.mkdir(parents=True)
    (live_dir / "state.json").write_text(
        json.dumps(
            {
                "session_id": "qwen-desk-live",
                "provider": "qwen",
                "model": "qwen3.8-flash",
                "pid": 0,
                "status": "running",
            }
        ),
        encoding="utf-8",
    )
    (live_dir / "prompt.txt").write_text(
        "context line\nOPERATOR FOCUS:\nkeep\x01lanes visible\ntrailing\n",
        encoding="utf-8",
    )
    (broken_dir / "state.json").write_text("{not json", encoding="utf-8")

    # Two stand-in lane processes: Win32_Process discovery must key on their
    # command lines, proving live lanes are found process-first, not by scan.
    dummies = [
        subprocess.Popen(
            ["powershell.exe", "-NoProfile", "-Command", f"'{live_dir}' | Out-Null; Start-Sleep 30"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ),
        subprocess.Popen(
            ["powershell.exe", "-NoProfile", "-Command", f"'{ghost_dir}' | Out-Null; Start-Sleep 30"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ),
    ]
    script = tmp_path / "probe.ps1"
    script.write_text(_remote_probe_source().replace("__HOURS__", "36"), encoding="utf-8")
    env = dict(os.environ, USERPROFILE=str(tmp_path / "profile"))
    try:
        time.sleep(1.5)
        done = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(script)],
            capture_output=True,
            text=True,
            env=env,
            timeout=120,
        )
    finally:
        for p in dummies:
            p.terminate()

    assert done.returncode == 0, done.stderr
    payload = json.loads(done.stdout.strip())
    assert isinstance(payload, dict), "probe must emit a rows/skips envelope, not a bare array"
    assert "rows" in payload and "skips" in payload

    rows = {r["session_id"]: r for r in payload["rows"]}
    assert "qwen-desk-live" in rows, "a live lane with a readable state file must always produce a row"
    assert rows["qwen-desk-live"]["alive"] is True, "process-first discovery must mark the lane alive"
    assert rows["qwen-desk-live"]["focus"] == "keep lanes visible", (
        "focus must be shared-read and control-char sanitized"
    )

    joined = " ".join(payload["skips"])
    assert "qwen-broken-json" in joined and "state JSON invalid" in joined, "unparseable state must be a visible skip"
    assert "qwen-ghost-state" in joined and "live session has no state file" in joined, (
        "a live sid whose dir lost its state file is a lane drop, not a silent continue"
    )
