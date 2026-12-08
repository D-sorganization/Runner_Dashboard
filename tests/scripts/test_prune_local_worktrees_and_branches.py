"""Contracts for scripts/prune_local_worktrees_and_branches.ps1 (issue 4928)."""

from __future__ import annotations

import json
import os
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


# A worktree whose git metadata is unreadable is skipped, never deleted.
UNREADABLE_REASON = "git_error"


def _run_repo_roots(
    roots: list[Path],
    audit: Path,
    *,
    apply: bool = False,
    env: dict[str, str] | None = None,
    prelude: str = "",
) -> subprocess.CompletedProcess[str]:
    """Drive the -RepoRoot scan path; -Command is used so an array binds."""
    pwsh = _pwsh()
    assert pwsh is not None
    joined = ", ".join(f"'{root.as_posix()}'" for root in roots)
    command = f"{prelude}& '{_SCRIPT.as_posix()}' -RepoRoot {joined} -AuditPath '{audit.as_posix()}'"
    if apply:
        command += " -Apply"
    return subprocess.run(
        [pwsh, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", command],
        capture_output=True,
        text=True,
        env=env,
    )


def _decisions(audit: Path) -> dict[tuple[str, str], dict[str, object]]:
    report = json.loads(audit.read_text(encoding="utf-8"))
    return {(row["repo"], row["name"]): row for row in report["decisions"]}


def _break_worktree(worktree: Path) -> None:
    """Leave the directory in place but destroy the git handle inside it."""
    gitfile = worktree / ".git"
    assert gitfile.exists(), "fixture must create a linked worktree before breaking it"
    gitfile.unlink()


def _cim_shim(module_root: Path, counter: Path) -> Path:
    """Write a module whose Get-CimInstance tallies calls into counter."""
    shim_dir = module_root / "CimShim"
    shim_dir.mkdir(parents=True, exist_ok=True)
    (shim_dir / "CimShim.psm1").write_text(
        textwrap.dedent(f"""\
        function Get-CimInstance {{
            param([string]$ClassName, [string]$ErrorAction)
            $count = 0
            $cf = '{counter.as_posix()}'
            if (Test-Path $cf) {{ $count = [int](Get-Content $cf) }}
            Set-Content -Path $cf -Value ($count + 1)
            return @()
        }}
        Export-ModuleMember -Function Get-CimInstance
        """),
        encoding="utf-8",
    )
    return module_root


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
    # A None cwd would silently run git in the developer's own checkout.
    assert isinstance(cwd, Path) and cwd.is_dir(), f"git needs an existing cwd: {cwd!r}"
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def _make_bare_repo(path: Path, *, gitignore: str = "", commit_date: str | None = None) -> Path:
    """Create a minimal bare-ish git repo with one commit on main."""
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Test")
    (path / "README.md").write_text("init")
    if gitignore:
        (path / ".gitignore").write_text(gitignore)
    _git(path, "add", "-A")
    if commit_date is None:
        _git(path, "commit", "-m", "init")
    else:
        subprocess.run(
            ["git", "commit", "-m", "init"],
            cwd=path,
            check=True,
            capture_output=True,
            env={**os.environ, "GIT_AUTHOR_DATE": commit_date, "GIT_COMMITTER_DATE": commit_date},
        )
    return path


def _detach_upstream(repo: Path, remote: Path, branch: str) -> None:
    """Push a branch, then delete it from the remote so it shows [gone]."""
    _git(repo, "remote", "add", "origin", remote.as_posix())
    _git(repo, "push", "origin", "main")
    _git(repo, "push", "-u", "origin", branch)
    _git(repo, "push", "origin", "--delete", branch)
    _git(repo, "fetch", "--prune", "origin")


def _bare_remote(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "--bare", "-b", "main", str(path)],
        check=True,
        capture_output=True,
    )
    return path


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
    """Bug 4953-2: Get-CimInstance Win32_Process must run at most once per sweep,
    whatever the number of worktrees or roots. Verified with a counting shim module."""
    pwsh = _pwsh()
    if pwsh is None:
        pytest.skip("PowerShell is not installed")
    if shutil.which("git") is None:
        pytest.skip("git is not installed")

    # Two roots, each with worktrees: the sweep must scan processes once, not per root or per worktree.
    repo = tmp_path / "CountRepo"
    _make_bare_repo(repo)
    for i in range(2):
        wt = tmp_path / f"wt{i}"
        _git(repo, "worktree", "add", str(wt), "-b", f"feature/wt{i}")
    second = tmp_path / "CountRepoB"
    _make_bare_repo(second)
    _git(second, "worktree", "add", str(tmp_path / "wtB"), "-b", "feature/wtB")

    counter_file = tmp_path / "cim_count.txt"
    modules = _cim_shim(tmp_path / "PSModules", counter_file)

    audit = tmp_path / "audit.json"
    result = _run_repo_roots(
        [repo, second],
        audit,
        env={**os.environ, "PSModulePath": str(modules)},
        prelude="Import-Module CimShim -Force; ",
    )
    assert result.returncode == 0, result.stdout + result.stderr

    assert counter_file.exists(), "the Get-CimInstance shim never ran, so the count proved nothing"
    count = int(counter_file.read_text(encoding="utf-8").strip())
    assert count <= 1, f"Get-CimInstance called {count} times; expected at most 1"


