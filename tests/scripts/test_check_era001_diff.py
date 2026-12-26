"""Contracts for the diff-only Ruff ERA001 gate (issue #5385).

The gate must flag commented-out code only on lines a pull request adds, and it
must stay report-only during the burn-in so a finding cannot block a merge
until the mode is flipped in ``config/era001_gate.json``.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from scripts.ci import check_era001_diff

REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURES = REPO_ROOT / "tests" / "fixtures" / "era001_gate"
VIOLATION_FIXTURE = FIXTURES / "violation_sample.py"
VALID_FIXTURE = FIXTURES / "valid_comment_sample.py"
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci-era001-diff-gate.yml"
CONFIG = REPO_ROOT / "config" / "era001_gate.json"

CLEAN_MODULE = "VALUE = 1\n"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def _commit(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=gate", "-c", "user.email=gate@example.invalid", "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD").strip()


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    """A throwaway repository with one clean base commit."""
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    (root / "module.py").write_text(CLEAN_MODULE, encoding="utf-8")
    _commit(root, "base")
    return root


def _env(**overrides: str) -> dict[str, str]:
    """Minimal environment: the test interpreter's bin (for ruff) plus system git."""
    path = os.pathsep.join([str(Path(sys.executable).parent), "/usr/local/bin", "/usr/bin", "/bin"])
    return {"PATH": path, "GITHUB_ACTIONS": "", **overrides}


def _gate(repo: Path, *extra: str, base: str = "HEAD~1", head: str = "HEAD") -> subprocess.CompletedProcess[str]:
    argv = [
        "--repo",
        str(repo),
        "--base",
        base,
        "--head",
        head,
        "--config",
        str(CONFIG),
        *extra,
    ]
    return subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "ci" / "check_era001_diff.py"), *argv],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
        env=_env(),
    )


def test_parse_added_lines_reads_only_the_new_side() -> None:
    patch = (
        "diff --git a/pkg/a.py b/pkg/a.py\n"
        "--- a/pkg/a.py\n"
        "+++ b/pkg/a.py\n"
        "@@ -3,0 +4,2 @@\n"
        "+# import os\n"
        "+VALUE = 2\n"
        "diff --git a/docs/notes.md b/docs/notes.md\n"
        "--- a/docs/notes.md\n"
        "+++ b/docs/notes.md\n"
        "@@ -1,0 +2,1 @@\n"
        "+# import os\n"
        "diff --git a/pkg/gone.py b/pkg/gone.py\n"
        "--- a/pkg/gone.py\n"
        "+++ /dev/null\n"
        "@@ -1,1 +0,0 @@\n"
        "-# import os\n"
    )

    assert check_era001_diff.parse_added_lines(patch) == {"pkg/a.py": frozenset({4, 5})}


def test_parse_added_lines_does_not_advance_on_removed_lines() -> None:
    patch = (
        "diff --git a/pkg/a.py b/pkg/a.py\n"
        "--- a/pkg/a.py\n"
        "+++ b/pkg/a.py\n"
        "@@ -10,2 +10,2 @@\n"
        "-# import os\n"
        "-# import sys\n"
        "+VALUE = 1\n"
        "+# import json\n"
    )

    assert check_era001_diff.parse_added_lines(patch) == {"pkg/a.py": frozenset({10, 11})}


def test_report_only_mode_reports_a_new_violation_without_failing(repo: Path) -> None:
    (repo / "module.py").write_text(VIOLATION_FIXTURE.read_text(encoding="utf-8"), encoding="utf-8")
    _commit(repo, "add commented-out code")

    result = _gate(repo)

    assert result.returncode == 0, result.stderr
    assert "mode=report-only" in result.stdout
    assert "findings=3" in result.stdout
    assert "module.py:10" in result.stdout


def test_blocking_mode_fails_on_a_new_violation(repo: Path) -> None:
    (repo / "module.py").write_text(VIOLATION_FIXTURE.read_text(encoding="utf-8"), encoding="utf-8")
    _commit(repo, "add commented-out code")

    result = _gate(repo, "--mode", "blocking")

    assert result.returncode == 1, result.stdout
    assert "mode=blocking" in result.stdout
    assert "findings=3" in result.stdout


def test_blocking_mode_passes_the_valid_comment_fixture(repo: Path) -> None:
    (repo / "module.py").write_text(VALID_FIXTURE.read_text(encoding="utf-8"), encoding="utf-8")
    _commit(repo, "add explanatory comments")

    result = _gate(repo, "--mode", "blocking")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "findings=0" in result.stdout


