"""Diff-only Ruff ERA001 gate tests (issue #5385).

Pins the report-only/blocking toggle and both required fixtures — a
deliberately failing commented-out-code file and a rationale-comment file —
through the real entry point on a real git repo with real ruff, plus the CI
wiring on pull_request and merge_group.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from scripts import run_era001_diff

REPO_ROOT = Path(__file__).resolve().parents[1]

VIOLATION_SRC = "def f() -> int:\n    # x = compute(1 + 2)\n    return 3\n"
VALID_SRC = (
    "def f() -> int:\n"
    "    # Return 3 because the upstream contract guarantees a single shard\n"
    "    # today; widen this branch when multi-shard fan-out lands.\n"
    "    return 3\n"
)


def _git(root: Path, *args: str) -> None:
    cmd = ["git", "-c", "user.email=t@example.com", "-c", "user.name=t", "-c", "core.autocrlf=false", *args]
    subprocess.run(cmd, cwd=root, check=True, capture_output=True)


def _require_ruff() -> None:
    if subprocess.run([sys.executable, "-m", "ruff", "--version"], capture_output=True, check=False).returncode != 0:
        pytest.skip("ruff not installed")


def _make_repo(tmp_path: Path, base_files: dict[str, str] | None = None) -> Path:
    _git(tmp_path, "init", "--quiet", "--initial-branch=main")
    _git(tmp_path, "commit", "--quiet", "--allow-empty", "-m", "base")
    for rel, text in (base_files or {}).items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    if base_files:
        _git(tmp_path, "add", "--all")
        _git(tmp_path, "commit", "--quiet", "-m", "add base files")
    return tmp_path


def _add_change(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    _git(root, "add", "--all")
    _git(root, "commit", "--quiet", "-m", "change")


@pytest.mark.parametrize("raw", ["", "report", "BLOCKING", " Report ", "blocking"])
def test_mode_toggle_accepts_clean_values_and_blanks_default_to_report(raw: str) -> None:
    assert run_era001_diff.resolve_mode(raw) == (raw.strip().lower() or "report")


@pytest.mark.parametrize("raw", ["block", "off", "true", "1", "report-and-block", "nan"])
def test_mode_toggle_rejects_unknown_values(raw: str) -> None:
    with pytest.raises(ValueError, match="RD_ERA001_MODE"):
        run_era001_diff.resolve_mode(raw)


def test_env_var_drives_default_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RD_ERA001_MODE", "blocking")
    assert run_era001_diff.resolve_mode(None) == "blocking"
    monkeypatch.setenv("RD_ERA001_MODE", "")
    assert run_era001_diff.resolve_mode(None) == "report"
    monkeypatch.setenv("RD_ERA001_MODE", "report")
    assert run_era001_diff.resolve_mode("blocking") == "blocking"  # CLI value wins


def test_parse_added_lines_single_hunk() -> None:
    diff = (
        "diff --git a/backend/a.py b/backend/a.py\n--- a/backend/a.py\n+++ b/backend/a.py\n"
        "@@ -10,0 +11,3 @@\n+x = 1\n+y = 2\n+z = 3\n"
    )
    assert run_era001_diff.parse_added_lines(diff) == {"backend/a.py": {11, 12, 13}}


def test_parse_added_lines_multiple_hunks_and_files() -> None:
    diff = (
        "diff --git a/backend/a.py b/backend/a.py\n--- a/backend/a.py\n+++ b/backend/a.py\n"
        "@@ -1 +1,2 @@\n+a = 1\n+b = 2\n@@ -40 +45,2 @@\n+c = 3\n+d = 4\n"
        "diff --git a/scripts/b.py b/scripts/b.py\n--- /dev/null\n+++ b/scripts/b.py\n"
        "@@ -0,0 +1,2 @@\n+e = 5\n+f = 6\n"
    )
    assert run_era001_diff.parse_added_lines(diff) == {"backend/a.py": {1, 2, 45, 46}, "scripts/b.py": {1, 2}}


def test_parse_added_lines_pure_deletion_yields_nothing() -> None:
    diff = "diff --git a/backend/a.py b/backend/a.py\n--- a/backend/a.py\n+++ /dev/null\n@@ -1,2 +0,0 @@\n-x = 1\n"
    assert run_era001_diff.parse_added_lines(diff) == {}


def _finding(rel: str, row: int, root: Path) -> dict[str, Any]:
    return {
        "code": "ERA001",
        "filename": str(root / rel),
        "location": {"row": row, "column": 1},
        "message": "Found commented-out code",
    }


def test_collect_violations_keeps_only_added_lines(tmp_path: Path) -> None:
    findings = [_finding("backend/a.py", 2, tmp_path), _finding("backend/a.py", 9, tmp_path)]
    violations = run_era001_diff.collect_violations(findings, {"backend/a.py": {2}}, root=tmp_path)
    assert [(v.file, v.row) for v in violations] == [("backend/a.py", 2)]


def test_collect_violations_without_diff_keeps_all(tmp_path: Path) -> None:
    findings = [_finding("backend/a.py", 2, tmp_path), _finding("backend/a.py", 9, tmp_path)]
    assert [v.row for v in run_era001_diff.collect_violations(findings, None, root=tmp_path)] == [2, 9]


def test_collect_violations_drops_malformed_rows(tmp_path: Path) -> None:
    findings = [
        {"code": "ERA001", "filename": str(tmp_path / "backend/a.py"), "message": "x"},
        _finding("backend/a.py", 0, tmp_path),
        {"code": "ERA001", "filename": str(tmp_path / "backend/a.py"), "location": {"row": "NaN"}, "message": "x"},
        {"code": "ERA001", "filename": str(tmp_path / "backend/a.py"), "location": {"row": True}, "message": "x"},
    ]
    assert run_era001_diff.collect_violations(findings, None, root=tmp_path) == []


def test_deliberately_failing_fixture_triggers_gate(tmp_path: Path) -> None:
    _require_ruff()
    repo = _make_repo(tmp_path)
    _add_change(repo, "backend/leak.py", VIOLATION_SRC)
    assert run_era001_diff.run_era001_diff(base_ref="main", mode="blocking", root=repo) == 1
    assert run_era001_diff.run_era001_diff(base_ref="main", mode="report", root=repo) == 0


def test_valid_comment_fixture_passes_both_modes(tmp_path: Path) -> None:
    _require_ruff()
    repo = _make_repo(tmp_path)
    _add_change(repo, "backend/rationale.py", VALID_SRC)
    assert run_era001_diff.run_era001_diff(base_ref="main", mode="blocking", root=repo) == 0
    assert run_era001_diff.run_era001_diff(base_ref="main", mode="report", root=repo) == 0


def test_pre_existing_violation_outside_the_diff_is_not_flagged(tmp_path: Path) -> None:
    _require_ruff()
    repo = _make_repo(tmp_path, {"backend/legacy.py": VIOLATION_SRC})
    # A comment-clean follow-up edit: the legacy commented-out line is diff
    # context, so the diff-only gate must stay green even when blocking.
    _add_change(repo, "backend/legacy.py", VIOLATION_SRC.replace("    return 3\n", "    return 4\n"))
    assert run_era001_diff.run_era001_diff(base_ref="main", mode="blocking", root=repo) == 0


def test_no_changed_python_files_exits_zero(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(run_era001_diff, "resolve_changed_files", lambda **kwargs: ["README.md"])
    assert run_era001_diff.run_era001_diff(root=tmp_path) == 0


def test_ruff_infrastructure_error_fails_closed_only_when_blocking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run_era001_diff, "resolve_changed_files", lambda **kwargs: ["backend/a.py"])
    (tmp_path / "backend").mkdir(parents=True, exist_ok=True)
    (tmp_path / "backend" / "a.py").write_text(VIOLATION_SRC, encoding="utf-8")
    monkeypatch.setattr(run_era001_diff, "run_ruff_era001", lambda files, root: (2, []))
    assert run_era001_diff.run_era001_diff(mode="report", root=tmp_path) == 0
    assert run_era001_diff.run_era001_diff(mode="blocking", root=tmp_path) == 1


@pytest.mark.parametrize(("mode", "kind", "rc"), [("report", "warning", 0), ("blocking", "error", 1)])
def test_violations_emit_mode_annotations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], mode: str, kind: str, rc: int
) -> None:
    (tmp_path / "backend").mkdir(parents=True, exist_ok=True)
    (tmp_path / "backend" / "a.py").write_text(VIOLATION_SRC, encoding="utf-8")
    finding = _finding("backend/a.py", 2, tmp_path)
    monkeypatch.setattr(run_era001_diff, "resolve_changed_files", lambda **kwargs: ["backend/a.py"])
    monkeypatch.setattr(run_era001_diff, "run_ruff_era001", lambda files, root: (1, [finding]))
    monkeypatch.setattr(run_era001_diff, "resolve_added_lines", lambda **kwargs: {"backend/a.py": {2}})
    assert run_era001_diff.run_era001_diff(mode=mode, root=tmp_path) == rc
    out = capsys.readouterr().out
    assert f"::{kind} file=backend/a.py,line=2::" in out
    assert "ERA001" in out


def test_invalid_mode_fails_closed_before_running_ruff(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("ruff must not run when the mode is invalid")

    monkeypatch.setattr(run_era001_diff, "run_ruff_era001", boom)
    assert run_era001_diff.main(["--mode", "yes-please"]) == 2


def test_module_runs_via_python_dash_m() -> None:
    cmd = [sys.executable, "-m", "scripts.run_era001_diff", "--help"]
    result = subprocess.run(cmd, cwd=REPO_ROOT, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr


def _ci_lint_steps() -> list[dict[str, Any]]:
    data = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "ci-standard.yml").read_text(encoding="utf-8"))
    return data["jobs"]["lint"]["steps"]


def test_ci_standard_wires_the_era001_gate_on_pr_and_merge_group() -> None:
    steps = [s for s in _ci_lint_steps() if s.get("name") == "Diff-only Ruff ERA001 gate"]
    assert len(steps) == 1
    step = steps[0]
    assert "scripts.run_era001_diff" in step["run"]
    assert step["if"] == "github.event_name == 'pull_request' || github.event_name == 'merge_group'"
    assert "RD_ERA001_MODE" in json.dumps(step["env"])


def test_ruff_exit1_with_empty_output_is_a_gate_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "backend" / "a.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(VIOLATION_SRC, encoding="utf-8")

    def fake_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args[0], 1, stdout="", stderr="No module named ruff")

    monkeypatch.setattr(run_era001_diff.subprocess, "run", fake_run)
    code, findings = run_era001_diff.run_ruff_era001(["backend/a.py"], tmp_path)
    assert code >= 2
    assert findings == []


def test_parse_added_lines_unquotes_git_quoted_path() -> None:
    diff = '+++ "b/backend/\\303\\251.py"\n@@ -0,0 +1,2 @@\n+# x = compute(1 + 2)\n+return 3\n'
    assert run_era001_diff.parse_added_lines(diff) == {"backend/é.py": {1, 2}}


def test_non_ascii_filename_violation_is_detected(tmp_path: Path) -> None:
    _require_ruff()
    repo = _make_repo(tmp_path)
    _add_change(repo, "backend/é.py", VIOLATION_SRC)
    assert run_era001_diff.run_era001_diff(base_ref="main", mode="blocking", root=repo) == 1


def test_dirty_tracked_file_does_not_shadow_committed_violation(tmp_path: Path) -> None:
    _require_ruff()
    repo = _make_repo(tmp_path, {"README.md": "base\n"})
    _add_change(repo, "backend/leak.py", VIOLATION_SRC)
    (repo / "README.md").write_text("dirty\n", encoding="utf-8")
    assert run_era001_diff.run_era001_diff(base_ref="main", mode="blocking", root=repo) == 1


def test_unresolvable_explicit_base_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(run_era001_diff, "resolve_changed_files", lambda **kwargs: ["backend/a.py"])
    (tmp_path / "backend").mkdir(parents=True, exist_ok=True)
    (tmp_path / "backend" / "a.py").write_text(VIOLATION_SRC, encoding="utf-8")
    assert run_era001_diff.run_era001_diff(base_ref="no-such-ref", mode="blocking", root=tmp_path) == 1
    assert run_era001_diff.run_era001_diff(base_ref="no-such-ref", mode="report", root=tmp_path) == 0


def test_lint_job_checkout_carries_full_history_for_merge_base() -> None:
    checkout = next(s for s in _ci_lint_steps() if "checkout" in str(s.get("uses", "")))
    assert checkout["with"]["fetch-depth"] == 0
