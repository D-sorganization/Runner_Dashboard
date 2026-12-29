"""Diff-only unlinked HACK/WORKAROUND/KLUDGE/DO NOT TOUCH comment scanner (#5387)."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from scripts.ci.hack_comment_scanner import (
    MARKER_RULES,
    Finding,
    added_lines,
    main,
    scan_diff,
    unlinked_markers,
)

ROOT = Path(__file__).resolve().parents[1]
CI_WORKFLOW = ROOT / ".github" / "workflows" / "ci-standard.yml"
SCAN_STEP_NAME = "Unlinked HACK/WORKAROUND comment scan (report-only)"


def _added_diff(path: str, new_start: int, lines: list[str]) -> str:
    """A -U0 unified diff that adds ``lines`` starting at ``new_start``."""
    body = "".join(f"+{line}\n" for line in lines)
    return (
        f"diff --git a/{path} b/{path}\n"
        f"--- a/{path}\n"
        f"+++ b/{path}\n"
        f"@@ -{new_start},0 +{new_start},{len(lines)} @@\n" + body
    )


def _scan(tmp_path: Path, source: str, diff: str, enabled=MARKER_RULES) -> list[Finding]:
    (tmp_path / "sample.py").write_text(source, encoding="utf-8")
    return scan_diff(diff, tmp_path, enabled)


# --- the deliberately failing fixture -------------------------------------


def test_unlinked_hack_comment_is_a_finding(tmp_path: Path) -> None:
    """# HACK: temp fix has no issue link, so it must be flagged."""
    findings = _scan(tmp_path, "x = 1  # HACK: temp fix\n", _added_diff("sample.py", 1, ["x = 1  # HACK: temp fix"]))

    assert findings == [Finding(rule="HACK", path="sample.py", line=1, comment="# HACK: temp fix")]


# --- valid fixtures --------------------------------------------------------


def test_linked_workaround_comment_is_valid(tmp_path: Path) -> None:
    line = "y = retry()  # WORKAROUND(#1234): flaky upstream"
    assert _scan(tmp_path, line + "\n", _added_diff("sample.py", 1, [line])) == []


def test_issue_url_counts_as_linked(tmp_path: Path) -> None:
    line = "# HACK: see https://github.com/D-sorganization/Runner_Dashboard/issues/9"
    assert _scan(tmp_path, line + "\n", _added_diff("sample.py", 1, [line])) == []


def test_string_literal_containing_marker_is_ignored(tmp_path: Path) -> None:
    """A string is not a comment, even when it contains a marker word."""
    line = 'message = "HACK: not a comment"'
    assert _scan(tmp_path, line + "\n", _added_diff("sample.py", 1, [line])) == []


def test_docstring_containing_marker_is_ignored(tmp_path: Path) -> None:
    docstring = '"""Module docs mention HACK and WORKAROUND."""'
    source = f"{docstring}\n\nx = 1\n"
    assert _scan(tmp_path, source, _added_diff("sample.py", 1, [docstring])) == []


# --- rule detection and toggles -------------------------------------------


@pytest.mark.parametrize("rule", MARKER_RULES)
def test_every_marker_rule_is_flagged(rule: str, tmp_path: Path) -> None:
    line = f"# {rule}: no link"
    findings = _scan(tmp_path, line + "\n", _added_diff("sample.py", 1, [line]))
    assert [finding.rule for finding in findings] == [rule]


def test_marker_match_is_case_insensitive() -> None:
    assert unlinked_markers("# hack: lowercase") == ("HACK",)


def test_per_rule_toggle_disables_only_that_rule() -> None:
    comment = "# HACK: a \\ KLUDGE: b"
    assert unlinked_markers(comment, enabled_rules=("KLUDGE",)) == ("KLUDGE",)
    assert unlinked_markers(comment, enabled_rules=("HACK", "KLUDGE")) == ("HACK", "KLUDGE")


# --- diff scope ------------------------------------------------------------


