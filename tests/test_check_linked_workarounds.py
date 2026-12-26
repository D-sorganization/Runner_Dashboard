"""Tests for the diff-only unlinked-comment scanner (Runner_Dashboard#5387)."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
import yaml

from scripts.check_linked_workarounds import (
    RULES,
    ScanResult,
    Violation,
    find_unlinked_comments,
    main,
    parse_added_lines,
    resolve_rules,
    scan,
)

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "unlinked-comments.yml"


def _additions(path: str, text: str) -> str:
    """Unified diff adding a brand-new file (every line is an added line)."""
    lines = text.splitlines(keepends=True)
    n = len(lines)
    header = f"diff --git a/{path} b/{path}\n--- /dev/null\n+++ b/{path}\n@@ -0,0 +1,{n} @@\n"
    return header + "".join(f"+{line}" for line in lines)


def _reader(tmp_path: Path) -> Callable[[str], str]:
    def read(rel: str) -> str:
        return (tmp_path / rel).read_text(encoding="utf-8")

    return read


# --- TDD red-then-green fixtures (issue acceptance criteria) ------------------


def test_unlinked_hack_comment_is_a_violation(tmp_path: Path) -> None:
    (tmp_path / "m.py").write_text("# HACK: temp fix\n", encoding="utf-8")
    result = scan(_additions("m.py", "# HACK: temp fix\n"), _reader(tmp_path))
    assert result.violations == (Violation(path="m.py", line=1, rule="hack"),)


def test_unlinked_workaround_and_kludge_and_do_not_touch_are_violations(tmp_path: Path) -> None:
    src = "def f():\n    # WORKAROUND: hub 401\n    # KLUDGE: retry twice\n    # DO NOT TOUCH\n    pass\n"
    (tmp_path / "m.py").write_text(src, encoding="utf-8")
    result = scan(_additions("m.py", src), _reader(tmp_path))
    assert {v.rule for v in result.violations} == {"workaround", "kludge", "do_not_touch"}
    assert [v.line for v in result.violations] == [2, 3, 4]


def test_linked_comment_fixtures_are_valid(tmp_path: Path) -> None:
    src = "# WORKAROUND(#1234): hub refuses force events\nx = 1  # HACK(#42): keep\n"
    (tmp_path / "m.py").write_text(src, encoding="utf-8")
    assert scan(_additions("m.py", src), _reader(tmp_path)).violations == ()


def test_string_literals_and_docstrings_are_not_comments(tmp_path: Path) -> None:
    src = 'MSG = "HACK string test data"\nDOC = """WORKAROUND in a docstring"""\n'
    (tmp_path / "m.py").write_text(src, encoding="utf-8")
    assert scan(_additions("m.py", src), _reader(tmp_path)).violations == ()


def test_only_added_lines_are_flagged(tmp_path: Path) -> None:
    new = "# WORKAROUND: pre-existing on a context line\nx = 0\ny = 1  # HACK: new\n"
    (tmp_path / "m.py").write_text(new, encoding="utf-8")
    diff = (
        "diff --git a/m.py b/m.py\n--- a/m.py\n+++ b/m.py\n@@ -1,2 +1,3 @@\n"
        " # WORKAROUND: pre-existing on a context line\n x = 0\n+y = 1  # HACK: new\n"
    )
    result = scan(diff, _reader(tmp_path))
    assert [v.line for v in result.violations] == [3]


def test_non_python_files_are_ignored(tmp_path: Path) -> None:
    (tmp_path / "n.md").write_text("# HACK: in markdown\n", encoding="utf-8")
    assert scan(_additions("n.md", "# HACK: in markdown\n"), _reader(tmp_path)).violations == ()


def test_removed_lines_and_bare_hunk_counts_parse_correctly() -> None:
    removed = "diff --git a/m.py b/m.py\n--- a/m.py\n+++ b/m.py\n@@ -1,2 +1,1 @@\n x = 0\n-# HACK: removed\n"
    assert not parse_added_lines(removed).get("m.py")
    single = "diff --git a/m.py b/m.py\n--- a/m.py\n+++ b/m.py\n@@ -1,0 +2 @@\n+# HACK: one-line add\n"
    assert parse_added_lines(single) == {"m.py": {2}}


def test_resolve_rules_toggles_each_rule() -> None:
    active = resolve_rules(["hack=off", "do_not_touch=off"])
    assert active["workaround"] and not active["hack"] and not active["do_not_touch"]
    assert set(active) == set(RULES)


@pytest.mark.parametrize("spec", ["nope=on", "hack=maybe", "hack", "", "HACK=on"])
def test_resolve_rules_rejects_malformed_specs(spec: str) -> None:
    with pytest.raises(ValueError):
        resolve_rules([spec])


def test_disabled_rule_produces_no_violation(tmp_path: Path) -> None:
    (tmp_path / "m.py").write_text("# HACK: temp fix\n", encoding="utf-8")
    active = resolve_rules(["hack=off"])
    result = scan(_additions("m.py", "# HACK: temp fix\n"), _reader(tmp_path), active_rules=active)
    assert result.violations == ()


@pytest.mark.parametrize("bad", [True, False, 1, 2.5, float("nan"), ["x"], None])
def test_parse_added_lines_rejects_non_str(bad: object) -> None:
    with pytest.raises(TypeError):
        parse_added_lines(bad)  # type: ignore[arg-type]


def test_find_unlinked_comments_rejects_bad_line_numbers() -> None:
    with pytest.raises(TypeError):
        find_unlinked_comments("# HACK: x\n", {True}, RULES)  # type: ignore[dict-item]


def test_unparseable_head_source_is_reported_not_swallowed(tmp_path: Path) -> None:
    (tmp_path / "m.py").write_text("x = (\n# HACK: temp fix\n", encoding="utf-8")
    src = "x = (\n# HACK: temp fix\n"
    result = scan(_additions("m.py", src), _reader(tmp_path))
    assert result.unparseable == ("m.py",)


def test_missing_head_file_is_reported() -> None:
    result = scan(_additions("m.py", "# HACK: temp fix\n"), lambda rel: (_ for _ in ()).throw(OSError()))
    assert result.unreadable == ("m.py",)


def _write_pair(tmp_path: Path, rel: str, text: str) -> Path:
    target = tmp_path / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return target


def test_cli_report_only_exits_zero_and_warns(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    diff = _write_pair(tmp_path, "pr.diff", _additions("m.py", "# HACK: temp fix\n"))
    _write_pair(tmp_path, "m.py", "# HACK: temp fix\n")
    code = main(["--diff-file", str(diff), "--root", str(tmp_path), "--report-only"])
    out = capsys.readouterr().out
    assert code == 0
    assert "::warning" in out and "rule=hack" in out
    assert "outcome=warning" in out


def test_cli_enforced_mode_exits_one(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    diff = _write_pair(tmp_path, "pr.diff", _additions("m.py", "# KLUDGE: x\n"))
    _write_pair(tmp_path, "m.py", "# KLUDGE: x\n")
    code = main(["--diff-file", str(diff), "--root", str(tmp_path), "--no-report-only"])
    assert code == 1
    assert "outcome=failure" in capsys.readouterr().err


def test_cli_clean_diff_exits_zero(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    text = "# WORKAROUND(#5387): parked\n"
    diff = _write_pair(tmp_path, "pr.diff", _additions("m.py", text))
    _write_pair(tmp_path, "m.py", text)
    assert main(["--diff-file", str(diff), "--root", str(tmp_path), "--report-only"]) == 0
    assert "outcome=pass" in capsys.readouterr().out


def test_cli_tool_error_exits_two_even_when_report_only(tmp_path: Path) -> None:
    diff = _write_pair(tmp_path, "pr.diff", _additions("m.py", "x = (\n"))
    _write_pair(tmp_path, "m.py", "x = (\n")
    assert main(["--diff-file", str(diff), "--root", str(tmp_path), "--report-only"]) == 2


def test_empty_diff_passes() -> None:
    result = scan("", lambda rel: pytest.fail("must not read"))
    assert result == ScanResult((), (), ())
    assert result.outcome(report_only=True) == "pass"


def test_workflow_wires_the_scanner_report_only() -> None:
    data = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    text = WORKFLOW.read_text(encoding="utf-8")
    assert data["concurrency"]["cancel-in-progress"] is True
    job = data["jobs"]["scan"]
    assert job["timeout-minutes"]
    assert "check_linked_workarounds" in text
    assert "--report-only" in text
