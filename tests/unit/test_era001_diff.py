"""Exercise the ERA001 workflow against real Git objects and the pinned Ruff."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/ci/era001_diff.py"
VIOLATION = "# result = compute_total(items)\n"
RATIONALE = "# Preserve input order so the report stays stable.\n"


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@users.noreply.github.com", *args],
        cwd=repo,
        text=True,
    ).strip()


def commit(repo: Path) -> str:
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "fixture")
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    git(tmp_path, "init", "-q")
    (tmp_path / "old.py").write_text(VIOLATION + "a = 1\nb = 2\nc = 3\n", encoding="utf-8")
    commit(tmp_path)
    return tmp_path


def scan(repo: Path, mode: str = "", base: str = "HEAD^") -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.pop("ERA001_MODE", None)
    if mode:
        env["ERA001_MODE"] = mode
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--base", base],
        cwd=repo,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )


@pytest.mark.parametrize(("mode", "status"), [("", 0), ("report", 0), ("block", 1)])
def test_new_code_is_reported_and_only_blocks_on_opt_in(repo: Path, mode: str, status: int) -> None:
    (repo / "new file.py").write_text(RATIONALE + VIOLATION, encoding="utf-8")
    commit(repo)
    result = scan(repo, mode)
    assert result.returncode == status, result.stderr
    assert "new file.py:2: ERA001" in result.stdout
    assert "findings=1" in result.stdout


def test_rationale_and_untouched_debt_pass_even_in_block_mode(repo: Path) -> None:
    original = repo / "old.py"
    original.write_text(RATIONALE + original.read_text(encoding="utf-8"), encoding="utf-8")
    (repo / "example.txt").write_text(VIOLATION, encoding="utf-8")
    (repo / "example.py").write_text('text = """\n' + VIOLATION + '"""\n', encoding="utf-8")
    commit(repo)
    result = scan(repo, "block")
    assert result.returncode == 0, result.stderr
    assert "findings=0" in result.stdout


def test_renamed_file_reports_only_new_hunks(repo: Path) -> None:
    original = (repo / "old.py").rename(repo / "renamed.py")
    original.write_text(original.read_text(encoding="utf-8") + "# run()\n", encoding="utf-8")
    commit(repo)
    result = scan(repo, "block")
    assert result.returncode == 1, result.stderr
    assert "renamed.py:5: ERA001" in result.stdout
    assert "findings=1" in result.stdout


def test_queue_base_covers_multiple_commits_and_ignores_deleted_files(repo: Path) -> None:
    base = git(repo, "rev-parse", "HEAD")
    (repo / "module.pyi").write_text("# calculate_balance()\n", encoding="utf-8")
    commit(repo)
    (repo / "old.py").unlink()
    commit(repo)
    result = scan(repo, base=base)
    assert result.returncode == 0, result.stderr
    assert "module.pyi:1: ERA001" in result.stdout
    assert "findings=1" in result.stdout


def test_missing_base_and_invalid_mode_are_not_clean_reports(repo: Path) -> None:
    missing = scan(repo, base="missing-ref")
    assert missing.returncode == 2 and "git" in missing.stderr
    invalid = scan(repo, "blok", base="HEAD")
    assert invalid.returncode == 2 and "ERA001_MODE" in invalid.stderr


def test_workflow_checks_both_event_bases_outside_required_jobs() -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci-standard.yml").read_text(encoding="utf-8"))
    jobs = workflow["jobs"]
    job = jobs["era001"]
    assert job["if"] == "github.event_name == 'pull_request' || github.event_name == 'merge_group'"
    assert job["steps"][0]["with"]["fetch-depth"] == 0
    step = job["steps"][-1]
    assert step["env"]["BASE_SHA"] == "${{ github.event.pull_request.base.sha || github.event.merge_group.base_sha }}"
    assert step["env"]["ERA001_MODE"] == "${{ vars.ERA001_MODE || 'report' }}"
    assert step["run"] == 'python scripts/ci/era001_diff.py --base "$BASE_SHA"'
    for required in ("quality-gate", "tests-required"):
        assert "era001" not in jobs[required]["needs"]
