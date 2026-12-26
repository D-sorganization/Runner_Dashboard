"""Base-commit suppression freeze tests (issue #5386).

Covers: per-file count increase, blanket widening (scoped -> blanket at the
same count), rename following with net reduction, report-only mode, and the
per-rule toggles.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "scripts"))

import suppression_freeze as sf  # noqa: E402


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