@pytest.mark.unit
def test_broken_worktree_is_not_marked_for_deletion(tmp_path: Path) -> None:
    """Bug 4953-1: an unreadable worktree must fail closed.

    git status cannot answer for a broken worktree, so the sweep must not read
    that silence as "clean" and queue the worktree for deletion.
    """
    if _pwsh() is None:
        pytest.skip("PowerShell is not installed")
    if shutil.which("git") is None:
        pytest.skip("git is not installed")

    repo = _make_bare_repo(tmp_path / "FailClosedRepo")
    broken = tmp_path / "broken-merged-wt"
    _git(repo, "worktree", "add", str(broken), "-b", "topic/merged")
    _break_worktree(broken)

    audit = tmp_path / "audit.json"
    result = _run_repo_roots([repo], audit)
    assert result.returncode == 0, result.stdout + result.stderr
    assert audit.exists(), "a broken worktree must not stop the audit from being written"

    row = _decisions(audit)[("FailClosedRepo", "topic/merged")]
    assert row["action"] != "delete", f"unreadable worktree was queued for deletion: {row}"
    assert row["action"] == "keep"
    assert row["reason"] == UNREADABLE_REASON


@pytest.mark.unit
def test_apply_survives_broken_worktree_and_finishes_the_sweep(tmp_path: Path) -> None:
    """Bug 4953-1: a failed removal must not abort the remaining repos.

    The removal path threw on a non-zero git exit, which under
    $ErrorActionPreference = Stop ended the whole sweep: exit code 1, no audit
    file, and a healthy sibling repo left unpruned.
    """
    if _pwsh() is None:
        pytest.skip("PowerShell is not installed")
    if shutil.which("git") is None:
        pytest.skip("git is not installed")

    broken_repo = _make_bare_repo(tmp_path / "BrokenRepo")
    broken = tmp_path / "broken-merged-wt"
    _git(broken_repo, "worktree", "add", str(broken), "-b", "topic/merged")
    _break_worktree(broken)

    healthy_repo = _make_bare_repo(tmp_path / "HealthyRepo")
    healthy = tmp_path / "healthy-wt"
    _git(healthy_repo, "worktree", "add", str(healthy), "-b", "topic/clean")

    audit = tmp_path / "audit.json"
    result = _run_repo_roots([broken_repo, healthy_repo], audit, apply=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert audit.exists(), "the sweep aborted before writing the audit"

    rows = _decisions(audit)
    assert rows[("BrokenRepo", "topic/merged")]["reason"] == UNREADABLE_REASON
    assert rows[("BrokenRepo", "topic/merged")]["action"] == "keep"
    assert broken.is_dir(), "a broken worktree must be left on disk"
    assert not healthy.exists(), "the sibling repo must still be pruned after a broken one"
    assert {"BrokenRepo", "HealthyRepo"} <= {row[0] for row in rows}


@pytest.mark.unit
def test_unreadable_fixture_item_is_kept(tmp_path: Path) -> None:
    """The git_error contract is decision logic, so it holds for fixtures too."""
    if _pwsh() is None:
        pytest.skip("PowerShell is not installed")
    fixture = tmp_path / "fixture.json"
    fixture.write_text(
        json.dumps(
            [
                {"repo": "Tools", "name": "lane/broken", "kind": "worktree", "path": "C:/wt/broken",
                 "unreadable": True, "dirty": False, "pid_alive": False, "merged": True, "age_days": 30},
                {"repo": "Tools", "name": "lane/readable", "kind": "worktree", "path": "C:/wt/readable",
                 "dirty": False, "pid_alive": False, "merged": True, "age_days": 30},
            ]
        ),
        encoding="utf-8",
    )
    audit = tmp_path / "audit.json"
    result = _run(["-FixturePath", str(fixture), "-AuditPath", str(audit)])
    assert result.returncode == 0, result.stdout + result.stderr
    rows = _decisions(audit)
    assert rows[("Tools", "lane/broken")] == {
        "repo": "Tools", "name": "lane/broken", "path": "C:/wt/broken",
        "kind": "worktree", "action": "keep", "reason": UNREADABLE_REASON,
    }
    assert rows[("Tools", "lane/readable")]["action"] == "delete"


@pytest.mark.unit
def test_squash_merged_branch_deleted_on_apply(tmp_path: Path) -> None:
    """Bug 4995-1: squash-merged branches must be deleted on -Apply.

    git merge --squash does not create a merge-base ancestry, so
    git branch -d refuses to delete the branch. The script must detect
    squash-merged (or gone-upstream, no unpushed commits) branches and
    force-delete them with git branch -D.
    """
    if _pwsh() is None:
        pytest.skip("PowerShell is not installed")
    if shutil.which("git") is None:
        pytest.skip("git is not installed")

    repo = _make_bare_repo(tmp_path / "SquashRepo")

    # Create feature branch with one commit, dated 20 days ago so age > 14 threshold.
    # _git() has no env param, so use subprocess.run directly for the commit.
    old_date = "2026-11-17T00:00:00+00:00"
    env_old = {**os.environ, "GIT_AUTHOR_DATE": old_date, "GIT_COMMITTER_DATE": old_date}
    _git(repo, "checkout", "-b", "feature/squash-me")
    (repo / "feature.txt").write_text("feature work")
    _git(repo, "add", "feature.txt")
    subprocess.run(
        ["git", "commit", "-m", "feature work"],
        cwd=repo, check=True, capture_output=True, env=env_old,
    )

    # Squash-merge into main — creates no ancestry so git branch -d refuses
    _git(repo, "checkout", "main")
    _git(repo, "merge", "--squash", "feature/squash-me")
    _git(repo, "commit", "-m", "squash feature/squash-me")

    # Set up a separate bare remote so deleting there does not remove the local branch.
    # Using the working repo as its own origin would cause `push --delete` to also
    # remove the local ref (since origin IS refs/heads), leaving for-each-ref blind.
    remote = tmp_path / "SquashRepo.git"
    remote.mkdir()
    subprocess.run(
        ["git", "init", "--bare", "-b", "main", str(remote)],
        check=True, capture_output=True,
    )
    _git(repo, "remote", "add", "origin", remote.as_posix())
    _git(repo, "push", "origin", "main")
    # -u sets the upstream tracking ref on feature/squash-me → origin/feature/squash-me
    _git(repo, "push", "-u", "origin", "feature/squash-me")
    # Delete from the bare remote only — local branch survives with [gone] upstream
    _git(repo, "push", "origin", "--delete", "feature/squash-me")
    # Prune stale remote-tracking refs so git branch -vv shows [gone]
    _git(repo, "fetch", "--prune", "origin")

    audit = tmp_path / "audit.json"
    result = _run_repo_roots([repo], audit, apply=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert audit.exists()

    rows = _decisions(audit)
    assert ("SquashRepo", "feature/squash-me") in rows, f"branch not in audit: {list(rows.keys())}"
    row = rows[("SquashRepo", "feature/squash-me")]
    assert row["action"] == "pruned", f"squash-merged branch was not deleted: {row}"

    # Branch must actually be gone from the repo
    remaining = subprocess.run(
        ["git", "branch", "--list", "feature/squash-me"],
        cwd=repo, capture_output=True, text=True,
    )
    assert remaining.stdout.strip() == "", "branch still exists after apply"


@pytest.mark.unit
def test_stale_worktree_force_removed_on_apply(tmp_path: Path) -> None:
    """Bug 4995-2: stale, clean worktrees must be force-removed on -Apply.

    The worktree is clean, non-live and unprotected, so the script must
    remove it with `git worktree remove --force`. A worktree carrying
    untracked files is dirty per issue 4995 and is covered by the
    dirty-worktree skip test instead.
    """
    if _pwsh() is None:
        pytest.skip("PowerShell is not installed")
    if shutil.which("git") is None:
        pytest.skip("git is not installed")

    repo = _make_bare_repo(tmp_path / "StaleWtRepo")

    stale_wt = tmp_path / "stale-wt"
    _git(repo, "worktree", "add", str(stale_wt), "-b", "topic/stale")

    audit = tmp_path / "audit.json"
    result = _run_repo_roots([repo], audit, apply=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert audit.exists()

    rows = _decisions(audit)
    assert ("StaleWtRepo", "topic/stale") in rows, f"worktree not in audit: {list(rows.keys())}"
    row = rows[("StaleWtRepo", "topic/stale")]
    assert row["action"] == "pruned", f"stale worktree was not removed: {row}"
    assert not stale_wt.exists(), "worktree directory still exists after apply"


@pytest.mark.unit
def test_gone_branch_with_unpushed_commit_survives_apply(tmp_path: Path) -> None:
    """Bug 4999-1: a [gone] upstream does not prove the work landed.

    The branch carries a commit that never reached main or any remote, so
    deleting it on -Apply would destroy the only copy. It is also older than
    the stale threshold, so the age rule must not delete it either.
    """
    if _pwsh() is None:
        pytest.skip("PowerShell is not installed")
    if shutil.which("git") is None:
        pytest.skip("git is not installed")

    repo = _make_bare_repo(tmp_path / "GoneRepo")
    old_date = "2026-11-01T00:00:00+00:00"
    _git(repo, "checkout", "-b", "feature/unique")
    (repo / "unique.txt").write_text("work that exists only here")
    _git(repo, "add", "unique.txt")
    subprocess.run(
        ["git", "commit", "-m", "unique work"],
        cwd=repo,
        check=True,
        capture_output=True,
        env={**os.environ, "GIT_AUTHOR_DATE": old_date, "GIT_COMMITTER_DATE": old_date},
    )
    _detach_upstream(repo, _bare_remote(tmp_path / "GoneRepo.git"), "feature/unique")
    # The branch is only interesting once it is not the primary checkout.
    _git(repo, "checkout", "main")

    audit = tmp_path / "audit.json"
    result = _run_repo_roots([repo], audit, apply=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert audit.exists()

    rows = _decisions(audit)
    assert ("GoneRepo", "feature/unique") in rows, f"branch not in audit: {list(rows.keys())}"
    row = rows[("GoneRepo", "feature/unique")]
    assert row["action"] == "keep", f"branch holding unique work was deleted: {row}"
    assert row["reason"] == "unpushed_commits"

    remaining = subprocess.run(
        ["git", "branch", "--list", "feature/unique"],
        cwd=repo,
        capture_output=True,
        text=True,
    )
    assert remaining.stdout.strip() != "", "branch holding unique work no longer exists"


@pytest.mark.unit
def test_non_regenerable_ignored_file_blocks_worktree_removal(tmp_path: Path) -> None:
    """Bug 4999-2: force-removing a worktree destroys ignored files.

    ``git status --porcelain`` reports clean for ignored paths, so a local
    ``.env`` was lost with the directory. Unknown ignored paths must block
    removal (fail closed), matching backend/worktree_ignored_policy.py.
    """
    if _pwsh() is None:
        pytest.skip("PowerShell is not installed")
    if shutil.which("git") is None:
        pytest.skip("git is not installed")

    repo = _make_bare_repo(
        tmp_path / "IgnoredRepo",
        gitignore=".env\n",
        commit_date="2026-11-01T00:00:00+00:00",
    )
    worktree = tmp_path / "ignored-wt"
    _git(repo, "worktree", "add", str(worktree), "-b", "topic/ignored")
    secret = worktree / ".env"
    secret.write_text("API_TOKEN=keep-me\n")

    audit = tmp_path / "audit.json"
    result = _run_repo_roots([repo], audit, apply=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert audit.exists()

    rows = _decisions(audit)
    assert ("IgnoredRepo", "topic/ignored") in rows, f"worktree not in audit: {list(rows.keys())}"
    row = rows[("IgnoredRepo", "topic/ignored")]
    assert row["action"] == "keep", f"worktree with ignored data was removed: {row}"
    assert row["reason"] == "ignored_files"
    assert worktree.is_dir(), "worktree directory holding ignored data was deleted"
    assert secret.exists(), "ignored file was destroyed with the worktree"


@pytest.mark.unit
def test_regenerable_ignored_debris_does_not_block_removal(tmp_path: Path) -> None:
    """Allowlisted build debris is disposable; the sweep must still prune it."""
    if _pwsh() is None:
        pytest.skip("PowerShell is not installed")
    if shutil.which("git") is None:
        pytest.skip("git is not installed")

    repo = _make_bare_repo(
        tmp_path / "DebrisRepo",
        gitignore="node_modules/\n",
        commit_date="2026-11-01T00:00:00+00:00",
    )
    worktree = tmp_path / "debris-wt"
    _git(repo, "worktree", "add", str(worktree), "-b", "topic/debris")
    (worktree / "node_modules").mkdir()
    (worktree / "node_modules" / "left-pad.js").write_text("module.exports = 1;\n")

    audit = tmp_path / "audit.json"
    result = _run_repo_roots([repo], audit, apply=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert audit.exists()

    rows = _decisions(audit)
    row = rows[("DebrisRepo", "topic/debris")]
    assert row["action"] == "pruned", f"regenerable debris blocked the prune: {row}"
    assert not worktree.exists(), "worktree with only regenerable debris still exists"


@pytest.mark.unit
def test_fixture_ignored_and_unpushed_items_are_kept(tmp_path: Path) -> None:
    """The new safety reasons are decision logic, so fixtures must honour them."""
    if _pwsh() is None:
        pytest.skip("PowerShell is not installed")
    fixture = tmp_path / "fixture.json"
    fixture.write_text(
        json.dumps(
            [
                {"repo": "Tools", "name": "lane/ignored", "kind": "worktree",
                 "path": "C:/wt/ignored", "dirty": False, "ignored": True,
                 "pid_alive": False, "merged": False, "age_days": 30},
                {"repo": "Tools", "name": "gone/unique", "kind": "branch",
                 "dirty": False, "pid_alive": False, "merged": False,
                 "unpushed": True, "age_days": 30},
            ]
        ),
        encoding="utf-8",
    )
    audit = tmp_path / "audit.json"
    result = _run(["-FixturePath", str(fixture), "-AuditPath", str(audit)])
    assert result.returncode == 0, result.stdout + result.stderr
    rows = _decisions(audit)
    assert rows[("Tools", "lane/ignored")]["action"] == "keep"
    assert rows[("Tools", "lane/ignored")]["reason"] == "ignored_files"
    assert rows[("Tools", "gone/unique")]["action"] == "keep"
    assert rows[("Tools", "gone/unique")]["reason"] == "unpushed_commits"

