"""Contracts for scripts/prune_local_worktrees_and_branches.ps1 (issue 4928)."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "prune_local_worktrees_and_branches.ps1"


def _pwsh() -> str | None:
    return shutil.which("pwsh") or shutil.which("powershell")


def _run(args: list[str]) -> subprocess.CompletedProcess[str]:
    pwsh = _pwsh()
    assert pwsh is not None
    return subprocess.run([pwsh, "-NoProfile", "-File", str(_SCRIPT), *args], capture_output=True, text=True)


@pytest.mark.unit
def test_script_parses() -> None:
    pwsh = _pwsh()
    if pwsh is None:
        pytest.skip("PowerShell is not installed")
    probe = (
        f"$errors = $null; $tokens = $null; "
        f"[void][System.Management.Automation.Language.Parser]::ParseFile('{_SCRIPT}', [ref]$tokens, [ref]$errors); "
        f"if ($errors) {{ $errors | ForEach-Object {{ $_.ToString() }}; exit 1 }}"
    )
    result = subprocess.run([pwsh, "-NoProfile", "-Command", probe], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.unit
def test_fixture_dry_run_keeps_protected_dirty_live_and_excluded_checkout(tmp_path: Path) -> None:
    if _pwsh() is None:
        pytest.skip("PowerShell is not installed")
    fixture = tmp_path / "fixture.json"
    fixture.write_text(
        json.dumps(
            [
                {"repo": "Tools", "name": "main", "kind": "branch", "dirty": False, "pid_alive": False, "merged": True, "age_days": 30},
                {"repo": "Tools", "name": "release/1", "kind": "branch", "dirty": False, "pid_alive": False, "merged": False, "age_days": 30},
                {"repo": "Tools", "name": "lane/pr-10507", "kind": "worktree", "path": "C:/wt/pr-10507", "dirty": False, "pid_alive": False, "merged": False, "age_days": 30},
                {"repo": "Tools", "name": "lane/pr-10633", "kind": "worktree", "path": "C:/wt/pr-10633", "dirty": False, "pid_alive": False, "merged": False, "age_days": 30},
                {"repo": "Tools", "name": "dirty/old", "kind": "worktree", "path": "C:/wt/dirty", "dirty": True, "pid_alive": False, "merged": False, "age_days": 30},
                {"repo": "Tools", "name": "live/old", "kind": "worktree", "path": "C:/wt/live", "dirty": False, "pid_alive": True, "merged": False, "age_days": 30},
                {"repo": "Tools", "name": "old/stale", "kind": "branch", "dirty": False, "pid_alive": False, "merged": False, "age_days": 20},
                {"repo": "Tools", "name": "young/merged", "kind": "branch", "dirty": False, "pid_alive": False, "merged": True, "age_days": 1},
                {"repo": "Brick", "name": "old/stale", "kind": "branch", "dirty": False, "pid_alive": False, "merged": False, "age_days": 40},  # pragma: allowlist private-topology
            ]
        ),
        encoding="utf-8",
    )
    audit = tmp_path / "audit.json"
    result = _run(["-FixturePath", str(fixture), "-AuditPath", str(audit)])
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(audit.read_text(encoding="utf-8"))
    reasons = {(row["repo"], row["name"]): row for row in report["decisions"]}
    assert reasons[("Tools", "main")]["reason"] == "protected"
    assert reasons[("Tools", "release/1")]["reason"] == "protected"
    assert reasons[("Tools", "lane/pr-10507")]["reason"] == "protected"
    assert reasons[("Tools", "lane/pr-10633")]["reason"] == "protected"
    assert reasons[("Tools", "dirty/old")]["reason"] == "dirty"
    assert reasons[("Tools", "live/old")]["reason"] == "active_pid"
    assert reasons[("Tools", "old/stale")]["action"] == "delete"
    assert reasons[("Tools", "young/merged")]["reason"] == "merged"
    assert reasons[("Brick", "old/stale")]["reason"] == "excluded"  # pragma: allowlist private-topology
    assert report["dry_run"] is True
    assert report["removed"] == []


@pytest.mark.unit
def test_fixture_apply_records_removals_without_using_apply_on_protected(tmp_path: Path) -> None:
    if _pwsh() is None:
        pytest.skip("PowerShell is not installed")
    fixture = tmp_path / "fixture.json"
    fixture.write_text(
        json.dumps(
            [
                {"repo": "Tools", "name": "old/stale", "kind": "branch", "dirty": False, "pid_alive": False, "merged": False, "age_days": 20},
                {"repo": "Tools", "name": "main", "kind": "branch", "dirty": False, "pid_alive": False, "merged": True, "age_days": 20},
            ]
        ),
        encoding="utf-8",
    )
    audit = tmp_path / "audit.json"
    result = _run(["-FixturePath", str(fixture), "-AuditPath", str(audit), "-Apply"])
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(audit.read_text(encoding="utf-8"))
    assert report["dry_run"] is False
    assert report["removed"] == [{"repo": "Tools", "name": "old/stale", "kind": "branch"}]
