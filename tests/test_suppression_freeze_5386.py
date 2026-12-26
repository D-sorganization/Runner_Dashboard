"""Base-commit suppression freeze tests (issue #5386).

Covers: per-file count increase, blanket widening (scoped -> blanket at the
same count), rename following with net reduction, report-only mode, and the
per-rule toggles.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

_REPO = Path(__file__).resolve().parents[1]


def _loadSuppressionFreeze() -> Any:
    spec = importlib.util.spec_from_file_location("suppression_freeze", _REPO / "scripts" / "suppression_freeze.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


sf = _loadSuppressionFreeze()


def test_count_increase_is_a_violation() -> None:
    base = {"a.py": "x = 1  # noqa: F401\n"}
    head = {"a.py": "x = 1  # noqa: F401\ny = 2  # noqa: F401\n"}
    violations = sf.find_violations(base, head)
    assert [v.rule for v in violations] == ["noqa-count-increase"]


def test_blanket_widening_same_count_is_a_violation() -> None:
    base = {"a.py": "x = f()  # type: ignore[arg-type]\n"}
    head = {"a.py": "x = f()  # type: ignore\n"}
    violations = sf.find_violations(base, head)
    assert [v.rule for v in violations] == ["type-ignore-blanket-widening"]


def test_noqa_blanket_widening() -> None:
    base = {"a.py": "import os  # noqa: F401\n"}
    head = {"a.py": "import os  # noqa\n"}
    violations = sf.find_violations(base, head)
    assert [v.rule for v in violations] == ["noqa-blanket-widening"]


def test_rename_with_net_reduction_is_clean() -> None:
    base = {"old.py": "a  # noqa: F401\nb  # noqa: F401\n"}
    head = {"new.py": "a  # noqa: F401\n"}
    violations = sf.find_violations(base, head, renames={"new.py": "old.py"})
    assert violations == []


def test_narrowing_blanket_to_scoped_is_clean() -> None:
    base = {"a.py": "x = f()  # type: ignore\n"}
    head = {"a.py": "x = f()  # type: ignore[arg-type]\n"}
    assert sf.find_violations(base, head) == []


def test_report_only_does_not_fail_and_toggle_disables_rule() -> None:
    base = {"a.py": "x = 1  # noqa: F401\n"}
    head = {"a.py": "x = 1  # noqa: F401\ny = 2  # noqa: F401\n"}
    assert sf.main(["--report-only"], base=base, head=head) == 0
    assert sf.main(["--strict"], base=base, head=head) == 1
    assert sf.main(["--strict", "--disable-noqa"], base=base, head=head) == 0


def _git(repo: Path, *args: str) -> str:
    out = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)
    return out.stdout


def test_git_base_commit_diff_follows_rename(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    (repo / "old.py").write_text("a  # noqa: F401\nb  # noqa: F401\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")
    base_sha = _git(repo, "rev-parse", "HEAD").strip()
    _git(repo, "mv", "old.py", "new.py")
    (repo / "new.py").write_text("a  # noqa: F401\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "head")
    head_sha = _git(repo, "rev-parse", "HEAD").strip()

    base_map, head_map, renames = sf.collect_git_maps(base_sha, head_sha, repo)
    assert renames == {"new.py": "old.py"}
    assert sf.find_violations(base_map, head_map, renames=renames) == []


@pytest.mark.parametrize(
    "added",
    [
        "# ruff: noqa\nx = 1\n",
        "# ruff: noqa: F401\nx = 1\n",
        "# flake8: noqa\nx = 1\n",
        "# flake8: noqa: F401\nx = 1\n",
        "# NOQA\nx = 1\n",
        "x = 1  # NOQA\n",
    ],
)
def test_file_level_and_uppercase_noqa_forms_count(added: str) -> None:
    violations = sf.find_violations({"a.py": "x = 1\n"}, {"a.py": added})
    assert [v.rule for v in violations] == ["noqa-count-increase"]


def test_file_level_noqa_blanket_widening_is_a_violation() -> None:
    base = {"a.py": "# ruff: noqa: F401\nx = 1\n"}
    head = {"a.py": "# ruff: noqa\nx = 1\n"}
    violations = sf.find_violations(base, head)
    assert [v.rule for v in violations] == ["noqa-blanket-widening"]


def test_suppression_text_in_strings_and_docstrings_does_not_count() -> None:
    base = {"a.py": "x = 1\n"}
    head = {
        "a.py": (
            's = "# noqa: F401"\nt = "# type: ignore[arg-type]"\n"""Mention # noqa and # type: ignore here."""\nx = 1\n'
        )
    }
    assert sf.find_violations(base, head) == []


def test_real_comment_after_string_still_counts() -> None:
    base = {"a.py": "x = 1\n"}
    head = {"a.py": 's = "# noqa"\nx = 1  # noqa: F401\n'}
    violations = sf.find_violations(base, head)
    assert [v.rule for v in violations] == ["noqa-count-increase"]


def test_non_ascii_path_is_collected_from_git(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "base")
    base_sha = _git(repo, "rev-parse", "HEAD").strip()
    (repo / "café.py").write_text("x = 1  # noqa: F401\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "head")
    head_sha = _git(repo, "rev-parse", "HEAD").strip()

    _base_map, head_map, _renames = sf.collect_git_maps(base_sha, head_sha, repo)
    assert "café.py" in head_map
    violations = sf.find_violations({}, head_map)
    assert [v.rule for v in violations] == ["noqa-count-increase"]


def test_ci_wires_suppression_freeze_report_only_in_lint_job() -> None:
    workflow = yaml.safe_load((_REPO / ".github" / "workflows" / "ci-standard.yml").read_text(encoding="utf-8"))
    steps = workflow["jobs"]["lint"]["steps"]
    matching = [s for s in steps if "suppression_freeze" in str(s.get("run", ""))]
    assert len(matching) == 1
    assert "--report-only" in matching[0]["run"]
    checkout = next(s for s in steps if "checkout" in str(s.get("uses", "")))
    assert checkout["with"]["fetch-depth"] == 0
