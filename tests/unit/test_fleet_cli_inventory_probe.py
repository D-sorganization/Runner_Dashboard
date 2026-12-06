"""Regression tests for scripts/fleet-cli-session-inventory.ps1 Desk Qwen lane detection."""

from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "fleet-cli-session-inventory.ps1"


def test_probe_uses_process_first_sid_discovery_and_shared_reads() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    assert "$liveSidPids" in text, "must map active session IDs directly from Win32_Process"
    assert "EnumerateDirectories()" in text, "must stream .rd-sessions without full Get-ChildItem array"
    assert "Read-AllTextShared" in text, "must read state.json with FileShare.ReadWrite"


def test_probe_sanitizes_control_chars_and_fails_closed_on_bad_json() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    assert r"[\x00-\x1f\x7f]" in text, "must strip control chars from focus/last_line"
    assert "invalid JSON from probe" in text, "must emit probe_warnings on JSON parse failure"