def test_only_added_lines_are_scanned(tmp_path: Path) -> None:
    source = "# HACK: pre-existing\nx = 1\n# HACK: new\n"
    diff = (
        "diff --git a/sample.py b/sample.py\n"
        "--- a/sample.py\n"
        "+++ b/sample.py\n"
        "@@ -1,2 +1,3 @@\n"
        " # HACK: pre-existing\n"
        "+x = 1\n"
        "+# HACK: new\n"
    )
    findings = _scan(tmp_path, source, diff)
    assert [(finding.rule, finding.line) for finding in findings] == [("HACK", 3)]


def test_added_lines_maps_new_side_numbers() -> None:
    diff = "@@ -10,2 +10,3 @@\n context\n-removed\n+added\n"
    assert added_lines(diff) == {}

    diff_with_header = "+++ b/pkg/mod.py\n@@ -10,2 +10,3 @@\n context\n-removed\n+added\n+second\n"
    assert added_lines(diff_with_header) == {"pkg/mod.py": {11, 12}}


def test_non_python_path_is_skipped(tmp_path: Path) -> None:
    (tmp_path / "notes.md").write_text("# HACK: docs\n", encoding="utf-8")
    assert scan_diff(_added_diff("notes.md", 1, ["# HACK: docs"]), tmp_path) == []


def test_deleted_file_is_skipped(tmp_path: Path) -> None:
    diff = "diff --git a/gone.py b/gone.py\n--- a/gone.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-# HACK: gone\n"
    assert scan_diff(diff, tmp_path) == []


def test_tokenize_failure_warns_and_skips(tmp_path: Path) -> None:
    warnings: list[str] = []
    findings = scan_diff(
        _added_diff("sample.py", 1, ["# HACK: unterminated", 'doc = """']),
        tmp_path,
        warn=warnings.append,
    )
    assert findings == []
    assert warnings and "sample.py" in warnings[0]


# --- CLI behaviour ---------------------------------------------------------


def _write_fixture(tmp_path: Path) -> Path:
    (tmp_path / "sample.py").write_text("# HACK: temp fix\n", encoding="utf-8")
    diff_file = tmp_path / "change.diff"
    diff_file.write_text(_added_diff("sample.py", 1, ["# HACK: temp fix"]), encoding="utf-8")
    return diff_file


def test_main_report_only_exits_zero_with_findings(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    diff_file = _write_fixture(tmp_path)

    assert main(["--diff", str(diff_file), "--repo-root", str(tmp_path)]) == 0

    out = capsys.readouterr().out
    assert "::warning file=sample.py,line=1::" in out
    assert "1 finding(s)" in out
    assert "report-only" in out


def test_main_strict_exits_one_with_findings(tmp_path: Path) -> None:
    diff_file = _write_fixture(tmp_path)
    assert main(["--diff", str(diff_file), "--repo-root", str(tmp_path), "--strict"]) == 1


def test_main_disable_rule_suppresses_its_findings(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    diff_file = _write_fixture(tmp_path)

    assert main(["--diff", str(diff_file), "--repo-root", str(tmp_path), "--disable", "hack"]) == 0
    assert "::warning" not in capsys.readouterr().out


def test_main_rejects_an_unknown_rule(tmp_path: Path) -> None:
    diff_file = _write_fixture(tmp_path)
    with pytest.raises(SystemExit) as excinfo:
        main(["--diff", str(diff_file), "--repo-root", str(tmp_path), "--disable", "bogus"])
    assert excinfo.value.code == 2


# --- workflow wiring -------------------------------------------------------


def test_ci_standard_runs_the_scanner_report_only() -> None:
    workflow = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["ci-health-check"]["steps"]
    step = next(step for step in steps if step.get("name") == SCAN_STEP_NAME)

    run = step["run"]
    assert "scripts/ci/hack_comment_scanner.py" in run
    assert "--strict" not in run
    assert step["continue-on-error"] is True
    assert "BASE_SHA" in step["env"]
