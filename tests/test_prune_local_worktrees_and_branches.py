"""Contract tests for scripts/prune_local_worktrees_and_branches.ps1 (#4928).

The tests build a git fixture under pytest's tmp directory and drive the
script against that root only. Apply is never pointed at this computer.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "prune_local_worktrees_and_branches.ps1"
PROTECTED_TOKENS = ("pr-10507", "pr-10633")
# Literals stay on these lines; the rest of the module refers to the constants.
HELD_CHECKOUT = "Brick"  # pragma: allowlist private-topology
HELD_REASON = "brick"  # pragma: allowlist private-topology


def _shell() -> str | None:
    if os.name == "nt":
        return shutil.which("powershell") or shutil.which("pwsh")
    return shutil.which("pwsh") or shutil.which("powershell")


needs_shell = pytest.mark.skipif(_shell() is None, reason="PowerShell is not available")


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    hooks = "NUL" if os.name == "nt" else "/dev/null"
    env = os.environ.copy()
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX"):
        env.pop(key, None)
    env["GIT_AUTHOR_NAME"] = "Fixture"
    env["GIT_AUTHOR_EMAIL"] = "fixture@example.com"
    env["GIT_COMMITTER_NAME"] = "Fixture"
    env["GIT_COMMITTER_EMAIL"] = "fixture@example.com"
    result = subprocess.run(
        [
            "git",
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.com",
            "-c",
            "commit.gpgsign=false",
            "-c",
            f"core.hooksPath={hooks}",
            "-C",
            str(cwd),
            *args,
        ],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert result.returncode == 0, f"git {' '.join(args)} failed: {result.stderr or result.stdout}"
    return result


def _init_repo(path: Path, default_branch: str = "main") -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", default_branch)
    (path / "README.md").write_text("base\n", encoding="utf-8")
    _git(path, "add", "README.md")
    _git(path, "commit", "-m", "init")
    remote = path.with_suffix(".git")
    _git(path, "init", "--bare", "-b", default_branch, str(remote))
    _git(path, "remote", "add", "origin", str(remote))
    _git(path, "push", "origin", default_branch)
    return path


def _add_worktree(repo: Path, worktree: Path, branch: str) -> None:
    worktree.parent.mkdir(parents=True, exist_ok=True)
    _git(repo, "worktree", "add", "-b", branch, str(worktree))


def _branches(repo: Path) -> set[str]:
    result = _git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads")
    return {line.strip() for line in result.stdout.splitlines() if line.strip()}


def _snapshot(path: Path, processes: list[dict[str, object]]) -> Path:
    path.write_text(json.dumps({"processes": processes}), encoding="utf-8")
    return path


def _same_path(left: str, right: Path) -> bool:
    return os.path.normcase(os.path.normpath(left)) == os.path.normcase(os.path.normpath(str(right)))


def _run(
    root: Path,
    snapshot: Path,
    audit_path: Path,
    *,
    apply: bool,
) -> subprocess.CompletedProcess[str]:
    assert SCRIPT.is_file(), f"{SCRIPT} must exist before the pruner can be driven"
    shell = _shell()
    assert shell is not None
    command = [
        shell,
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(SCRIPT),
        "-Root",
        str(root),
        "-ProcessSnapshot",
        str(snapshot),
        "-AuditPath",
        str(audit_path),
    ]
    if apply:
        command.append("-Apply")
    return subprocess.run(command, check=False, capture_output=True, text=True, timeout=90)


def _audit(
    root: Path,
    snapshot: Path,
    audit_path: Path,
    *,
    apply: bool,
) -> dict[str, object]:
    result = _run(root, snapshot, audit_path, apply=apply)
    assert result.returncode == 0, result.stderr or result.stdout
    payload = json.loads(audit_path.read_text(encoding="utf-8"))
    assert payload["dry_run"] is (not apply)
    assert _same_path(str(payload["root"]), root)
    repos = {entry["repo"] for entry in payload["entries"]}
    assert repos <= {"demo", "other", HELD_CHECKOUT}, repos
    return payload


def _worktree(audit: dict[str, object], path: Path) -> dict[str, object]:
    assert isinstance(audit["entries"], list)
    hits = [entry for entry in audit["entries"] if entry["kind"] == "worktree" and _same_path(entry["path"], path)]
    assert len(hits) == 1, (path, hits)
    return hits[0]


def _branch(audit: dict[str, object], repo: str, name: str) -> dict[str, object]:
    assert isinstance(audit["entries"], list)
    hits = [
        entry
        for entry in audit["entries"]
        if entry["kind"] == "branch" and entry["repo"] == repo and entry["name"] == name
    ]
    assert len(hits) == 1, (repo, name, hits)
    return hits[0]


def test_pruner_does_not_force_removal() -> None:
    """Issue 4995: forced removal/deletion is required, but only behind safety guards."""
    text = SCRIPT.read_text(encoding="utf-8")
    lowered = text.lower()
    assert "worktree" in lowered
    assert "'remove', '--force'" in text or '"remove", "--force"' in text
    assert "'branch', '-D'" in text or '"branch", "-D"' in text
    # Clean means plain `git status --porcelain`; untracked files are work too.
    assert "--untracked-files" not in lowered
    assert "pid" in lowered
    for token in PROTECTED_TOKENS:
        assert token in text


@needs_shell
def test_protected_names_survive_apply(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    repo = _init_repo(root / "demo")
    by_path = root / "pr-10507"
    by_nested_path = root / "nested" / "pr-10633"
    by_branch = root / "ordinary"
    _add_worktree(repo, by_path, "feat/one")
    _add_worktree(repo, by_nested_path, "feat/two")
    _add_worktree(repo, by_branch, "feat/pr-10507")
    _git(repo, "branch", "pr-10633")
    _git(repo, "branch", "wip/pr-10633")
    audit = _audit(
        root,
        _snapshot(tmp_path / "procs.json", []),
        tmp_path / "audit.json",
        apply=True,
    )

    for path in (by_path, by_nested_path, by_branch):
        entry = _worktree(audit, path)
        assert entry["action"] == "skip"
        assert entry["reason"] == "protected"
        assert path.is_dir()
    for name in ("pr-10633", "wip/pr-10633", "feat/pr-10507"):
        entry = _branch(audit, "demo", name)
        assert entry["action"] == "skip"
        assert entry["reason"] == "protected"
        assert name in _branches(repo)


@needs_shell
def test_dirty_worktree_survives_apply(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    repo = _init_repo(root / "demo")
    dirty = root / "wt-dirty"
    untracked = root / "wt-untracked"
    clean = root / "wt-clean"
    _add_worktree(repo, dirty, "topic/dirty")
    _add_worktree(repo, untracked, "topic/untracked")
    _add_worktree(repo, clean, "topic/clean")
    (dirty / "README.md").write_text("wip\n", encoding="utf-8")
    # Issue 4995: untracked files are work and must block a forced removal.
    (untracked / "note.txt").write_text("leftover\n", encoding="utf-8")
    audit = _audit(
        root,
        _snapshot(tmp_path / "procs.json", []),
        tmp_path / "audit.json",
        apply=True,
    )

    skipped = _worktree(audit, dirty)
    assert skipped["action"] == "skip"
    assert skipped["reason"] == "dirty"
    assert skipped["pid"] is None
    assert dirty.is_dir()
    assert "topic/dirty" in _branches(repo)
    untracked_entry = _worktree(audit, untracked)
    assert untracked_entry["action"] == "skip"
    assert untracked_entry["reason"] == "dirty"
    assert untracked.is_dir()
    assert "topic/untracked" in _branches(repo)
    assert _worktree(audit, clean)["action"] == "pruned"
    assert not clean.exists()


@needs_shell
def test_live_pid_survives_apply(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    repo = _init_repo(root / "demo")
    busy = root / "wt-busy"
    clean = root / "wt-clean"
    _add_worktree(repo, busy, "topic/busy")
    _add_worktree(repo, clean, "topic/clean")
    audit = _audit(
        root,
        _snapshot(tmp_path / "procs.json", [{"pid": 5150, "paths": [str(busy)]}]),
        tmp_path / "audit.json",
        apply=True,
    )

    held = _worktree(audit, busy)
    assert held["action"] == "skip"
    assert held["reason"] == "live_pid"
    assert held["pid"] == 5150
    assert busy.is_dir()
    assert "topic/busy" in _branches(repo)
    assert _worktree(audit, clean)["action"] == "pruned"
    assert not clean.exists()


@needs_shell
def test_held_checkout_survives_apply(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    held_repo = _init_repo(root / HELD_CHECKOUT)
    held_wt = root / "held-wt"
    _add_worktree(held_repo, held_wt, "topic/held")
    _git(held_repo, "branch", "topic/extra")
    demo = _init_repo(root / "demo")
    clean = root / "wt-clean"
    _add_worktree(demo, clean, "topic/done")
    audit = _audit(
        root,
        _snapshot(tmp_path / "procs.json", []),
        tmp_path / "audit.json",
        apply=True,
    )

    held = _worktree(audit, held_wt)
    assert held["repo"] == HELD_CHECKOUT
    assert held["action"] == "skip"
    assert held["reason"] == HELD_REASON
    extra = _branch(audit, HELD_CHECKOUT, "topic/extra")
    assert extra["action"] == "skip"
    assert extra["reason"] == HELD_REASON
    assert held_wt.is_dir()
    assert {"main", "topic/held", "topic/extra"} <= _branches(held_repo)
    assert _worktree(audit, clean)["action"] == "pruned"
    assert not clean.exists()


@needs_shell
def test_dry_run_is_default_and_apply_prunes_only_eligible(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    repo = _init_repo(root / "demo")
    clean = root / "wt-clean"
    _add_worktree(repo, clean, "topic/done")
    _git(repo, "branch", "topic/merged")
    _git(repo, "branch", "master")
    _git(repo, "branch", "gh-pages")
    _git(repo, "branch", "release/1.2")
    other = _init_repo(root / "other", default_branch="trunk")
    _git(other, "branch", "main")
    _git(other, "branch", "topic/old")
    snapshot = _snapshot(tmp_path / "procs.json", [])

    dry = _audit(root, snapshot, tmp_path / "dry.json", apply=False)
    assert dry["dry_run"] is True
    assert _worktree(dry, clean)["action"] == "would_prune"
    assert _branch(dry, "demo", "topic/merged")["action"] == "would_prune"
    assert _branch(dry, "demo", "topic/done")["action"] == "would_prune"
    for name in ("main", "master", "gh-pages", "release/1.2"):
        kept = _branch(dry, "demo", name)
        assert kept["action"] == "skip"
        assert kept["reason"] == "protected_branch"
    assert _branch(dry, "other", "trunk")["reason"] == "protected_branch"
    assert _branch(dry, "other", "main")["reason"] == "protected_branch"
    assert _branch(dry, "other", "topic/old")["action"] == "would_prune"
    assert clean.is_dir()
    assert "topic/merged" in _branches(repo)
    assert "topic/old" in _branches(other)

    applied = _audit(root, snapshot, tmp_path / "apply.json", apply=True)
    assert applied["dry_run"] is False
    assert _worktree(applied, clean)["action"] == "pruned"
    assert not clean.exists()
    assert "topic/done" not in _branches(repo)
    assert "topic/merged" not in _branches(repo)
    assert {"main", "master", "gh-pages", "release/1.2"} <= _branches(repo)
    assert "topic/old" not in _branches(other)
    assert {"trunk", "main"} <= _branches(other)


@needs_shell
def test_refuses_home_and_drive_root_without_scanning(tmp_path: Path) -> None:
    snapshot = _snapshot(tmp_path / "procs.json", [])
    audit_path = tmp_path / "audit.json"
    for unsafe in (Path.home(), Path(Path.home().anchor)):
        result = _run(unsafe, snapshot, audit_path, apply=False)
        assert result.returncode == 2, result.stderr or result.stdout
        assert not audit_path.exists()


@needs_shell
@pytest.mark.parametrize("apply", [False, True])
def test_feature_checkout_cannot_authorize_pruning_local_history(tmp_path: Path, apply: bool) -> None:
    repo = _init_repo(tmp_path / "demo", "trunk")
    _git(repo, "branch", "landed")
    _git(repo, "checkout", "-b", "primary-feature")
    _git(repo, "commit", "--allow-empty", "-m", "only here")
    _git(repo, "branch", "local-only")
    linked, detached = tmp_path / "linked", tmp_path / "detached"
    _add_worktree(repo, linked, "unpublished")
    _git(repo, "worktree", "add", "--detach", str(detached))
    # Stale tracking refs cannot vouch for a commit the remote no longer has.
    _git(repo, "update-ref", "refs/remotes/origin/stale", "HEAD")
    _git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/stale")
    _git(repo, "commit", "--allow-empty", "-m", "primary is ahead")

    audit = _audit(repo, _snapshot(tmp_path / "procs.json", []), tmp_path / "audit.json", apply=apply)

    assert _branch(audit, "demo", "local-only")["action"] == "skip"
    assert _branch(audit, "demo", "trunk")["reason"] == "protected_branch"
    assert _branch(audit, "demo", "landed")["action"] == ("pruned" if apply else "would_prune")
    assert {"local-only", "unpublished", "trunk", "primary-feature"} <= _branches(repo)
    for path in (linked, detached):
        assert _worktree(audit, path)["action"] == "skip"
        assert path.is_dir()


@needs_shell
def test_local_replacement_history_cannot_prove_remote_ancestry(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "demo")
    _git(repo, "checkout", "--orphan", "local-only")
    _git(repo, "commit", "-m", "independent history")
    _git(repo, "checkout", "main")
    _git(repo, "replace", "--graft", "main", "local-only")
    audit = _audit(repo, _snapshot(tmp_path / "procs.json", []), tmp_path / "audit.json", apply=True)
    assert _branch(audit, "demo", "local-only")["action"] == "skip"
    assert "local-only" in _branches(repo)


@needs_shell
@pytest.mark.parametrize("failure", ["no-origin", "unknown-head", "unfetched-head"])
def test_unknown_remote_or_ancestry_keeps_branches_and_worktrees(tmp_path: Path, failure: str) -> None:
    repo = _init_repo(tmp_path / "demo")
    _git(repo, "branch", "topic")
    linked = tmp_path / "linked"
    _add_worktree(repo, linked, "linked-topic")
    remote = repo.with_suffix(".git")
    if failure == "no-origin":
        _git(repo, "remote", "remove", "origin")
    elif failure == "unknown-head":
        _git(remote, "symbolic-ref", "HEAD", "refs/heads/missing")
    else:
        peer = tmp_path / "peer"
        _git(tmp_path, "clone", str(remote), str(peer))
        _git(peer, "commit", "--allow-empty", "-m", "unfetched")
        _git(peer, "push", "origin", "main")

    audit = _audit(repo, _snapshot(tmp_path / "procs.json", []), tmp_path / "audit.json", apply=True)
    assert _branch(audit, "demo", "topic")["action"] == "skip"
    assert _worktree(audit, linked)["action"] == "skip"
    assert linked.is_dir()
    assert {"topic", "linked-topic"} <= _branches(repo)


@needs_shell
def test_gone_branch_with_unique_commit_survives_apply(tmp_path: Path) -> None:
    """Issue 4999: [gone] upstream alone must not justify branch -D.

    The commit never reached any remote, so deleting the branch is the only
    data-loss path left for branches. Ancestry is false here, so the legacy
    path must fall back to fetch state, not to the [gone] marker.
    """
    root = tmp_path / "root"
    root.mkdir()
    repo = _init_repo(root / "demo")
    _git(repo, "checkout", "-b", "topic/unique")
    (repo / "unique.txt").write_text("only copy\n", encoding="utf-8")
    _git(repo, "add", "unique.txt")
    _git(repo, "commit", "-m", "unique work")
    _git(repo, "push", "-u", "origin", "topic/unique")
    _git(repo, "checkout", "main")
    _git(repo, "push", "origin", "--delete", "topic/unique")
    _git(repo, "fetch", "--prune", "origin")

    audit = _audit(
        root,
        _snapshot(tmp_path / "procs.json", []),
        tmp_path / "audit.json",
        apply=True,
    )

    entry = _branch(audit, "demo", "topic/unique")
    assert entry["action"] == "skip"
    assert entry["reason"] == "unmerged"
    assert "topic/unique" in _branches(repo)


@needs_shell
def test_ignored_non_regenerable_file_survives_apply(tmp_path: Path) -> None:
    """Issue 4999: force removal must not destroy gitignored local data."""
    root = tmp_path / "root"
    root.mkdir()
    repo = _init_repo(root / "demo")
    (repo / ".gitignore").write_text(".env\n", encoding="utf-8")
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-m", "ignore local secrets")
    worktree = root / "wt-ignored"
    _add_worktree(repo, worktree, "topic/ignored")
    secret = worktree / ".env"
    secret.write_text("API_TOKEN=keep-me\n", encoding="utf-8")

    audit = _audit(
        root,
        _snapshot(tmp_path / "procs.json", []),
        tmp_path / "audit.json",
        apply=True,
    )

    entry = _worktree(audit, worktree)
    assert entry["action"] == "skip"
    assert entry["reason"] == "ignored_files"
    assert worktree.is_dir()
    assert secret.exists()
