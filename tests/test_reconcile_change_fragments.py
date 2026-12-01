"""Tests for the dry-run fragment reconciliation audit (#4811).

``scripts/reconcile_change_fragments.py`` audits every pending ``changes/``
fragment on a ref against the SPEC.md change log and classifies it as
replayable (pending_fold/row_extend/in_spec) or orphaned (malformed,
pr_unresolved, add_commit_missing). Zero-data-loss contract: an audit writes,
deletes and moves nothing; a passing report (exit 0, no orphans) is the gate
#4811 requires before collation cadence may move off the merge path.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from scripts import reconcile_change_fragments as rcf

SPEC = """# Spec

## Change Log

| Date       | PR    | Changes        |
| ---------- | ----- | -------------- |
| 2026-11-01 | #101  | Folded thing   |
"""

GOOD = '---\nissue: 101\nsummary: "Folded thing"\n---\n'
PENDING = '---\nissue: 202\nsummary: "Fresh work"\n---\n'
MALFORMED = "no frontmatter here\n"
UNRESOLVED = '---\nissue: 303\nsummary: "No pr marker"\n---\n'


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True).stdout


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "--initial-branch=main")
    _git(root, "config", "user.email", "bot@example.invalid")
    _git(root, "config", "user.name", "Bot")
    (root / "SPEC.md").write_text(SPEC, encoding="utf-8")
    _git(root, "add", "--", "SPEC.md")
    _git(root, "commit", "-qm", "docs: spec (#1)")
    return root


def _commit_fragment(root: Path, name: str, text: str, subject: str) -> None:
    (root / "changes").mkdir(exist_ok=True)
    (root / "changes" / name).write_text(text, encoding="utf-8")
    _git(root, "add", "--", f"changes/{name}")
    _git(root, "commit", "-qm", subject)


# classify (pure)


def test_classify_requires_add_commit() -> None:
    audit = rcf.classify(PENDING, "202-new.md", None, {})
    assert audit.status == "add_commit_missing"
    assert audit.is_orphan


def test_classify_row_extend_when_summary_absent() -> None:
    audit = rcf.classify(PENDING, "202-new.md", ("abc1234", "feat: x (#202)"), {"#202": "other"})
    assert audit.status == "row_extend"
    assert not audit.is_orphan


# repo audit (integration, real git fixtures)


def test_foldable_and_folded_fragments_are_not_orphans(repo: Path) -> None:
    _commit_fragment(repo, "101-old.md", GOOD, "feat: old thing (#101)")
    _commit_fragment(repo, "202-new.md", PENDING, "feat: new thing (#202)")
    audit = rcf.audit_repo(repo, "HEAD", "unit")
    assert audit.error == ""
    statuses = {a.name: a.status for a in audit.audits}
    assert statuses == {
        "changes/101-old.md": "in_spec",
        "changes/202-new.md": "pending_fold",
    }
    assert audit.orphans == []


def test_malformed_fragment_is_orphan(repo: Path) -> None:
    _commit_fragment(repo, "404-bad.md", MALFORMED, "chore: bad fragment (#404)")
    audit = rcf.audit_repo(repo, "HEAD", "unit")
    assert [a.status for a in audit.orphans] == ["malformed"]
    assert audit.orphans[0].detail


def test_subject_without_pr_marker_is_orphan(repo: Path) -> None:
    _commit_fragment(repo, "303-manual.md", UNRESOLVED, "chore: dropped straight in")
    audit = rcf.audit_repo(repo, "HEAD", "unit")
    assert [a.status for a in audit.orphans] == ["pr_unresolved"]


def test_readme_is_not_a_fragment(repo: Path) -> None:
    (repo / "changes").mkdir()
    (repo / "changes" / "README.md").write_text(MALFORMED, encoding="utf-8")
    _git(repo, "add", "--", "changes/README.md")
    _git(repo, "commit", "-qm", "docs: changes readme (#2)")
    audit = rcf.audit_repo(repo, "HEAD", "unit")
    assert audit.audits == []


def test_unparsable_spec_is_fatal_for_repo(repo: Path) -> None:
    (repo / "SPEC.md").write_text("# Spec\n\nno table here\n", encoding="utf-8")
    _git(repo, "add", "--", "SPEC.md")
    _git(repo, "commit", "-qm", "docs: break changelog (#3)")
    _commit_fragment(repo, "202-new.md", PENDING, "feat: new thing (#202)")
    audit = rcf.audit_repo(repo, "HEAD", "unit")
    assert audit.error
    assert "SPEC" in audit.error


def test_audit_never_writes_or_deletes(repo: Path) -> None:
    _commit_fragment(repo, "101-old.md", GOOD, "feat: old thing (#101)")
    _commit_fragment(repo, "202-new.md", PENDING, "feat: new thing (#202)")
    dirty_before = _git(repo, "status", "--porcelain")
    tree_before = _git(repo, "rev-parse", "HEAD:changes")
    rcf.audit_repo(repo, "HEAD", "unit")
    assert _git(repo, "status", "--porcelain") == dirty_before
    assert _git(repo, "rev-parse", "HEAD:changes") == tree_before
    assert (repo / "changes" / "202-new.md").is_file()


# CLI


def test_main_reports_json_and_exit_codes(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _commit_fragment(repo, "202-new.md", PENDING, "feat: new thing (#202)")
    assert rcf.main(["--repo", f"unit={repo}", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["orphan_total"] == 0
    assert payload["repos"][0]["counts"]["pending_fold"] == 1
    assert payload["repos"][0]["label"] == "unit"

    _commit_fragment(repo, "404-bad.md", MALFORMED, "chore: bad fragment (#404)")
    assert rcf.main(["--repo", f"unit={repo}", "--json"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["orphan_total"] == 1
    assert payload["repos"][0]["orphans"][0]["name"] == "changes/404-bad.md"


def test_main_missing_repo_exits_2(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    assert rcf.main(["--repo", f"gone={tmp_path / 'nope'}"]) == 2
    assert "not a git repository" in capsys.readouterr().out


# merged-PR resolution mirrors collate-changes.yml (PR #4815 exact-head review, run-96bac85d2047)


def test_first_merged_pr_mirrors_workflow_jq() -> None:
    unmerged = {"number": 5, "merged_at": None}
    merged = {"number": 9, "merged_at": "2026-11-30T12:00:00Z"}
    assert rcf.first_merged_pr([unmerged, merged]) == 9
    assert rcf.first_merged_pr([unmerged]) is None
    assert rcf.first_merged_pr([]) is None


def test_repo_slug_parses_origin_urls(repo: Path) -> None:
    _git(repo, "remote", "add", "origin", "https://github.com/ACME/widget.git")
    assert rcf.repo_slug(repo) == "ACME/widget"
    _git(repo, "remote", "set-url", "origin", "git@github.com:ACME/widget")
    assert rcf.repo_slug(repo) == "ACME/widget"
    assert rcf.repo_slug(repo.parent) is None


def test_pulls_api_fallback_clears_false_orphan(repo: Path) -> None:
    _commit_fragment(repo, "303-manual.md", UNRESOLVED, "chore: dropped straight in")

    def resolver(sha: str) -> int | None:
        assert sha, "the add-commit sha must reach the commits/<sha>/pulls lookup"
        return 777

    audit = rcf.audit_repo(repo, "HEAD", "unit", pr_resolver=resolver)
    assert audit.orphans == []
    assert (audit.audits[0].status, audit.audits[0].pr) == ("pending_fold", 777)


def test_subject_marker_skips_api_lookup(repo: Path) -> None:
    _commit_fragment(repo, "202-new.md", PENDING, "feat: new thing (#202)")

    def resolver(sha: str) -> int | None:
        raise AssertionError("commits/<sha>/pulls must not be queried when the subject carries (#N)")

    audit = rcf.audit_repo(repo, "HEAD", "unit", pr_resolver=resolver)
    assert audit.orphans == []
    assert audit.audits[0].pr == 202


def test_api_miss_still_orphans(repo: Path) -> None:
    _commit_fragment(repo, "303-manual.md", UNRESOLVED, "chore: dropped straight in")
    audit = rcf.audit_repo(repo, "HEAD", "unit", pr_resolver=lambda sha: None)
    assert [a.status for a in audit.orphans] == ["pr_unresolved"]


def test_main_without_repo_is_rejected(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as refused:
        rcf.main(["--json"])
    assert refused.value.code == 2
    assert '"pass": true' not in capsys.readouterr().out