def test_preexisting_commented_out_code_is_not_reported(repo: Path) -> None:
    (repo / "module.py").write_text(VIOLATION_FIXTURE.read_text(encoding="utf-8"), encoding="utf-8")
    _commit(repo, "legacy commented-out code")
    (repo / "module.py").write_text(
        VIOLATION_FIXTURE.read_text(encoding="utf-8").replace("VALUE = 1", "VALUE = 7"),
        encoding="utf-8",
    )
    _commit(repo, "edit an unrelated line")

    result = _gate(repo, "--mode", "blocking")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "findings=0" in result.stdout


def test_non_python_changes_are_not_scanned(repo: Path) -> None:
    (repo / "notes.md").write_text("# import os\n", encoding="utf-8")
    _commit(repo, "document the module")

    result = _gate(repo, "--mode", "blocking")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "changed_files=0" in result.stdout


def test_github_actions_report_only_mode_emits_warnings(repo: Path) -> None:
    (repo / "module.py").write_text(VIOLATION_FIXTURE.read_text(encoding="utf-8"), encoding="utf-8")
    _commit(repo, "add commented-out code")

    result = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts" / "ci" / "check_era001_diff.py"),
            "--repo",
            str(repo),
            "--base",
            "HEAD~1",
            "--head",
            "HEAD",
            "--config",
            str(CONFIG),
        ],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
        env=_env(GITHUB_ACTIONS="true"),
    )

    assert result.returncode == 0, result.stderr
    assert "::warning file=module.py,line=10" in result.stdout
    assert "::error" not in result.stdout


def test_env_mode_override_beats_the_config_file(repo: Path) -> None:
    (repo / "module.py").write_text(VIOLATION_FIXTURE.read_text(encoding="utf-8"), encoding="utf-8")
    _commit(repo, "add commented-out code")

    result = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts" / "ci" / "check_era001_diff.py"),
            "--repo",
            str(repo),
            "--base",
            "HEAD~1",
            "--head",
            "HEAD",
            "--config",
            str(CONFIG),
        ],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
        env=_env(ERA001_GATE_MODE="blocking"),
    )

    assert result.returncode == 1, result.stdout
    assert "mode=blocking" in result.stdout


def test_unknown_mode_is_refused(repo: Path) -> None:
    (repo / "module.py").write_text(VIOLATION_FIXTURE.read_text(encoding="utf-8"), encoding="utf-8")
    _commit(repo, "add commented-out code")

    result = _gate(repo, "--mode", "enforce")

    assert result.returncode == 2
    assert "enforce" in result.stderr


@pytest.mark.parametrize("config", ["missing.json", "invalid-mode.json", "invalid-json.json"])
def test_broken_configuration_fails_closed(repo: Path, tmp_path: Path, config: str) -> None:
    path = tmp_path / config
    if config == "invalid-mode.json":
        path.write_text('{"schema_version": 1, "mode": "warn"}', encoding="utf-8")
    elif config == "invalid-json.json":
        path.write_text("{not json", encoding="utf-8")
    (repo / "module.py").write_text(VIOLATION_FIXTURE.read_text(encoding="utf-8"), encoding="utf-8")
    _commit(repo, "add commented-out code")

    result = _gate(repo, "--config", str(path))

    assert result.returncode == 2
    assert "era001" in result.stderr.lower()


def test_shipped_config_enables_report_only_burn_in() -> None:
    config = check_era001_diff.load_config(CONFIG)

    assert config["mode"] == "report-only"


def test_workflow_runs_on_pull_request_and_merge_group() -> None:
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    triggers = workflow[True] if True in workflow else workflow["on"]

    assert set(triggers) == {"pull_request", "merge_group", "workflow_dispatch"}
    assert "push" not in triggers


def test_workflow_runs_the_gate_against_the_event_base_sha() -> None:
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    job = workflow["jobs"]["era001"]
    scripts = "\n".join(step.get("run", "") for step in job["steps"])
    env_values = "\n".join(str(value) for step in job["steps"] for value in (step.get("env") or {}).values())

    assert "scripts/ci/check_era001_diff.py" in scripts
    assert "github.event.merge_group.base_sha" in env_values
    assert "github.event.pull_request.base.sha" in env_values
    checkout = [step for step in job["steps"] if str(step.get("uses", "")).startswith("actions/checkout")]
    assert (checkout[0].get("with") or {}).get("fetch-depth") == 0


def test_workflow_runs_the_gate_unit_tests() -> None:
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    scripts = "\n".join(step.get("run", "") for step in workflow["jobs"]["era001"]["steps"])

    assert "tests/scripts/test_check_era001_diff.py" in scripts
