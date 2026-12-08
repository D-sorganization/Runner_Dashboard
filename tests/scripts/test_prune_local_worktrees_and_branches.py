"""Contracts for scripts/prune_local_worktrees_and_branches.ps1 (issue 4928, 4995)."""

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


# --- New tests for issue #4995: squash-merge / worktree-remove skip gap ---


@pytest.mark.unit
def test_squash_merged_branch_delete_force(tmp_path: Path) -> None:
    """Branch with pr_merged=True must get action=delete_force, reason=pr_merged (issue #4995)."""
    if _pwsh() is None:
        pytest.skip("PowerShell is not installed")
    fixture = tmp_path / "fixture.json"
    fixture.write_text(
        json.dumps(
            [
                {
                    "repo": "Tools",
                    "name": "feat/squash-merged",
                    "kind": "branch",
                    "dirty": False,
                    "pid_alive": False,
                    "merged": False,
                    "pr_merged": True,
                    "tracking_gone": False,
                    "has_unpushed": False,
                    "checked_out_in_worktree": False,
                    "age_days": 5,
                }
            ]
        ),
        encoding="utf-8",
    )
    audit = tmp_path / "audit.json"
    result = _run(["-FixturePath", str(fixture), "-AuditPath", str(audit)])
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(audit.read_text(encoding="utf-8"))
    row = report["decisions"][0]
    assert row["action"] == "delete_force", f"expected delete_force, got {row}"
    assert row["reason"] == "pr_merged", f"expected pr_merged, got {row}"


@pytest.mark.unit
def test_tracking_gone_no_unpushed_delete_force(tmp_path: Path) -> None:
    """Branch with tracking_gone=True and has_unpushed=False must get action=delete_force (issue #4995)."""
    if _pwsh() is None:
        pytest.skip("PowerShell is not installed")
    fixture = tmp_path / "fixture.json"
    fixture.write_text(
        json.dumps(
            [
                {
                    "repo": "Tools",
                    "name": "feat/remote-deleted",
                    "kind": "branch",
                    "dirty": False,
                    "pid_alive": False,
                    "merged": False,
                    "pr_merged": False,
                    "tracking_gone": True,
                    "has_unpushed": False,
                    "checked_out_in_worktree": False,
                    "age_days": 5,
                }
            ]
        ),
        encoding="utf-8",
    )
    audit = tmp_path / "audit.json"
    result = _run(["-FixturePath", str(fixture), "-AuditPath", str(audit)])
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(audit.read_text(encoding="utf-8"))
    row = report["decisions"][0]
    assert row["action"] == "delete_force", f"expected delete_force, got {row}"
    assert row["reason"] == "tracking_gone", f"expected tracking_gone, got {row}"


@pytest.mark.unit
def test_tracking_gone_with_unpushed_keep(tmp_path: Path) -> None:
    """Branch with tracking_gone=True but has_unpushed=True must be kept (issue #4995)."""
    if _pwsh() is None:
        pytest.skip("PowerShell is not installed")
    fixture = tmp_path / "fixture.json"
    fixture.write_text(
        json.dumps(
            [
                {
                    "repo": "Tools",
                    "name": "feat/unpushed-work",
                    "kind": "branch",
                    "dirty": False,
                    "pid_alive": False,
                    "merged": False,
                    "pr_merged": False,
                    "tracking_gone": True,
                    "has_unpushed": True,
                    "checked_out_in_worktree": False,
                    "age_days": 5,
                }
            ]
        ),
        encoding="utf-8",
    )
    audit = tmp_path / "audit.json"
    result = _run(["-FixturePath", str(fixture), "-AuditPath", str(audit)])
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(audit.read_text(encoding="utf-8"))
    row = report["decisions"][0]
    assert row["action"] == "keep", f"expected keep, got {row}"
    assert row["reason"] == "unpushed_work", f"expected unpushed_work, got {row}"


@pytest.mark.unit
def test_checked_out_in_worktree_keep_despite_pr_merged(tmp_path: Path) -> None:
    """Branch checked out in a worktree must be kept even when pr_merged=True (issue #4995)."""
    if _pwsh() is None:
        pytest.skip("PowerShell is not installed")
    fixture = tmp_path / "fixture.json"
    fixture.write_text(
        json.dumps(
            [
                {
                    "repo": "Tools",
                    "name": "feat/checked-out",
                    "kind": "branch",
                    "dirty": False,
                    "pid_alive": False,
                    "merged": False,
                    "pr_merged": True,
                    "tracking_gone": False,
                    "has_unpushed": False,
                    "checked_out_in_worktree": True,
                    "age_days": 5,
                }
            ]
        ),
        encoding="utf-8",
    )
    audit = tmp_path / "audit.json"
    result = _run(["-FixturePath", str(fixture), "-AuditPath", str(audit)])
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(audit.read_text(encoding="utf-8"))
    row = report["decisions"][0]
    assert row["action"] == "keep", f"expected keep, got {row}"
    assert row["reason"] == "checked_out", f"expected checked_out, got {row}"


@pytest.mark.unit
def test_worktree_pr_merged_clean_delete_force(tmp_path: Path) -> None:
    """Worktree with pr_merged=True, clean, non-live must get action=delete_force (issue #4995)."""
    if _pwsh() is None:
        pytest.skip("PowerShell is not installed")
    fixture = tmp_path / "fixture.json"
    fixture.write_text(
        json.dumps(
            [
                {
                    "repo": "Tools",
                    "name": "feat/merged-wt",
                    "kind": "worktree",
                    "path": "C:/wt/merged-wt",
                    "dirty": False,
                    "pid_alive": False,
                    "merged": False,
                    "pr_merged": True,
                    "tracking_gone": False,
                    "has_unpushed": False,
                    "checked_out_in_worktree": False,
                    "age_days": 5,
                }
            ]
        ),
        encoding="utf-8",
    )
    audit = tmp_path / "audit.json"
    result = _run(["-FixturePath", str(fixture), "-AuditPath", str(audit)])
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(audit.read_text(encoding="utf-8"))
    row = report["decisions"][0]
    assert row["action"] == "delete_force", f"expected delete_force for worktree, got {row}"
    assert row["reason"] == "pr_merged", f"expected pr_merged, got {row}"


@pytest.mark.unit
def test_apply_uses_force_flag_for_delete_force_action(tmp_path: Path) -> None:
    """In -Apply + fixture mode, delete_force items appear in removed list (issue #4995)."""
    if _pwsh() is None:
        pytest.skip("PowerShell is not installed")
    fixture = tmp_path / "fixture.json"
    fixture.write_text(
        json.dumps(
            [
                {
                    "repo": "Tools",
                    "name": "feat/squash",
                    "kind": "branch",
                    "dirty": False,
                    "pid_alive": False,
                    "merged": False,
                    "pr_merged": True,
                    "tracking_gone": False,
                    "has_unpushed": False,
                    "checked_out_in_worktree": False,
                    "age_days": 5,
                }
            ]
        ),
        encoding="utf-8",
    )
    audit = tmp_path / "audit.json"
    result = _run(["-FixturePath", str(fixture), "-AuditPath", str(audit), "-Apply"])
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(audit.read_text(encoding="utf-8"))
    assert report["dry_run"] is False
    assert len(report["removed"]) == 1
    assert report["removed"][0]["name"] == "feat/squash"
    assert report["removed"][0]["kind"] == "branch"
