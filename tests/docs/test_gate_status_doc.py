"""Keep the CI gate-status table in ``docs/branch-protection.md`` generated (#5388).

The table of merge gates is rendered from ``config/required_status_checks_policy.json``
plus the workflow files under ``.github/workflows``, so the doc cannot drift from
the checks that actually gate ``main`` (the repeat of ``Gasification_Model#6392``).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPTS = _ROOT / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import render_gate_status_table as gate  # noqa: E402

DOC = _ROOT / "docs" / "branch-protection.md"
POLICY = _ROOT / "config" / "required_status_checks_policy.json"

# The hand-maintained list that shipped before #5388: four of the eight policy
# contexts, two of them stale. A gate-docs checker must call this drift.
_STALE_HAND_LIST = """## Required status checks (all must pass before merge)

The following checks must complete successfully on every pull request
targeting `main`:

- `quality-gate` — ruff lint, ruff format, mypy, no-placeholders.
- `security-scan` — pip-audit on an exact `uv export --frozen` of `uv.lock`.
- `tests` — pytest suite (from `ci-standard.yml`).
- `Spec Check` — SPEC.md updated when backend source files change.

"Require branches to be up to date before merging" must be enabled.
"""

# Minimal workflow body that reports one check per job.
_WORKFLOW_TEMPLATE = """name: {name}
on:
  pull_request:
