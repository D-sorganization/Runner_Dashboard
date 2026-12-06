"""Contracts for scripts/prune_local_worktrees_and_branches.ps1 (issue 4928)."""

from __future__ import annotations

import json
import shutil
import subprocess
import textwrap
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


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def _make_bare_repo(path: Path) -> None:
    """Create a minimal bare-ish git repo with one commit on main."""
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Test")
    (path / "README.md").write_text("init")
    _git(path, "add", "README.md")
    _git(path, "commit", "-m", "init")


@pytest.mark.unit
def test_broken_worktree_is_skipped_not_fatal(tmp_path: Path) -> None:
    """Bug 4953-1: a worktree whose git metadata is broken must be logged/skipped
    without aborting the sweep — exit code must be 0 and other items still processed."""
    pwsh = _pwsh()
    if pwsh is None:
        pytest.skip("PowerShell is not installed")
    if shutil.which("git") is None:
        pytest.skip("git is not installed")

    repo = tmp_path / "TestRepo"
    _make_bare_repo(repo)

    # Add a healthy linked worktree on a feature branch
    healthy_wt = tmp_path / "healthy-wt"
    _git(repo, "worktree", "add", str(healthy_wt), "-b", "feature/healthy")

    # Add a second linked worktree then corrupt it so git cannot read it
    broken_wt = tmp_path / "broken-wt"
    _git(repo, "worktree", "add", str(broken_wt), "-b", "feature/broken")
    # Corrupt the linked worktree by deleting its .git file
    gitfile = broken_wt / ".git"
    if gitfile.exists():
        gitfile.unlink()

    audit = tmp_path / "audit.json"
    result = subprocess.run(
        [pwsh, "-NoProfile", "-File", str(_SCRIPT), "-RepoRoot", str(repo), "-AuditPath", str(audit)],
        capture_output=True,
        text=True,
    )
    # Must not abort
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(audit.read_text(encoding="utf-8"))
    names = {row["name"] for row in report["decisions"]}
    # Healthy branch must still appear
    assert "feature/healthy" in names
    # The sweep completed with dry_run=True
    assert report["dry_run"] is True


@pytest.mark.unit
def test_cim_instance_called_at_most_once_per_sweep(tmp_path: Path) -> None:
    """Bug 4953-2: Get-CimInstance Win32_Process must be hoisted outside the
    per-worktree loop so it is called at most once regardless of worktree count.
    We verify by injecting a counting shim via a module file on PSModulePath."""
    pwsh = _pwsh()
    if pwsh is None:
        pytest.skip("PowerShell is not installed")
    if shutil.which("git") is None:
        pytest.skip("git is not installed")

    # Build a mini repo with two linked worktrees so the loop runs at least twice
    repo = tmp_path / "CountRepo"
    _make_bare_repo(repo)
    for i in range(2):
        wt = tmp_path / f"wt{i}"
        _git(repo, "worktree", "add", str(wt), "-b", f"feature/wt{i}")

    # Shim module that overrides Get-CimInstance and writes a counter file
    counter_file = tmp_path / "cim_count.txt"
    shim_dir = tmp_path / "PSModules" / "CimShim"
    shim_dir.mkdir(parents=True)
    shim_psm1 = shim_dir / "CimShim.psm1"
    shim_psm1.write_text(
        textwrap.dedent(f"""\
        function Get-CimInstance {{
            param([string]$ClassName, [string]$ErrorAction)
            $count = 0
            $cf = '{counter_file.as_posix()}'
            if (Test-Path $cf) {{ $count = [int](Get-Content $cf) }}
            Set-Content -Path $cf -Value ($count + 1)
            return @()
        }}
        Export-ModuleMember -Function Get-CimInstance
        """),
        encoding="utf-8",
    )

    audit = tmp_path / "audit.json"
    result = subprocess.run(
        [
            pwsh, "-NoProfile",
            "-Command",
            f"Import-Module CimShim -Force; & '{_SCRIPT}' -RepoRoot '{repo}' -AuditPath '{audit}'",
        ],
        capture_output=True,
        text=True,
        env={**__import__("os").environ, "PSModulePath": str(shim_dir.parent)},
    )
    assert result.returncode == 0, result.stdout + result.stderr

    if counter_file.exists():
        count = int(counter_file.read_text(encoding="utf-8").strip())
        assert count <= 1, f"Get-CimInstance called {count} times; expected at most 1"