jobs:
{jobs}
"""


def _job_block(job_id: str, *, continue_on_error: bool = False) -> str:
    lines = [f"  {job_id}:", "    runs-on: ubuntu-latest"]
    if continue_on_error:
        lines.append("    continue-on-error: true")
    lines.append("    steps:")
    lines.append("      - run: echo ok")
    return "\n".join(lines)


def _make_root(tmp_path: Path, *, contexts, workflows, doc: str) -> Path:
    """Build a miniature repo root: policy, workflows and the doc under test."""
    policy = {
        "branch": "main",
        "required_contexts": [{"context": ctx, "source_workflow": wf, "job_id": job} for ctx, wf, job in contexts],
    }
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    (tmp_path / "config" / "required_status_checks_policy.json").write_text(json.dumps(policy), encoding="utf-8")
    wf_dir = tmp_path / ".github" / "workflows"
    wf_dir.mkdir(parents=True, exist_ok=True)
    for filename, name, jobs in workflows:
        (wf_dir / filename).write_text(_WORKFLOW_TEMPLATE.format(name=name, jobs="\n".join(jobs)), encoding="utf-8")
    (tmp_path / "docs").mkdir(parents=True, exist_ok=True)
    (tmp_path / "docs" / "branch-protection.md").write_text(doc, encoding="utf-8")
    return tmp_path


def _doc_with_block(tmp_path: Path) -> str:
    """Return a doc whose generated block is already up to date."""
    stale = f"# Branch Protection\n\n## Merge gates\n\n{gate.BEGIN_MARKER}\n\nplaceholder\n\n{gate.END_MARKER}\n"
    (tmp_path / "docs" / "branch-protection.md").write_text(stale, encoding="utf-8")
    return gate.splice(stale, gate.build_table(tmp_path))


def _clean_root(tmp_path: Path) -> Path:
    contexts = [
        ("quality-gate", "CI Standard", "quality-gate"),
        ("tests", "CI Standard", "tests-required"),
    ]
    workflows = [
        (
            "ci-standard.yml",
            "CI Standard",
            [_job_block("quality-gate"), _job_block("tests-required")],
        )
    ]
    root = _make_root(tmp_path, contexts=contexts, workflows=workflows, doc="")
    return root


# --- the shipped doc is generated, not hand-maintained ---------------------


def test_committed_gate_table_matches_policy_and_workflows(capsys: pytest.CaptureFixture[str]) -> None:
    """The committed table equals a fresh render, through the API and the CLI."""
    assert gate.check_gate_docs(_ROOT) == []
    assert gate.main(["--check"]) == 0
    assert "stale" not in capsys.readouterr().err.lower()


def test_every_policy_context_is_documented() -> None:
    """No policy context is missing from the doc (the 4-of-8 defect)."""
    text = DOC.read_text(encoding="utf-8")
    contexts = [c["context"] for c in json.loads(POLICY.read_text(encoding="utf-8"))["required_contexts"]]
    assert contexts, "policy file must declare required contexts"
    for context in contexts:
        assert f"`{context}`" in text, f"{context} is a required check but the doc omits it"


def test_committed_doc_matches_the_up_to_date_policy() -> None:
    """The policy sets require_branches_up_to_date=false; the doc must not contradict it."""
    policy = json.loads(POLICY.read_text(encoding="utf-8"))
    assert policy["require_branches_up_to_date"] is False
    text = DOC.read_text(encoding="utf-8")
    assert "must be enabled so the" not in text
    assert "require_branches_up_to_date" in text


# --- drift detection ------------------------------------------------------


def test_table_marks_policy_contexts_blocking_and_advisory_jobs_report_only(
    tmp_path: Path,
) -> None:
    contexts = [("quality-gate", "CI Standard", "quality-gate")]
    workflows = [
        (
            "ci-standard.yml",
            "CI Standard",
            [_job_block("quality-gate"), _job_block("advisory-size", continue_on_error=True)],
        )
    ]
    _make_root(tmp_path, contexts=contexts, workflows=workflows, doc="")
    table = gate.build_table(tmp_path)
    rows = [line for line in table.splitlines() if line.startswith("| `")]
    assert rows[0].startswith("| `quality-gate`") and rows[0].endswith("| blocking    |")
    assert rows[1].startswith("| `advisory-size`") and rows[1].endswith("| report-only |")


def test_hand_maintained_section_is_reported_as_drift(tmp_path: Path) -> None:
    """A doc that still carries the old hand list regenerates to a different block."""
    root = _clean_root(tmp_path)
    (root / "docs" / "branch-protection.md").write_text(_STALE_HAND_LIST, encoding="utf-8")
    findings = gate.check_gate_docs(root)
    assert [f.rule for f in findings] == ["generated-table-current"]


def test_stale_block_fails_check_mode_and_write_mode_repairs_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _clean_root(tmp_path)
    current = _doc_with_block(root)
    (root / "docs" / "branch-protection.md").write_text(
        current.replace("`tests-required`", "`tests-old`"), encoding="utf-8"
    )
    assert gate.main(["--check", "--root", str(root)]) == 1
    assert "generated-table-current" in capsys.readouterr().err
    assert gate.main(["--write", "--root", str(root)]) == 0
    assert gate.check_gate_docs(root) == []
    assert gate.main(["--check", "--root", str(root)]) == 0


def test_clean_fixture_passes_check_mode(tmp_path: Path) -> None:
    root = _clean_root(tmp_path)
    (root / "docs" / "branch-protection.md").write_text(_doc_with_block(root), encoding="utf-8")
    assert gate.check_gate_docs(root) == []
    assert gate.main(["--check", "--root", str(root)]) == 0


def test_phantom_policy_context_is_reported(tmp_path: Path) -> None:
    """A policy context whose workflow or job does not exist is drift, not a table row."""
    contexts = [
        ("quality-gate", "CI Standard", "quality-gate"),
        ("ghost-gate", "CI Standard", "ghost-job"),
    ]
    workflows = [("ci-standard.yml", "CI Standard", [_job_block("quality-gate")])]
    root = _make_root(tmp_path, contexts=contexts, workflows=workflows, doc="")
    (root / "docs" / "branch-protection.md").write_text(_doc_with_block(root), encoding="utf-8")
    rules = [f.rule for f in gate.check_gate_docs(root)]
    assert "required-context-resolves" in rules


def test_required_context_reported_by_advisory_job_is_reported(tmp_path: Path) -> None:
    contexts = [("quality-gate", "CI Standard", "quality-gate")]
    workflows = [("ci-standard.yml", "CI Standard", [_job_block("quality-gate", continue_on_error=True)])]
    root = _make_root(tmp_path, contexts=contexts, workflows=workflows, doc="")
    (root / "docs" / "branch-protection.md").write_text(_doc_with_block(root), encoding="utf-8")
    assert "required-context-blocking" in [f.rule for f in gate.check_gate_docs(root)]


# --- report-only rollout with per-rule promotion --------------------------


def test_report_only_mode_warns_instead_of_failing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = _clean_root(tmp_path)
    (root / "docs" / "branch-protection.md").write_text(_STALE_HAND_LIST, encoding="utf-8")
    assert gate.main(["--check", "--root", str(root), "--report-only"]) == 0
    err = capsys.readouterr().err
    assert "generated-table-current" in err
    assert "report-only" in err


def test_per_rule_enforce_promotes_one_rule_out_of_report_only(tmp_path: Path) -> None:
    root = _clean_root(tmp_path)
    (root / "docs" / "branch-protection.md").write_text(_STALE_HAND_LIST, encoding="utf-8")
    assert gate.main(["--check", "--root", str(root), "--report-only", "--enforce", "required-context-resolves"]) == 0
    assert gate.main(["--check", "--root", str(root), "--report-only", "--enforce", "generated-table-current"]) == 1


# --- contract -------------------------------------------------------------


def test_splice_requires_both_markers_in_order() -> None:
    with pytest.raises(ValueError, match="markers not found"):
        gate.splice("# no markers here\n", "| a |")
